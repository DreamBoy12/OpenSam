"""Conversation-owned image originals and previews. Pillow is imported on upload.

Only this store generates storage names. SQLite records become ready after both
files are atomically installed. A process lock serializes quota and cleanup across
the desktop and Bridge processes; old unreferenced crash leftovers are collectible.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import quote
import uuid
import warnings


MAX_ORIGINAL_BYTES = 10 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_MESSAGE_IMAGES = 4
MAX_MESSAGE_ORIGINAL_BYTES = 20 * 1024 * 1024
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_PREVIEW_BYTES = 8 * 1024 * 1024
MAX_PREVIEW_EDGE = 2048
MAX_STORAGE_BYTES = 2 * 1024 * 1024 * 1024
STAGING_TTL_SECONDS = 24 * 60 * 60
_ID = re.compile(r"[a-f0-9]{32}\Z")
_OWNED_FILE = re.compile(r"(?:[a-f0-9]{32}\.(?:original|preview)|tmp-[a-f0-9]{32}\.part)\Z")
_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_EXTENSIONS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}


class AttachmentError(ValueError):
    """Safe API error; never contains a disk path, supplied bytes, or raw exception."""
    def __init__(self, code: str, message: str, http_status: int = 422):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _invalid(message="附件参数无效。"):
    raise AttachmentError("invalid_attachment", message)


def _identity(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 512
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _invalid()
    return value


def _filename(value):
    if (not isinstance(value, str) or not value or len(value) > 255
            or value in {".", ".."} or "/" in value or "\\" in value or ":" in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        _invalid("附件文件名无效，不接受文件路径。")
    return value


def _decode(data, filename, declared_mime):
    from PIL import Image, ImageOps, UnidentifiedImageError

    extension = Path(filename).suffix.lower()
    if extension and extension not in _EXTENSIONS:
        raise AttachmentError("unsupported_image", "仅支持 PNG、JPEG 和静态 WebP 图片。", 415)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                image_format = source.format
                if image_format not in _TYPES:
                    raise AttachmentError("unsupported_image", "仅支持 PNG、JPEG 和静态 WebP 图片。", 415)
                if extension and _EXTENSIONS[extension] != image_format:
                    raise AttachmentError("image_type_mismatch", "图片扩展名与真实内容不一致。", 415)
                mime = _TYPES[image_format]
                if declared_mime is not None and declared_mime != mime:
                    raise AttachmentError("image_type_mismatch", "声明的图片类型与真实内容不一致。", 415)
                if getattr(source, "is_animated", False) or getattr(source, "n_frames", 1) != 1:
                    raise AttachmentError("unsupported_image", "暂不支持动画图片，请转换为静态图片。", 415)
                if source.width <= 0 or source.height <= 0 or source.width * source.height > MAX_IMAGE_PIXELS:
                    raise AttachmentError("image_too_large", "单张图片最多 1600 万像素。", 413)
                source.verify()
            with Image.open(io.BytesIO(data)) as source:
                source.load()
                oriented = ImageOps.exif_transpose(source)
                has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
                preview = oriented.convert("RGBA" if has_alpha else "RGB")
                width, height = preview.size
                preview.thumbnail((MAX_PREVIEW_EDGE, MAX_PREVIEW_EDGE), Image.Resampling.LANCZOS)
                # Re-encoding strips EXIF/location metadata from the model preview.
                output = io.BytesIO()
                preview.save(output, format="PNG", optimize=True)
                preview_data, preview_mime = output.getvalue(), "image/png"
                if len(preview_data) > MAX_PREVIEW_BYTES:
                    # Preserve transparency with static WebP; photographic RGB uses JPEG.
                    preview_format = "WEBP" if has_alpha else "JPEG"
                    preview_mime = "image/webp" if has_alpha else "image/jpeg"
                    for quality in (90, 80, 65, 50):
                        output = io.BytesIO()
                        preview.save(output, format=preview_format, quality=quality)
                        preview_data = output.getvalue()
                        if len(preview_data) <= MAX_PREVIEW_BYTES:
                            break
                    if len(preview_data) > MAX_PREVIEW_BYTES:
                        raise AttachmentError("image_too_large", "图片预览超出预算，请缩小图片后重试。", 413)
                return mime, width, height, preview_data, preview_mime, *preview.size
    except AttachmentError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AttachmentError("image_too_large", "图片像素过大，无法安全解码。", 413) from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError):
        raise AttachmentError("invalid_image", "图片损坏或无法解码。", 415) from None


def image_preview(data):
    """Return a validated, re-encoded image for a single model turn."""
    if len(data) > MAX_ORIGINAL_BYTES:
        raise AttachmentError("image_too_large", "图片超过 10 MiB。", 413)
    _, _, _, preview, mime, _, _ = _decode(data, "", None)
    return preview, mime


class AttachmentStore:
    def __init__(self, config):
        self.path = Path(config.session.db_path).resolve().with_name("desktop.sqlite3")
        self.root = self.path.parent / "attachments"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink() or self.root.is_symlink():
            raise AttachmentError("unsafe_attachment_storage", "附件存储路径不安全。", 507)
        self.root.mkdir(mode=0o700, exist_ok=True)
        with self._locked() as directory, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                component TEXT NOT NULL, version INTEGER NOT NULL, applied_at REAL NOT NULL,
                PRIMARY KEY(component, version))""")
            version = db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='attachments'").fetchone()[0]
            if version is not None and (type(version) is not int or version not in {1, 2}):
                raise AttachmentError("unsupported_attachment_schema", "当前程序不支持此附件数据库版本，请使用匹配版本的程序。", 409)
            if version == 2:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"attachment_archives", "archived_attachments"} <= tables:
                    raise AttachmentError("unsupported_attachment_schema", "归档索引不完整，请检查备份。", 409)
            schema = """
                CREATE TABLE IF NOT EXISTS attachments (
                    attachment_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    upload_key TEXT NOT NULL, content_hash TEXT NOT NULL,
                    original_name TEXT NOT NULL, mime_type TEXT NOT NULL,
                    byte_size INTEGER NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
                    storage_key TEXT NOT NULL, preview_storage_key TEXT NOT NULL,
                    preview_mime_type TEXT NOT NULL, preview_byte_size INTEGER NOT NULL,
                    preview_width INTEGER NOT NULL, preview_height INTEGER NOT NULL,
                    preview_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('staging','ready','rejected','expired')),
                    created_at REAL NOT NULL, last_referenced_at REAL,
                    UNIQUE(conversation_id, upload_key),
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id));
                CREATE TABLE IF NOT EXISTS message_attachment_sets (
                    message_key TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    parts_json TEXT NOT NULL, parts_hash TEXT NOT NULL, created_at REAL NOT NULL,
                    FOREIGN KEY(message_key) REFERENCES chat_messages(message_key));
                CREATE TABLE IF NOT EXISTS message_attachments (
                    message_key TEXT NOT NULL, attachment_id TEXT NOT NULL,
                    part_index INTEGER NOT NULL, label TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(message_key, part_index),
                    FOREIGN KEY(message_key) REFERENCES message_attachment_sets(message_key),
                    FOREIGN KEY(attachment_id) REFERENCES attachments(attachment_id));
                CREATE INDEX IF NOT EXISTS attachment_references ON message_attachments(attachment_id);
                CREATE INDEX IF NOT EXISTS attachment_cleanup ON attachments(status, created_at);
            """
            # executescript() would implicitly commit first; individual DDL keeps
            # the additive tables and version registration in this transaction.
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('attachments',1,?)", (time.time(),))

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise AttachmentError("unsafe_attachment_storage", "附件数据库路径不安全。", 507)
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def _file_lock(self, folder, name, deadline=None):
        directory = lock = None
        try:
            directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            lock = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("unsafe lock")
            if deadline is None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise AttachmentError("attachment_parser_busy", "附件解析繁忙，请稍后重试。", 429)
                        time.sleep(min(.025, remaining))
            yield directory
        except OSError:
            raise AttachmentError("attachment_storage_unavailable", "附件存储不可用，请检查本机存储。", 507) from None
        finally:
            if lock is not None:
                os.close(lock)
            if directory is not None:
                os.close(directory)

    def _locked(self):
        return self._file_lock(self.root, ".lock")

    @staticmethod
    def _conversation(db, cid):
        _identity(cid)
        if db.execute("SELECT 1 FROM conversations WHERE id=?", (cid,)).fetchone() is None:
            raise AttachmentError("attachment_not_found", "找不到该会话或附件。", 404)

    @staticmethod
    def _attachment(db, cid, aid):
        _identity(cid)
        if not isinstance(aid, str) or not _ID.fullmatch(aid):
            raise AttachmentError("attachment_not_found", "找不到该会话或附件。", 404)
        row = db.execute("SELECT * FROM attachments WHERE attachment_id=? AND conversation_id=?", (aid, cid)).fetchone()
        if row is None or row["status"] == "expired":
            raise AttachmentError("attachment_not_found", "找不到该会话或附件。", 404)
        if row["status"] != "ready":
            raise AttachmentError("attachment_unavailable", "附件已损坏或尚未就绪，请重新上传。", 409)
        return row

    @staticmethod
    def _public(row, *, created=False):
        return {"attachment_id": row["attachment_id"], "mime_type": row["mime_type"],
                "size": row["byte_size"], "width": row["width"], "height": row["height"],
                "kind": "file" if row["width"] == 0 else "image",
                "status": row["status"], "filename": row["original_name"], "created": created,
                "preview_mime_type": row["preview_mime_type"], "preview_size": row["preview_byte_size"],
                "preview_width": row["preview_width"], "preview_height": row["preview_height"],
                "preview_url": "/conversations/" + quote(row["conversation_id"], safe="")
                    + "/attachments/" + row["attachment_id"] + "?mode=preview"}

    @staticmethod
    def _keys(row):
        aid = row["attachment_id"]
        if (not _ID.fullmatch(aid) or row["storage_key"] != aid + ".original"
                or row["preview_storage_key"] != aid + ".preview"):
            raise AttachmentError("attachment_unavailable", "附件存储记录无效，请重新上传。", 409)
        return row["storage_key"], row["preview_storage_key"]

    @staticmethod
    def _read_file(directory, key, expected_size, expected_hash):
        fd = None
        try:
            fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != expected_size:
                raise OSError("invalid image file")
            with os.fdopen(fd, "rb") as source:
                fd = None
                data = source.read(expected_size + 1)
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_hash:
                raise OSError("invalid image bytes")
            return data
        except OSError:
            raise AttachmentError("attachment_unavailable", "附件文件缺失或损坏，请重新上传。", 409) from None
        finally:
            if fd is not None:
                os.close(fd)

    def _checked(self, db, directory, cid, aid):
        return self._check_files(db, directory, self._attachment(db, cid, aid))

    def _check_files(self, db, directory, row, archive_rows=None):
        from .attachment_archive import location, open_bundle
        aid = row["attachment_id"]
        original, preview = self._keys(row)
        try:
            for key, size in ((original, row["byte_size"]), (preview, row["preview_byte_size"])):
                info = os.stat(key, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                    raise OSError("invalid attachment file")
        except OSError:
            bundle = location(db, aid) if archive_rows is None else archive_rows.get(aid)
            if bundle and bundle["conversation_id"] == row["conversation_id"]:
                with open_bundle(directory, bundle):
                    return row
            db.execute("UPDATE attachments SET status='rejected' WHERE attachment_id=?", (aid,))
            db.commit()
            raise AttachmentError("attachment_unavailable", "附件文件缺失或损坏，请重新上传。", 409) from None
        return row

    @staticmethod
    def _used_bytes(directory):
        total = 0
        for key in os.listdir(directory):
            info = os.stat(key, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise AttachmentError("unsafe_attachment_storage", "附件目录中存在不安全文件。", 507)
            total += info.st_size
        return total

    def hot_bytes(self, directory, db):
        from .attachment_archive import archive_name, registered
        size = self._used_bytes(directory)
        if registered(db):
            for (identity,) in db.execute("SELECT id FROM attachment_archives"):
                try:
                    size -= os.stat(archive_name(identity),dir_fd=directory,follow_symlinks=False).st_size
                except FileNotFoundError:
                    pass
        return size

    def _read_recorded(self, db, directory, row, key, size, digest):
        try:
            return self._read_file(directory, key, size, digest)
        except AttachmentError:
            from .attachment_archive import archived_bytes, location
            bundle = location(db, row["attachment_id"])
            if bundle is None:
                raise
            return archived_bytes(directory, bundle, row, key, size, digest)

    @staticmethod
    def _write_file(directory, key, data):
        temporary = "tmp-" + uuid.uuid4().hex + ".part"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as destination:
                destination.write(data)
                destination.flush()
                os.fsync(destination.fileno())
            # UUID storage keys are never reused or accepted from the caller.
            try:
                os.stat(key, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise OSError("storage key already exists")
            os.rename(temporary, key, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def upload_file(self, cid, data, filename, upload_key, declared_mime=None, *, parse_timeout=20):
        return self._upload(cid, data, filename, upload_key, declared_mime, document=True, parse_timeout=parse_timeout)

    def upload(self, cid, data, filename, upload_key, declared_mime=None):
        return self._upload(cid, data, filename, upload_key, declared_mime)

    def _upload(self, cid, data, filename, upload_key, declared_mime=None, *, document=False, parse_timeout=20):
        _identity(cid)
        _identity(upload_key)
        _filename(filename)
        if not isinstance(data, bytes) or (not data and not document):
            _invalid("请提供非空图片内容。")
        if len(data) > MAX_ORIGINAL_BYTES:
            raise AttachmentError("image_too_large", "单张图片不能超过 10 MiB。", 413)
        if declared_mime is not None and not isinstance(declared_mime, str):
            _invalid("图片 MIME 类型无效。")
        digest = hashlib.sha256(data).hexdigest()
        def existing(db, directory):
            self._conversation(db, cid)
            row = db.execute("SELECT * FROM attachments WHERE conversation_id=? AND upload_key=?",
                             (cid, upload_key)).fetchone()
            if row is None:
                return None
            if row["content_hash"] != digest or row["original_name"] != filename or (row["width"] == 0) != document:
                raise AttachmentError("attachment_conflict", "同一上传标识不能用于不同附件。", 409)
            if not document and declared_mime is not None and declared_mime != row["mime_type"]:
                raise AttachmentError("image_type_mismatch", "声明的图片类型与真实内容不一致。", 415)
            return self._public(self._checked(db, directory, cid, row["attachment_id"]))

        deadline = time.monotonic() + max(0, min(20, parse_timeout))
        with self._locked() as directory, self._connect() as db:
            prior = existing(db, directory)
        if prior is not None:
            return prior
        # One bounded decode buffer across desktop and Bridge. Readers, cleanups
        # and text admission take only the store lock, never this parsing slot.
        with self._file_lock(self.path.parent, ".attachment-decode.lock", deadline):
            with self._locked() as directory, self._connect() as db:
                prior = existing(db, directory)
            if prior is not None:
                return prior
            if document:
                from .file_ingestion import preview as parse_preview
                from .file_parser import PREVIEW_MIME
                parsed = parse_preview(data, filename, timeout=deadline - time.monotonic())
                decoded = ("application/octet-stream", 0, 0, parsed, PREVIEW_MIME, 0, 0)
            else:
                decoded = _decode(data, filename, declared_mime)
            with self._locked() as directory, self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = existing(db, directory)
                if prior is not None:
                    return prior
                return self._install(db, directory, cid, data, filename, upload_key, digest, decoded)

    def _install(self, db, directory, cid, data, filename, upload_key, digest, decoded):
        mime, width, height, preview, preview_mime, pw, ph = decoded
        if self.hot_bytes(directory,db) + len(data) + len(preview) > MAX_STORAGE_BYTES:
            # Collect expired staging/crash files before rejecting a full store.
            # No attachment writes have happened in this transaction yet.
            db.commit()
            self._cleanup_locked(db, directory)
            db.execute("BEGIN IMMEDIATE")
            self._conversation(db, cid)
            if self.hot_bytes(directory,db) + len(data) + len(preview) > MAX_STORAGE_BYTES:
                raise AttachmentError("attachment_storage_full", "附件存储空间已满，请清理未引用附件后重试。", 507)
        aid, now = uuid.uuid4().hex, time.time()
        original_key, preview_key = aid + ".original", aid + ".preview"
        installed = []
        try:
            self._write_file(directory, original_key, data)
            installed.append(original_key)
            self._write_file(directory, preview_key, preview)
            installed.append(preview_key)
            os.fsync(directory)
            db.execute("""INSERT INTO attachments VALUES
                (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ready',?,NULL)""",
                (aid, cid, upload_key, digest, filename, mime, len(data), width, height,
                 original_key, preview_key, preview_mime, len(preview), pw, ph,
                 hashlib.sha256(preview).hexdigest(), now))
            db.commit()
        except BaseException:
            db.rollback()
            for key in installed:
                os.unlink(key, dir_fd=directory)
            raise
        return self._public(db.execute("SELECT * FROM attachments WHERE attachment_id=?", (aid,)).fetchone(), created=True)

    def get(self, cid, aid):
        with self._locked() as directory, self._connect() as db:
            self._conversation(db, cid)
            return self._public(self._checked(db, directory, cid, aid))

    def read(self, cid, aid, mode="preview"):
        if mode not in {"preview", "original"}:
            _invalid("附件读取模式无效。")
        with self._locked() as directory, self._connect() as db:
            self._conversation(db, cid)
            row = self._checked(db, directory, cid, aid)
            original, preview = self._keys(row)
            try:
                if mode == "original":
                    return self._read_recorded(db, directory, row, original, row["byte_size"], row["content_hash"]), row["mime_type"]
                return self._read_recorded(db, directory, row, preview, row["preview_byte_size"], row["preview_hash"]), row["preview_mime_type"]
            except AttachmentError as error:
                if error.code == "archive_unavailable": raise
                db.execute("UPDATE attachments SET status='rejected' WHERE attachment_id=?", (aid,))
                db.commit()
                raise

    def read_document(self, cid, aid):
        item = self.get(cid, aid)
        if item["kind"] != "file":
            _invalid("此附件不是文档。")
        data, mime = self.read(cid, aid, "preview")
        from .file_parser import PREVIEW_MIME
        if mime != PREVIEW_MIME:
            _invalid("文档预览格式无效。")
        result = json.loads(data)
        return {"attachment_id": aid, "filename": item["filename"], **result}

    def read_for_model(self, cid, aid):
        """Reload a stored original, checking ownership/integrity before bounded decode.

        Re-encode at the same P2 model limits; original bytes never enter a graph.
        The decode lock also bounds concurrent decoded image memory.
        """
        with self._file_lock(self.path.parent, ".attachment-decode.lock", time.monotonic()+20):
            data, mime = self.read(cid,aid,"original")
            decoded = _decode(data, "", mime)
            return decoded[3], decoded[4]

    def _validate_parts(self, db, directory, cid, parts):
        self._conversation(db, cid)
        if not isinstance(parts, list) or len(parts) > 128:
            _invalid("消息内容必须为有序的文字和图片数组。")
        result, images, original_bytes, preview_bytes = [], 0, 0, 0
        for part in parts:
            if not isinstance(part, dict):
                _invalid()
            if part.get("type") == "text":
                if set(part) != {"type", "text"} or not isinstance(part["text"], str):
                    _invalid("文字内容格式无效。")
                result.append({"type": "text", "text": part["text"]})
            elif part.get("type") in {"image", "file"}:
                if set(part) - {"type", "attachment_id", "label"} or "attachment_id" not in part:
                    _invalid("图片引用格式无效。")
                label = part.get("label", "")
                if not isinstance(label, str) or len(label) > 200:
                    _invalid("图片标签无效。")
                row = self._checked(db, directory, cid, part["attachment_id"])
                if (part["type"] == "file") != (row["width"] == 0):
                    _invalid("附件类型与实际存储不一致。")
                images += 1
                original_bytes += row["byte_size"]
                preview_bytes += row["preview_byte_size"]
                if (images > MAX_MESSAGE_IMAGES or original_bytes > MAX_MESSAGE_ORIGINAL_BYTES
                        or preview_bytes > MAX_MESSAGE_PREVIEW_BYTES):
                    raise AttachmentError("message_images_too_large", "每条消息最多 4 张图片，原图合计 20 MiB、预览合计 8 MiB。", 413)
                item = {"type": part["type"], "attachment_id": row["attachment_id"]}
                if label:
                    item["label"] = label
                result.append(item)
            else:
                _invalid("只接受文字和已上传的图片引用。")
        return result

    def validate_parts(self, cid, parts):
        with self._locked() as directory, self._connect() as db:
            return self._validate_parts(db, directory, cid, parts)

    def bind(self, cid, message_key, parts):
        _identity(message_key)
        with self._locked() as directory, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            normalized = self._validate_parts(db, directory, cid, parts)
            if db.execute("SELECT 1 FROM chat_messages WHERE conversation_id=? AND message_key=? AND role='user'",
                          (cid, message_key)).fetchone() is None:
                raise AttachmentError("attachment_not_found", "找不到该会话的用户消息。", 404)
            body = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            digest = hashlib.sha256(body.encode()).hexdigest()
            existing = db.execute("SELECT conversation_id,parts_hash FROM message_attachment_sets WHERE message_key=?", (message_key,)).fetchone()
            if existing:
                if existing["conversation_id"] != cid or existing["parts_hash"] != digest:
                    raise AttachmentError("attachment_conflict", "该消息已经绑定了不同内容。", 409)
                return normalized
            now = time.time()
            db.execute("INSERT INTO message_attachment_sets VALUES (?,?,?,?,?)", (message_key, cid, body, digest, now))
            for index, part in enumerate(normalized):
                if part["type"] in {"image", "file"}:
                    db.execute("INSERT INTO message_attachments VALUES (?,?,?,?)", (message_key, part["attachment_id"], index, part.get("label", "")))
                    db.execute("UPDATE attachments SET last_referenced_at=? WHERE attachment_id=?", (now, part["attachment_id"]))
            return normalized

    def for_message(self, cid, message_key):
        return self.for_messages(cid, [message_key])[message_key]

    def for_messages(self, cid, keys):
        result = {key:[] for key in keys}
        if not result:
            return result
        marks = ",".join("?" for _ in result)
        with self._locked() as directory, self._connect() as db:
            self._conversation(db,cid)
            rows = db.execute(f"""SELECT a.*,m.message_key,m.attachment_id AS referenced_id,m.part_index,m.label
                FROM message_attachments m JOIN message_attachment_sets s ON s.message_key=m.message_key
                LEFT JOIN attachments a ON a.attachment_id=m.attachment_id AND a.conversation_id=s.conversation_id
                WHERE s.conversation_id=? AND m.message_key IN ({marks}) ORDER BY m.message_key,m.part_index""",
                (cid,*result)).fetchall()
            archive_rows = {}
            if rows:
                from .attachment_archive import registered
                if registered(db):
                    archived = db.execute(f"""SELECT z.attachment_id,b.id,b.conversation_id,b.size
                        FROM message_attachments m JOIN archived_attachments z ON z.attachment_id=m.attachment_id
                        JOIN attachment_archives b ON b.id=z.archive_id
                        WHERE b.conversation_id=? AND m.message_key IN ({marks})""", (cid,*result))
                    archive_rows = {r["attachment_id"]: r for r in archived}
            cache = {}
            for row in rows:
                aid = row["referenced_id"]
                if aid not in cache:
                    if row["attachment_id"] is None:
                        item = dict(attachment_id=aid,status="unavailable",preview_url="",mime_type="",size=0,width=0,height=0)
                    else:
                        item = self._public(row)
                        if row["status"] == "ready":
                            try:
                                self._check_files(db,directory,row,archive_rows)
                            except AttachmentError as exc:
                                item["status"] = "unavailable" if exc.code == "archive_unavailable" else "rejected"
                        if item["status"] != "ready":
                            item["preview_url"] = ""
                    cache[aid] = item
                result[row["message_key"]].append({**cache[aid],"part_index":row["part_index"],"label":row["label"]})
        return result

    def parts_for_message(self, cid, message_key):
        with self._locked(), self._connect() as db:
            self._conversation(db, cid)
            row = db.execute("SELECT parts_json FROM message_attachment_sets WHERE conversation_id=? AND message_key=?", (cid, message_key)).fetchone()
            return json.loads(row["parts_json"]) if row else []

    def _cleanup_locked(self, db, directory):
        cutoff, deleted, freed, orphaned = time.time() - STAGING_TTL_SECONDS, 0, 0, 0
        db.execute("BEGIN IMMEDIATE")
        from .attachment_archive import registered, ARCHIVE_NAME, archive_name
        archive_schema = registered(db)
        keep = " AND NOT EXISTS (SELECT 1 FROM archived_attachments z WHERE z.attachment_id=a.attachment_id)" if archive_schema else ""
        rows = db.execute("""SELECT * FROM attachments a WHERE a.created_at<?
            AND NOT EXISTS (SELECT 1 FROM message_attachments m WHERE m.attachment_id=a.attachment_id)""" + keep, (cutoff,)).fetchall()
        for row in rows:
            db.execute("UPDATE attachments SET status='expired' WHERE attachment_id=?", (row["attachment_id"],))
        # Mark inaccessible before unlink; a crash can safely retry removal later.
        db.commit()
        for row in rows:
            for key in self._keys(row):
                try:
                    info = os.stat(key, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                os.unlink(key, dir_fd=directory)
                freed += info.st_size
            if row["status"] != "expired":
                deleted += 1
        known = {key for row in db.execute("SELECT storage_key,preview_storage_key FROM attachments") for key in row}
        if archive_schema:
            known.update(archive_name(r[0]) for r in db.execute("SELECT id FROM attachment_archives"))
        for key in os.listdir(directory):
            if key in known or not (_OWNED_FILE.fullmatch(key) or ARCHIVE_NAME.fullmatch(key)):
                continue
            info = os.stat(key, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_mtime < cutoff:
                os.unlink(key, dir_fd=directory)
                freed += info.st_size
                orphaned += 1
        os.fsync(directory)
        return {"expired": deleted, "freed_bytes": freed, "orphan_files": orphaned}

    def cleanup(self):
        with self._locked() as directory, self._connect() as db:
            return self._cleanup_locked(db, directory)
