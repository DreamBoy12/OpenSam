"""Conversation-scoped, verified ZIP storage. File and member names are generated locally."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
import re
import stat
import time
import uuid
import zipfile
import zlib

from .attachment_store import AttachmentError, MAX_STORAGE_BYTES, STAGING_TTL_SECONDS

BATCH_BYTES = 24 * 1024 * 1024
MAX_BUNDLE = 32 * 1024 * 1024
ARCHIVE_NAME = re.compile(r"archive-[0-9a-f]{32}\.zip\Z")


def _error(code, message, status=409):
    raise AttachmentError(code, message, status)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",",":")).encode()


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS attachment_archives(
        id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), manifest TEXT NOT NULL,
        digest TEXT NOT NULL, size INTEGER NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS archived_attachments(
        attachment_id TEXT PRIMARY KEY REFERENCES attachments(attachment_id),
        archive_id TEXT NOT NULL REFERENCES attachment_archives(id))""")
    db.execute("CREATE INDEX IF NOT EXISTS archive_conversation ON attachment_archives(conversation_id,created_at)")


def registered(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='attachment_archives'").fetchone() is not None


def archive_name(identity):
    if not re.fullmatch(r"[0-9a-f]{32}", identity):
        _error("invalid_archive", "归档编号无效。", 422)
    return "archive-"+identity+".zip"


def get_bundle(db, cid, identity):
    archive_name(identity)
    if registered(db):
        row = db.execute("SELECT * FROM attachment_archives WHERE conversation_id=? AND id=?", (cid,identity)).fetchone()
        if row is not None: return row
    _error("archive_missing", "本会话没有该归档。", 404)


def location(db, aid):
    if not registered(db): return None
    return db.execute("""SELECT b.* FROM archived_attachments a JOIN attachment_archives b ON b.id=a.archive_id
                         WHERE a.attachment_id=?""", (aid,)).fetchone()


@contextmanager
def open_bundle(directory, row):
    try:
        fd = os.open(archive_name(row["id"]), os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != row["size"] or info.st_size > MAX_BUNDLE:
                raise ValueError()
            yield stream
    except (OSError, EOFError, ValueError, KeyError, zipfile.BadZipFile, zlib.error, RuntimeError) as error:
        if isinstance(error, AttachmentError): raise
        raise AttachmentError("archive_unavailable", "归档缺失或损坏，请从导出的副本恢复。", 409) from None


def member(archive, name, size, digest):
    entry = archive.getinfo(name)
    if entry.file_size != size or size > 10 * 1024 * 1024 or size < 0:
        raise ValueError("archive member size mismatch")
    with archive.open(entry) as stream:
        data = stream.read(size+1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("archive member checksum mismatch")
    return data


def archived_bytes(directory, bundle, row, key, size, digest):
    if not bundle or bundle["conversation_id"] != row["conversation_id"]:
        _error("attachment_unavailable", "找不到原件或其会话归档。")
    with open_bundle(directory,bundle) as stream, zipfile.ZipFile(stream) as archive:
        return member(archive,key,size,digest)


def _files(item):
    return ((item["storage_key"],item["byte_size"],item["content_hash"]),
            (item["preview_storage_key"],item["preview_byte_size"],item["preview_hash"]))


def _evidence_revision(db, cid):
    """Freeze ownership evidence without exporting memory text or checkpoint contents."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    queries = {
        "agent_conversation_state": "SELECT agent_thread_id,last_committed_checkpoint_id,memory_state_json FROM agent_conversation_state WHERE conversation_id=?",
        "reception_memory_versions": "SELECT version,completed_seq FROM reception_memory_versions WHERE conversation_id=?",
        "engineering_jobs": "SELECT job_id,request_hash FROM engineering_jobs WHERE conversation_id=? ORDER BY job_id",
        "engineering_context_updates": "SELECT update_id,request_hash,state FROM engineering_context_updates WHERE conversation_id=? ORDER BY update_id",
    }
    revision = hashlib.sha256()
    for table, query in queries.items():
        if table in tables:
            for row in db.execute(query, (cid,)):
                revision.update(encoded([table, *row]))
    return revision.hexdigest()


def _manifest(db, cid, aids=None):
    clause = ""
    params = [cid]
    if aids is not None:
        clause = " AND a.attachment_id IN (" + ",".join("?" for _ in aids) + ")"
        params.extend(aids)
    elif registered(db):
        clause = " AND NOT EXISTS(SELECT 1 FROM archived_attachments z WHERE z.attachment_id=a.attachment_id)"
    rows = db.execute("""SELECT a.* FROM attachments a WHERE a.conversation_id=? AND a.status='ready'"""
                      +clause+" ORDER BY a.created_at,a.attachment_id LIMIT 129", params)
    items, size = [], 0
    for row in rows:
        if len(items) == 128 or size+row["byte_size"]+row["preview_byte_size"]>BATCH_BYTES:
            break
        item = {key:row[key] for key in ("attachment_id","original_name","mime_type","storage_key","byte_size","content_hash",
                                          "preview_storage_key","preview_byte_size","preview_hash","preview_mime_type")}
        item["references"] = [dict(r) for r in db.execute("""SELECT m.message_key,m.part_index FROM message_attachments m
            JOIN chat_messages c USING(message_key) WHERE m.attachment_id=? AND c.conversation_id=? ORDER BY c.id,m.part_index""",
            (row["attachment_id"],cid))]
        items.append(item)
        size += row["byte_size"]+row["preview_byte_size"]
    return {"format":"sam-conversation-attachments-1","conversation_id":cid,"items":items,"bytes":size,
            "evidence_sha256":_evidence_revision(db, cid)}


def _busy(db, cid):
    for table,column,states in (("agent_turns","status",("accepted","interpreting","needs_reconciliation")),
                                 ("engineering_jobs","status",("queued","dispatching","running","needs_reconciliation")),
                                 ("engineering_context_updates","state",("queued",)),
                                 ("reception_memory_jobs","status",("pending","running","failed")),
                                 ("executions","state",("running",))):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            marks = ",".join("?" for _ in states)
            if db.execute(f"SELECT 1 FROM {table} WHERE conversation_id=? AND {column} IN ({marks}) LIMIT 1",
                          (cid,*states)).fetchone(): return True
    return False


def overview(store, cid):
    with store._locked() as directory, store._connect() as db:
        db.execute("BEGIN")
        store._conversation(db,cid)
        plan = _manifest(db,cid)
        bundles = []
        archive_bytes = 0
        cold_filter = ""
        if registered(db):
            bundles = [dict(r) for r in db.execute("""SELECT id,size,digest,state,created_at FROM attachment_archives
                WHERE conversation_id=? ORDER BY created_at DESC""",(cid,))]
            for (identity,) in db.execute("SELECT id FROM attachment_archives"):
                try:
                    archive_bytes += os.stat(archive_name(identity),dir_fd=directory,follow_symlinks=False).st_size
                except FileNotFoundError:
                    pass
            cold_filter = " AND NOT EXISTS (SELECT 1 FROM archived_attachments z WHERE z.attachment_id=a.attachment_id)"
        entries = db.execute("""SELECT a.conversation_id,c.title,SUM(a.byte_size) AS originals,
            SUM(a.preview_byte_size) AS previews,SUM(a.byte_size+a.preview_byte_size) AS bytes
            FROM attachments a JOIN conversations c ON a.conversation_id=c.id
            WHERE a.status='ready' GROUP BY a.conversation_id ORDER BY bytes DESC""").fetchall()
        eligible = db.execute("""SELECT COALESCE(SUM(byte_size+preview_byte_size),0) FROM attachments a
            WHERE status='ready' AND created_at<? AND NOT EXISTS(SELECT 1 FROM message_attachments m
            WHERE m.attachment_id=a.attachment_id)""" + cold_filter,(time.time()-STAGING_TTL_SECONDS,)).fetchone()[0]
        db_size = sum(path.stat().st_size for path in (store.path,store.path.with_name(store.path.name+"-wal")) if path.is_file())
        return {"quota":MAX_STORAGE_BYTES,"hot_bytes":store.hot_bytes(directory,db),"archive_bytes":archive_bytes,
                "database_bytes":db_size,"expired_staging_bytes":eligible,
                "conversations":[dict(r) for r in entries],"busy":_busy(db,cid),"bundles":bundles,
                "proposal":hashlib.sha256(encoded(plan)).hexdigest(),"batch_bytes":plan["bytes"],"batch_count":len(plan["items"]),
                "candidates":[{"id":i["attachment_id"],"name":i["original_name"],"size":i["byte_size"],
                               "references":len(i["references"])} for i in plan["items"]]}


def verify(data, plan):
    if len(data)>MAX_BUNDLE: _error("archive_size", "归档超过单批预算。",413)
    expected = {"manifest.json"}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = encoded(plan)
            member(archive,"manifest.json",len(manifest),hashlib.sha256(manifest).hexdigest())
            items = plan["items"]
            if plan.get("format") != "sam-conversation-attachments-1" or not 1 <= len(items) <= 128:
                raise ValueError("unsupported manifest")
            expanded = 0
            for item in items:
                aid = item["attachment_id"]
                if (not re.fullmatch(r"[a-f0-9]{32}", aid) or item["storage_key"] != aid + ".original"
                        or item["preview_storage_key"] != aid + ".preview"):
                    raise ValueError("invalid archive member")
                for key, size, digest in _files(item):
                    expanded += size
                    if key in expected or expanded > BATCH_BYTES:
                        raise ValueError("duplicate or oversized member")
                    expected.add(key)
                    member(archive, key, size, digest)
            if expanded != plan["bytes"]:
                raise ValueError("invalid archive total")
            if sorted(archive.namelist()) != sorted(expected):
                raise ValueError()
    except (KeyError, TypeError, EOFError, zipfile.BadZipFile, ValueError, RuntimeError, zlib.error) as error:
        raise AttachmentError("archive_invalid","归档条目与原件校验不一致。",409) from error


def create(store, cid, proposal):
    # Compression and verification run outside the shared attachment lock.
    with store._file_lock(store.path.parent, ".attachment-archive.lock", time.monotonic()+1):
        with store._connect() as db:
            store._conversation(db,cid)
            db.execute("BEGIN")
            plan = _manifest(db,cid)
        manifest = encoded(plan)
        if not plan["items"] or hashlib.sha256(manifest).hexdigest() != proposal:
            _error("archive_changed","待归档资料已改变，请刷新后重试。")
        if len(manifest)>2*1024*1024:
            _error("archive_references_large","本批关联记录超过归档预算。",413)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer,"w",zipfile.ZIP_DEFLATED,compresslevel=3) as archive:
            archive.writestr("manifest.json",manifest)
            for item in plan["items"]:
                for mode,key in (("original",item["storage_key"]),("preview",item["preview_storage_key"])):
                    data,_ = store.read(cid,item["attachment_id"],mode)
                    archive.writestr(key,data)
        data = buffer.getvalue()
        verify(data,plan)
        digest = hashlib.sha256(data).hexdigest()
        identity = uuid.uuid4().hex
        name = archive_name(identity)
        with store._locked() as directory, store._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            schema(db)
            if _manifest(db,cid,[i["attachment_id"] for i in plan["items"]]) != plan:
                _error("archive_changed","导出期间资料或消息引用已改变。")
            prior = db.execute("SELECT id FROM attachment_archives WHERE conversation_id=? AND manifest=? AND state='verified'",
                               (cid,manifest.decode())).fetchone()
            if prior: return {"id":prior[0]}
            store._write_file(directory,name,data)
            try:
                os.fsync(directory)
                db.execute("INSERT INTO attachment_archives VALUES (?,?,?,?,?,'verified',?)",
                           (identity,cid,manifest.decode(),digest,len(data),time.time()))
                db.commit()
            except BaseException:
                os.unlink(name,dir_fd=directory)
                raise
        return {"id":identity}


def bundle_bytes(store, cid, identity):
    with store._locked() as directory, store._connect() as db:
        row = get_bundle(db,cid,identity)
        if not 0 < row["size"] <= MAX_BUNDLE:
            _error("archive_unavailable", "归档大小与登记不符。")
        return store._read_file(directory,archive_name(identity),row["size"],row["digest"])


def change_storage(store, cid, identity, action):
    with store._file_lock(store.path.parent, ".attachment-archive.lock", time.monotonic()+1):
        with store._connect() as db:
            row = get_bundle(db,cid,identity)
            plan = json.loads(row["manifest"])
        data = bundle_bytes(store,cid,identity)
        verify(data,plan)
        aids = [item["attachment_id"] for item in plan["items"]]
        with store._locked() as directory, store._connect() as db, zipfile.ZipFile(io.BytesIO(data)) as archive:
            db.execute("BEGIN IMMEDIATE")
            row = get_bundle(db,cid,identity)
            if row["state"] == ("archived" if action=="archive" else "restored"):
                # A committed archive may still have hot duplicates after a crash.
                if action=="restore": return {"saved":True}
            if _busy(db,cid):
                _error("archive_busy","该会话还有未完成的任务或记忆，请处理后重试。")
            if action=="archive" and row["state"] != "archived" and _manifest(db,cid,aids) != plan:
                _error("archive_changed","消息引用已改变，请重新生成归档。")
            # Only this bundle may move these immutable IDs. Persist verified
            # cold references BEFORE unlink, so a crash leaves two valid copies.
            files = [v for item in plan["items"] for v in _files(item)]
            for item in plan["items"]:
                other = location(db,item["attachment_id"])
                if other and other["id"] != identity:
                    _error("archive_changed","资料已由其他归档接管。")
            if action == "archive":
                for key,size,digest in files:
                    try: os.stat(key,dir_fd=directory,follow_symlinks=False)
                    except FileNotFoundError:
                        if row["state"] == "archived": continue
                        _error("attachment_unavailable","活动原件不完整，无法释放。")
                    store._read_file(directory,key,size,digest)
                db.executemany("INSERT OR REPLACE INTO archived_attachments VALUES (?,?)", [(aid,identity) for aid in aids])
                db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('attachments',2,?)",(time.time(),))
                db.execute("UPDATE attachment_archives SET state='archived' WHERE id=?", (identity,))
                db.commit()
                for key,_,_ in files:
                    try: os.unlink(key,dir_fd=directory)
                    except FileNotFoundError: pass
            else:
                if row["state"] != "archived": _error("archive_not_active","此归档尚未释放活动副本。")
                missing = []
                for key,size,digest in files:
                    try: os.stat(key,dir_fd=directory,follow_symlinks=False)
                    except FileNotFoundError: missing.append((key,size,digest))
                    else: store._read_file(directory,key,size,digest)
                if store.hot_bytes(directory,db) + sum(item[1] for item in missing) > MAX_STORAGE_BYTES:
                    _error("archive_capacity","活动空间不足，请先整理其他资料。",507)
                for key,size,digest in missing:
                    store._write_file(directory,key,member(archive,key,size,digest))
                os.fsync(directory)
                db.execute("DELETE FROM archived_attachments WHERE archive_id=?", (identity,))
                db.execute("UPDATE attachment_archives SET state='restored' WHERE id=?", (identity,))
                if not db.execute("SELECT 1 FROM archived_attachments LIMIT 1").fetchone():
                    db.execute("DELETE FROM schema_migrations WHERE component='attachments' AND version=2")
            os.fsync(directory)
        return {"saved":True}


def discard_copy(store, cid, identity):
    """Only discard a ZIP with no cold references. Hot evidence remains authoritative."""
    with store._locked() as directory, store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = get_bundle(db, cid, identity)
        if row["state"] == "archived" or db.execute("SELECT 1 FROM archived_attachments WHERE archive_id=?", (identity,)).fetchone():
            _error("archive_in_use", "先恢复活动副本，再移除此归档。")
        db.execute("DELETE FROM attachment_archives WHERE id=?", (identity,))
        db.commit()
        try:
            os.unlink(archive_name(identity), dir_fd=directory)
        except FileNotFoundError:
            pass
        os.fsync(directory)
        return {"saved": True}


def recover_export(store, cid, identity, data):
    """Accept only the byte-identical export registered in this conversation."""
    with store._locked() as directory, store._connect() as db:
        row = get_bundle(db,cid,identity)
        if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["digest"]:
            _error("archive_mismatch","请选择该会话导出的原始归档。")
        verify(data, json.loads(row["manifest"]))
        name = archive_name(identity)
        temporary = "tmp-"+uuid.uuid4().hex+".part"
        try:
            store._write_file(directory,temporary,data)
            os.replace(temporary,name,src_dir_fd=directory,dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try: os.unlink(temporary,dir_fd=directory)
            except FileNotFoundError: pass
    return {"saved":True}


def mount_archive_api(app, desktop, storage):
    from fastapi import HTTPException, Request
    from fastapi.responses import Response
    from starlette.concurrency import run_in_threadpool

    def call(fn, cid, *args):
        if not desktop.conversation(cid): raise HTTPException(404, "会话不存在")
        try: return fn(storage(), cid, *args)
        except AttachmentError as exc: raise HTTPException(exc.http_status, str(exc)) from None

    @app.get("/conversations/{cid}/storage")
    def capacity(cid: str):
        return call(overview,cid)

    @app.post("/conversations/{cid}/archives")
    def create_archive(cid: str, body: dict):
        return call(create,cid,body.get("proposal",""))

    @app.get("/conversations/{cid}/archives/{identity}")
    def download(cid: str, identity: str):
        return Response(call(bundle_bytes,cid,identity),media_type="application/zip",
                        headers={"Cache-Control":"no-store","Content-Disposition":"attachment; filename=sam-archive.zip"})

    @app.delete("/conversations/{cid}/archives/{identity}")
    def remove_copy(cid: str, identity: str):
        return call(discard_copy, cid, identity)

    @app.put("/conversations/{cid}/archives/{identity}")
    async def replace_copy(cid: str, identity: str, request: Request):
        if not desktop.conversation(cid): raise HTTPException(404,"会话不存在")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw)+len(chunk)>MAX_BUNDLE: raise HTTPException(413,"归档太大")
            raw.extend(chunk)
        return await run_in_threadpool(call,recover_export,cid,identity,bytes(raw))

    @app.post("/conversations/{cid}/archives/{identity}/{action}")
    def update_storage(cid: str, identity: str, action: str):
        if action not in {"archive","restore"}: raise HTTPException(404)
        return call(change_storage,cid,identity,action)
