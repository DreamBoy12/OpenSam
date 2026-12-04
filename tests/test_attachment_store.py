import io
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

if importlib.util.find_spec("PIL") is None:
    raise unittest.SkipTest("Optional Pillow dependency required")
from PIL import Image

from im_bridge.attachment_store import AttachmentError, AttachmentStore
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_store import DesktopStore


def picture(image_format="PNG", size=(80, 60), color="red", **options):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=image_format, **options)
    return output.getvalue()


class AttachmentStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(db_path=str(Path(self.tmp.name) / "sessions.db")))
        self.desktop = DesktopStore(self.config)
        with self.desktop.connect() as db:
            for cid in ("chat-a", "chat-b"):
                db.execute("INSERT INTO conversations VALUES (?, 'desktop', '', ?, 'test', 1, '', ?)", (cid, cid, time.time()))
        self.store = AttachmentStore(self.config)
        self.png = picture()

    def upload(self, data=None, filename="image.png", key="upload-1", cid="chat-a", **kwargs):
        return self.store.upload(cid, self.png if data is None else data, filename, key, **kwargs)

    def message(self, key="message-1", cid="chat-a"):
        with self.desktop.connect() as db:
            db.execute("""INSERT INTO chat_messages
                (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES (?,?,'user','user','User','','question','[]','received',?)""", (cid, key, time.time()))
        return key

    def test_supported_formats_keep_original_bytes_and_safe_public_metadata(self):
        for image_format, name, mime in (("PNG", "image.PNG", "image/png"),
                                         ("JPEG", "photo.jpeg", "image/jpeg"),
                                         ("WEBP", "image.webp", "image/webp"),
                                         ("PNG", "extensionless", "image/png")):
            with self.subTest(image_format=image_format, name=name):
                data = picture(image_format)
                meta = self.upload(data, name, key=name, declared_mime=mime)
                aid = meta["attachment_id"]
                self.assertTrue(meta["created"])
                self.assertEqual(meta["status"], "ready")
                self.assertEqual((meta["width"], meta["height"]), (80, 60))
                self.assertEqual(self.store.read("chat-a", aid, "original"), (data, mime))
                preview, preview_mime = self.store.read("chat-a", aid)
                self.assertEqual(preview_mime, meta["preview_mime_type"])
                self.assertEqual(len(preview), meta["preview_size"])
                Image.open(io.BytesIO(preview)).load()
                self.assertNotIn(self.tmp.name, json.dumps(meta))
                self.assertNotIn("storage_key", meta)
                self.assertFalse(self.store.get("chat-a", aid)["created"])
        files = [path for path in self.store.root.iterdir() if path.name != ".lock"]
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in files))

    def test_extension_and_declared_mime_must_match_real_image(self):
        for filename, declared in (("image.jpg", None), ("image.bin", None),
                                   ("image.heic", None), ("image.png", "image/jpeg"),
                                   ("image.png", "application/octet-stream")):
            with self.subTest(filename=filename, declared=declared):
                with self.assertRaises(AttachmentError) as raised:
                    self.upload(filename=filename, declared_mime=declared)
                self.assertEqual(raised.exception.http_status, 415)
        with self.assertRaises(AttachmentError):
            self.upload(b"not-an-image", "extensionless")

    def test_corrupt_and_animated_images_are_rejected(self):
        frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
        for image_format, filename in (("GIF", "animated.gif"), ("WEBP", "animated.webp"),
                                       ("PNG", "animated.png")):
            output = io.BytesIO()
            frames[0].save(output, format=image_format, save_all=True, append_images=frames[1:], duration=100, loop=0)
            with self.subTest(image_format=image_format):
                with self.assertRaises(AttachmentError) as raised:
                    self.upload(output.getvalue(), filename)
                self.assertEqual(raised.exception.http_status, 415)
        for data in (self.png[:30], picture("JPEG")[:-12], b"\x00\x00\x00\x18ftypheic"):
            with self.subTest(size=len(data)):
                with self.assertRaises(AttachmentError):
                    self.upload(data, "extensionless")
        self.assertEqual(list(self.store.root.iterdir()), [self.store.root / ".lock"])

    def test_original_size_and_pixel_limits_reject_before_storage(self):
        with self.assertRaises(AttachmentError) as raised:
            self.upload(b"x" * (10 * 1024 * 1024 + 1))
        self.assertEqual(raised.exception.http_status, 413)
        data = picture(size=(4001, 4000))
        with self.assertRaises(AttachmentError) as raised:
            self.upload(data)
        self.assertEqual(raised.exception.http_status, 413)
        with self.desktop.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attachments").fetchone()[0], 0)

    def test_preview_is_bounded_and_exif_is_applied_without_modifying_original(self):
        data = picture("JPEG", size=(3000, 1200))
        meta = self.upload(data, "wide.jpg")
        self.assertEqual((meta["preview_width"], meta["preview_height"]), (2048, 819))
        self.assertLessEqual(meta["preview_size"], 2 * 1024 * 1024)
        exif = Image.Exif()
        exif[274] = 6
        data = picture("JPEG", size=(20, 30), exif=exif)
        meta = self.upload(data, "rotated.jpg", "rotated")
        self.assertEqual((meta["width"], meta["height"]), (30, 20))
        preview, _ = self.store.read("chat-a", meta["attachment_id"])
        self.assertEqual(Image.open(io.BytesIO(preview)).getexif(), {})
        self.assertEqual(self.store.read("chat-a", meta["attachment_id"], "original")[0], data)

    def test_noisy_preview_fits_byte_budget_and_alpha_is_preserved(self):
        output = io.BytesIO()
        Image.effect_noise((2048, 2048), 100).convert("RGB").save(output, format="PNG")
        meta = self.upload(output.getvalue(), "noise.png")
        self.assertLessEqual(meta["preview_size"], 2 * 1024 * 1024)
        output = io.BytesIO()
        Image.new("RGBA", (40, 40), (255, 0, 0, 40)).save(output, format="PNG")
        meta = self.upload(output.getvalue(), "alpha.png", "alpha")
        preview, _ = self.store.read("chat-a", meta["attachment_id"])
        self.assertEqual(Image.open(io.BytesIO(preview)).convert("RGBA").getpixel((0, 0))[3], 40)

    def test_upload_idempotency_conflict_and_conversation_scope(self):
        first = self.upload()
        again = AttachmentStore(self.config).upload("chat-a", self.png, "image.png", "upload-1")
        self.assertEqual(again["attachment_id"], first["attachment_id"])
        self.assertFalse(again["created"])
        for data, filename in ((picture(color="blue"), "image.png"), (self.png, "other.png")):
            with self.assertRaises(AttachmentError) as raised:
                self.upload(data, filename)
            self.assertEqual(raised.exception.http_status, 409)
        other = self.upload(cid="chat-b")
        self.assertNotEqual(other["attachment_id"], first["attachment_id"])
        for action in (lambda: self.store.get("chat-b", first["attachment_id"]),
                       lambda: self.store.read("chat-b", first["attachment_id"]),
                       lambda: self.upload(cid="missing")):
            with self.assertRaises(AttachmentError) as raised:
                action()
            self.assertEqual(raised.exception.http_status, 404)

    def test_parts_preserve_order_repeated_references_and_bound_history(self):
        first, second = self.upload(), self.upload(picture(color="blue"), key="second")
        parts = [{"type": "text", "text": "compare"},
                 {"type": "image", "attachment_id": second["attachment_id"], "label": "right"},
                 {"type": "text", "text": "with"},
                 {"type": "image", "attachment_id": first["attachment_id"]},
                 {"type": "image", "attachment_id": second["attachment_id"]}]
        key = self.message()
        self.assertEqual(self.store.validate_parts("chat-a", parts), parts)
        self.assertEqual(self.store.bind("chat-a", key, parts), parts)
        self.assertEqual(self.store.bind("chat-a", key, parts), parts)
        self.assertEqual(self.store.parts_for_message("chat-a", key), parts)
        rows = self.store.for_message("chat-a", key)
        self.assertEqual([row["part_index"] for row in rows], [1, 3, 4])
        self.assertEqual([row["attachment_id"] for row in rows], [second["attachment_id"], first["attachment_id"], second["attachment_id"]])
        self.assertEqual(self.store.for_message("chat-b", key), [])
        self.assertEqual(self.store.parts_for_message("chat-b", key), [])
        with self.assertRaises(AttachmentError) as raised:
            self.store.bind("chat-a", key, [{"type": "text", "text": "changed"}, *parts[1:]])
        self.assertEqual(raised.exception.http_status, 409)

    def test_parts_reject_cross_conversation_paths_and_missing_messages(self):
        meta = self.upload()
        image = {"type": "image", "attachment_id": meta["attachment_id"]}
        for parts in ([{"type": "image", "path": "/private/file.png"}],
                      [{"type": "image", "attachment_id": "../file"}],
                      [{"type": "image_url", "image_url": "https://example.invalid/image.png"}],
                      [{"type": "text", "text": "x", "url": "ignored"}], [True], "not-parts"):
            with self.subTest(parts=parts):
                with self.assertRaises(AttachmentError):
                    self.store.validate_parts("chat-a", parts)
        with self.assertRaises(AttachmentError):
            self.store.validate_parts("chat-b", [image])
        with self.assertRaises(AttachmentError):
            self.store.bind("chat-a", "not-persisted", [image])
        self.assertEqual(self.store.validate_parts("chat-a", []), [])
        self.assertEqual(self.store.parts_for_message("chat-a", "old-text-message"), [])

    def test_message_image_budgets_count_repeated_references(self):
        meta = self.upload()
        part = {"type": "image", "attachment_id": meta["attachment_id"]}
        self.assertEqual(len(self.store.validate_parts("chat-a", [part] * 4)), 4)
        with self.assertRaises(AttachmentError) as raised:
            self.store.validate_parts("chat-a", [part] * 5)
        self.assertEqual(raised.exception.http_status, 413)
        for limit_name, maximum in (("MAX_MESSAGE_ORIGINAL_BYTES", len(self.png) * 2 - 1),
                                    ("MAX_MESSAGE_PREVIEW_BYTES", meta["preview_size"] * 2 - 1)):
            with patch("im_bridge.attachment_store." + limit_name, maximum):
                with self.assertRaises(AttachmentError) as raised:
                    self.store.validate_parts("chat-a", [part, part])
                self.assertEqual(raised.exception.http_status, 413)

    def test_capacity_counts_original_previews_and_crash_leftovers(self):
        meta = self.upload()
        used = meta["size"] + meta["preview_size"]
        orphan = self.store.root / ("f" * 32 + ".original")
        orphan.write_bytes(b"orphan-bytes")
        with patch("im_bridge.attachment_store.MAX_STORAGE_BYTES", used * 2 + len(b"orphan-bytes") - 1):
            with self.assertRaises(AttachmentError) as raised:
                self.upload(key="another")
            self.assertEqual(raised.exception.http_status, 507)
            self.assertFalse(self.upload()["created"])
        self.assertEqual(self.store.read("chat-a", meta["attachment_id"], "original")[0], self.png)

    def test_full_capacity_collects_expired_unbound_uploads_before_rejecting(self):
        meta = self.upload()
        with self.desktop.connect() as db:
            db.execute("UPDATE attachments SET created_at=?", (time.time() - 25 * 3600,))
        with patch("im_bridge.attachment_store.MAX_STORAGE_BYTES", meta["size"] + meta["preview_size"]):
            self.assertTrue(self.upload(key="fresh-after-cleanup")["created"])
        with self.assertRaises(AttachmentError):
            self.store.get("chat-a", meta["attachment_id"])

    def test_missing_and_reported_corrupt_attachments_do_not_break_history(self):
        good, missing, corrupt = [self.upload(key=key) for key in ("good", "missing", "corrupt")]
        key = self.message()
        self.store.bind("chat-a", key, [{"type": "image", "attachment_id": meta["attachment_id"]}
                                       for meta in (good, missing, corrupt)])
        (self.store.root / (missing["attachment_id"] + ".preview")).unlink()
        path = self.store.root / (corrupt["attachment_id"] + ".original")
        path.write_bytes(b"x" * path.stat().st_size)
        with self.assertRaises(AttachmentError):
            self.store.read("chat-a", corrupt["attachment_id"], "original")
        history = self.store.for_message("chat-a", key)
        self.assertEqual([meta["status"] for meta in history], ["ready", "rejected", "rejected"])
        self.assertTrue(history[0]["preview_url"])
        self.assertEqual([meta["preview_url"] for meta in history[1:]], ["", ""])
        self.assertEqual([meta["part_index"] for meta in history], [0, 1, 2])

    def test_second_file_failure_rolls_back_without_ready_records(self):
        original = self.store._write_file
        calls = 0

        def fail_second(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic private disk path")
            return original(*args)

        with patch.object(self.store, "_write_file", side_effect=fail_second):
            with self.assertRaises(AttachmentError) as raised:
                self.upload()
        self.assertNotIn("private", str(raised.exception))
        with self.desktop.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attachments").fetchone()[0], 0)
        self.assertEqual(list(self.store.root.iterdir()), [self.store.root / ".lock"])
        self.assertTrue(self.upload()["created"])

    def test_missing_corrupted_or_symlinked_files_fail_closed_and_record_damage(self):
        for mode in ("missing", "same-size-corruption", "symlink"):
            with self.subTest(mode=mode):
                meta = self.upload(key=mode)
                path = self.store.root / (meta["attachment_id"] + ".original")
                if mode == "missing":
                    path.unlink()
                elif mode == "same-size-corruption":
                    path.write_bytes(b"x" * path.stat().st_size)
                else:
                    path.unlink()
                    path.symlink_to(Path(self.tmp.name) / "outside-file")
                with self.assertRaises(AttachmentError) as raised:
                    self.store.read("chat-a", meta["attachment_id"], "original")
                self.assertEqual(raised.exception.http_status, 409)
                with self.desktop.connect() as db:
                    self.assertEqual(db.execute("SELECT status FROM attachments WHERE attachment_id=?", (meta["attachment_id"],)).fetchone()[0], "rejected")
                if path.is_symlink():
                    path.unlink()

    def test_paths_storage_symlinks_and_tampered_storage_keys_are_rejected(self):
        for name in ("../image.png", "/tmp/image.png", "folder\\image.png", "C:image.png", "bad\x00.png"):
            with self.assertRaises(AttachmentError):
                self.upload(filename=name)
        meta = self.upload()
        with self.desktop.connect() as db:
            db.execute("UPDATE attachments SET storage_key='../outside' WHERE attachment_id=?", (meta["attachment_id"],))
        with self.assertRaises(AttachmentError):
            self.store.read("chat-a", meta["attachment_id"])
        renamed = self.store.root.with_name("saved-attachments")
        self.store.root.rename(renamed)
        self.store.root.symlink_to(renamed, target_is_directory=True)
        with self.assertRaises(AttachmentError):
            AttachmentStore(self.config)
        with self.assertRaises(AttachmentError):
            self.store.get("chat-a", meta["attachment_id"])

    def test_cleanup_preserves_references_and_only_collects_old_unbound_or_owned_files(self):
        bound = self.upload(key="bound")
        unbound = self.upload(key="unbound")
        fresh = self.upload(key="fresh")
        self.store.bind("chat-a", self.message(), [{"type": "image", "attachment_id": bound["attachment_id"]}])
        old = time.time() - 24 * 60 * 60 - 1
        with self.desktop.connect() as db:
            db.execute("UPDATE attachments SET created_at=? WHERE attachment_id IN (?,?)", (old, bound["attachment_id"], unbound["attachment_id"]))
        orphan = self.store.root / ("tmp-" + "f" * 32 + ".part")
        orphan.write_bytes(b"interrupted write")
        os.utime(orphan, (old, old))
        unknown = self.store.root / "do-not-delete.txt"
        unknown.write_bytes(b"unknown file")
        os.utime(unknown, (old, old))
        report = self.store.cleanup()
        self.assertEqual(report["expired"], 1)
        self.assertEqual(report["orphan_files"], 1)
        self.assertTrue(unknown.exists())
        self.assertFalse(orphan.exists())
        self.assertEqual(self.store.get("chat-a", bound["attachment_id"])["status"], "ready")
        self.assertEqual(self.store.get("chat-a", fresh["attachment_id"])["status"], "ready")
        with self.assertRaises(AttachmentError):
            self.store.get("chat-a", unbound["attachment_id"])
        self.assertEqual(self.store.cleanup()["expired"], 0)

    def test_two_process_uploads_share_idempotency(self):
        source = Path(self.tmp.name) / "source.png"
        source.write_bytes(self.png)
        script = """import json,sys
from pathlib import Path
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.attachment_store import AttachmentStore
store=AttachmentStore(Config(session=SessionConfig(db_path=sys.argv[1])))
print(json.dumps(store.upload('chat-a',Path(sys.argv[2]).read_bytes(),'image.png','same-process-key')))
"""
        processes = [subprocess.Popen([sys.executable, "-c", script, self.config.session.db_path, str(source)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            results.append(json.loads(stdout))
        self.assertEqual(results[0]["attachment_id"], results[1]["attachment_id"])
        self.assertEqual(sorted(result["created"] for result in results), [False, True])

    def test_document_retry_and_unrelated_admission_during_parse(self):
        from im_bridge.message_router import IncomingMessage
        from im_bridge.reception_store import ReceptionStore
        from im_bridge.file_ingestion import preview

        reception = ReceptionStore(self.config, self.store)
        previous = self.upload()
        entered, release = threading.Event(), threading.Event()
        def slow(*args, **kwargs):
            entered.set()
            if not release.wait(4):
                raise AssertionError("another chat waited for the parser")
            return preview(*args, **kwargs)
        with patch("im_bridge.file_ingestion.preview", side_effect=slow) as parser, ThreadPoolExecutor(3) as pool:
            args = ("chat-a", b"sample", "notes.txt", "doc-1")
            first = pool.submit(self.store.upload_file, *args)
            self.assertTrue(entered.wait(2))
            duplicate = pool.submit(self.store.upload_file, *args)
            try:
                text = IncomingMessage("desktop", "hello", "text", "chat-b", "local-owner",
                                       platform_msg_id="other", history_conversation_id="chat-b")
                self.assertEqual(pool.submit(reception.accept, text).result(2)["status"], "accepted")
                self.assertEqual(self.store.read("chat-a", previous["attachment_id"], "original")[0], self.png)
                self.assertEqual(self.store.cleanup()["expired"], 0)
            finally:
                release.set()
            self.assertEqual(first.result()["attachment_id"], duplicate.result()["attachment_id"])
            with self.assertRaises(AttachmentError) as conflict:
                self.store.upload_file("chat-a", b"different", "notes.txt", "doc-1")
            self.assertEqual(conflict.exception.http_status, 409)
            self.assertEqual(parser.call_count, 1)

    def test_concurrent_uploads_serialize_image_decode_memory(self):
        from im_bridge import attachment_store as module
        decode = module._decode
        start = threading.Barrier(2)
        counter = threading.Lock()
        active = peak = 0
        stores = (self.store, AttachmentStore(self.config))

        def observed(*args):
            nonlocal active, peak
            with counter:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.03)
                return decode(*args)
            finally:
                with counter:
                    active -= 1

        def upload(index):
            start.wait(timeout=5)
            return stores[index].upload("chat-a", self.png, "image.png", "parallel-" + str(index))

        with patch.object(module, "_decode", side_effect=observed), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(upload, (0, 1)))
        self.assertTrue(all(result["created"] for result in results))
        self.assertEqual(peak, 1)

    def test_import_does_not_require_pillow(self):
        script = """import builtins
real=builtins.__import__
def no_pillow(name,*args,**kwargs):
    if name=='PIL' or name.startswith('PIL.'):
        raise AssertionError('optional Pillow imported eagerly')
    return real(name,*args,**kwargs)
builtins.__import__=no_pillow
import im_bridge.attachment_store
"""
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class AttachmentMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(db_path=str(Path(self.tmp.name) / "sessions.db")))
        self.desktop = DesktopStore(self.config)
        with self.desktop.connect() as db:
            db.execute("INSERT INTO conversations VALUES ('old-chat','desktop','','old-chat','既有会话',1,'',1)")
            db.execute("""INSERT INTO chat_messages
                (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES ('old-chat','old-message','user','owner','本人','','原有历史，保持原文','[]','received',1)""")

    def test_old_desktop_history_survives_additive_versioned_attachment_schema(self):
        before = self.desktop.messages("old-chat")
        with self.desktop.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone())
        AttachmentStore(self.config)
        self.assertEqual(self.desktop.messages("old-chat"), before)
        with self.desktop.connect() as db:
            rows = db.execute("SELECT component,version FROM schema_migrations").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("attachments", 1)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 0)

    def test_repeated_initialization_records_version_once_without_changing_timestamp(self):
        AttachmentStore(self.config)
        with self.desktop.connect() as db:
            db.execute("INSERT INTO schema_migrations VALUES ('another-component',9,1)")
            before = db.execute("SELECT applied_at FROM schema_migrations WHERE component='attachments'").fetchone()[0]
        AttachmentStore(self.config)
        AttachmentStore(self.config)
        with self.desktop.connect() as db:
            rows = db.execute("SELECT version,applied_at FROM schema_migrations WHERE component='attachments'").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(1, before)])

    def test_future_attachment_version_is_rejected_without_schema_or_history_changes(self):
        with self.desktop.connect() as db:
            db.execute("CREATE TABLE schema_migrations(component TEXT,version INTEGER,applied_at REAL,PRIMARY KEY(component,version))")
            db.execute("INSERT INTO schema_migrations VALUES ('attachments',2,1)")
        with self.desktop.connect() as db:
            before = list(db.iterdump())
        with self.assertRaises(AttachmentError) as raised:
            AttachmentStore(self.config)
        self.assertEqual(raised.exception.code, "unsupported_attachment_schema")
        with self.desktop.connect() as db:
            self.assertEqual(list(db.iterdump()), before)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='attachments'").fetchone())

    def test_schema_failure_rolls_back_new_tables_and_version_together(self):
        # A conflicting pre-existing object makes a late index creation fail.
        with self.desktop.connect() as db:
            db.execute("CREATE TABLE message_attachments(unexpected TEXT)")
        before = self.desktop.messages("old-chat")
        with self.assertRaises(sqlite3.OperationalError):
            AttachmentStore(self.config)
        with self.desktop.connect() as db:
            for name in ("attachments", "message_attachment_sets", "schema_migrations"):
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone())
        self.assertEqual(self.desktop.messages("old-chat"), before)


if __name__ == "__main__":
    unittest.main()
