"""Durable engineering-result delivery. Unknown writes are never retried blindly."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from .progress import safe_text
from .reply_delivery import chunks
from .reception_store import TurnOwner, _owner_dead


MAX_ATTEMPTS = 3
ROUTE_FIELDS = ("platform", "bot_instance", "chat_id", "sender_id", "sender_corp_id", "is_direct", "platform_msg_id")
RECEIPT_FIELDS = {"kind", "message_id", "process_query_key", "open_task_id", "accepted", "chat_id"}


class DeliveryError(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _receipt(value):
    if not isinstance(value, dict) or set(value) - RECEIPT_FIELDS:
        raise DeliveryError("送达回执结构无效。")
    for key, item in value.items():
        if key == "accepted":
            if type(item) is not bool: raise DeliveryError("送达回执结构无效。")
        elif not isinstance(item, str) or len(item) > 1024 or any(ord(c) < 32 for c in item):
            raise DeliveryError("送达回执结构无效。")
    body = _json(value)
    if safe_text(body, len(body)) != body:
        raise DeliveryError("送达回执包含不可保存内容。")
    return body


class DeliveryQueue:
    table = "delivery_outbox"
    channels = None

    def __init__(self, config):
        self.path = Path(config.session.db_path).resolve().with_name("desktop.sqlite3")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.ensure_schema_tx(db)

    @contextmanager
    def connect(self):
        if self.path.is_symlink(): raise DeliveryError("送达数据库路径无效。")
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db: yield db
        finally:
            db.close()

    @staticmethod
    def _row(row):
        if row is None:return None
        value=dict(row); value["route"]=json.loads(value.pop("route_json")); value["receipt"]=json.loads(value.pop("receipt_json"))
        return value

    def get(self, delivery_id):
        with self.connect() as db:return self._row(db.execute(f"SELECT * FROM {self.table} WHERE delivery_id=?",(delivery_id,)).fetchone())

    @staticmethod
    def _match(row, claim):
        if row is None or any(row[k]!=claim[k] for k in ("delivery_id","owner_id","owner_pid","owner_started","owner_epoch")):
            raise DeliveryError("送达拥有者已失效。")

    def recover(self):
        with self.connect() as db:
            pending=[dict(r) for r in db.execute(f"SELECT * FROM {self.table} WHERE status='sending'")]
        count=0
        for row in pending:
            if not _owner_dead(TurnOwner(row["owner_id"],row["owner_pid"],row["owner_started"])):continue
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current=db.execute(f"SELECT * FROM {self.table} WHERE delivery_id=?",(row["delivery_id"],)).fetchone()
                try:
                    self._match(current,row)
                except DeliveryError:
                    continue  # Another process already reclaimed this exact owner.
                if current["status"]!='sending':continue
                invoked=current["invoked_at"] is not None
                db.execute(f"UPDATE {self.table} SET status=?,error_code=?,updated_at=? WHERE delivery_id=? AND status='sending'",
                    ("unknown" if invoked else "pending","sender_lost_after_invoke" if invoked else "sender_lost_before_invoke",time.time(),row["delivery_id"]))
                count+=1
        return count

    def claim(self, owner=None):
        owner=owner or TurnOwner.current()
        channels = self.channels or ()
        condition = " AND d.channel IN (" + ",".join("?" for _ in channels) + ")" if self.channels is not None else ""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute(f"""SELECT d.* FROM {self.table} d WHERE d.status='pending' AND d.next_attempt_at<=? {condition}
                AND NOT EXISTS(SELECT 1 FROM {self.table} p WHERE p.event_id=d.event_id
                    AND p.part_index<d.part_index AND p.status!='sent') ORDER BY d.created_at,d.part_index LIMIT 1""",(time.time(), *channels)).fetchone()
            if row is None:return None
            db.execute(f"""UPDATE {self.table} SET status='sending',owner_id=?,owner_pid=?,owner_started=?,
                owner_epoch=owner_epoch+1,attempts=attempts+1,invoked_at=NULL,updated_at=? WHERE delivery_id=? AND status='pending'""",
                (owner.owner_id,owner.pid,owner.started,time.time(),row["delivery_id"]))
            return self._row(db.execute(f"SELECT * FROM {self.table} WHERE delivery_id=?",(row["delivery_id"],)).fetchone())

    def mark_invoked(self, claim):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute(f"SELECT * FROM {self.table} WHERE delivery_id=?",(claim["delivery_id"],)).fetchone(); self._match(row,claim)
            if row["status"]!='sending' or row["invoked_at"] is not None:raise DeliveryError("送达调用不能重复启动。")
            db.execute(f"UPDATE {self.table} SET invoked_at=?,updated_at=? WHERE delivery_id=?",(time.time(),time.time(),row["delivery_id"]))

    def finish(self, claim, outcome):
        status, code = outcome.status, outcome.error_code
        if status not in {"sent","failed","unknown","retry"} or (code and not re.fullmatch(r"[a-z][a-z0-9_]{0,63}",code)):
            raise DeliveryError("送达状态无效。")
        receipt=_receipt(outcome.receipt)
        if status=='sent' and not outcome.receipt.get("accepted"):raise DeliveryError("缺少明确平台回执。")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute(f"SELECT * FROM {self.table} WHERE delivery_id=?",(claim["delivery_id"],)).fetchone(); self._match(row,claim)
            if row["status"]!='sending':raise DeliveryError("送达不在处理中。")
            if status=='sent' and row["invoked_at"] is None:
                raise DeliveryError("平台送达缺少已启动记录。")
            if status=='retry':
                if not outcome.definitely_not_sent:status,code='unknown','retry_without_evidence'
                elif row["attempts"]>=MAX_ATTEMPTS:status,code='failed','retry_exhausted'
                else:status='pending'
            next_at=time.time()+min(60,2**row["attempts"]) if status=='pending' else 0
            db.execute(f"""UPDATE {self.table} SET status=?,receipt_json=?,platform_message_id=?,error_code=?,
                next_attempt_at=?,updated_at=? WHERE delivery_id=?""",
                (status,receipt,outcome.receipt.get("message_id",""),code,next_at,time.time(),row["delivery_id"]))
            self.after_finish(db, row, outcome, status, code)

    def after_finish(self, db, row, outcome, status, code):
        """Optional transactional follow-up after a persisted send outcome."""


class OutboxStore(DeliveryQueue):
    @staticmethod
    def ensure_schema_tx(db):
        db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(component TEXT NOT NULL,version INTEGER NOT NULL,
            applied_at REAL NOT NULL,PRIMARY KEY(component,version))""")
        version = db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='delivery'").fetchone()[0]
        if version is not None and version != 1: raise DeliveryError("送达数据库版本不受支持。")
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_outbox(
            delivery_id TEXT PRIMARY KEY,event_id TEXT NOT NULL,conversation_id TEXT NOT NULL,job_id TEXT NOT NULL,
            source_turn_id TEXT NOT NULL,channel TEXT NOT NULL,identity_ref TEXT NOT NULL,destination_ref TEXT NOT NULL,
            reply_message_id TEXT NOT NULL,route_json TEXT NOT NULL,part_index INTEGER NOT NULL,part_count INTEGER NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,payload_ref TEXT NOT NULL,payload_text TEXT NOT NULL,payload_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','sending','sent','failed','unknown')),
            owner_id TEXT NOT NULL DEFAULT '',owner_pid INTEGER NOT NULL DEFAULT 0,owner_started TEXT NOT NULL DEFAULT '',
            owner_epoch INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at REAL NOT NULL DEFAULT 0,
            invoked_at REAL,platform_message_id TEXT NOT NULL DEFAULT '',receipt_json TEXT NOT NULL DEFAULT '{}',
            error_code TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,updated_at REAL NOT NULL,
            UNIQUE(event_id,channel,destination_ref,part_index),
            FOREIGN KEY(event_id) REFERENCES agent_events(event_id),
            FOREIGN KEY(conversation_id) REFERENCES conversations(id),FOREIGN KEY(job_id) REFERENCES engineering_jobs(job_id),
            FOREIGN KEY(source_turn_id) REFERENCES agent_turns(turn_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS delivery_pending ON delivery_outbox(status,next_attempt_at,created_at)")
        db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('delivery',1,?)", (time.time(),))

    @staticmethod
    def enqueue_tx(db, job, *, event_id, public_result, source_metadata):
        """Called in the SAME transaction as engineering result and job.result."""
        job = dict(job)
        cid, jid = job["conversation_id"], job["job_id"]
        if job["status"] not in {"succeeded", "failed", "cancelled"} or not job.get("result_message_key"):
            raise DeliveryError("只能为已保存的工程结果建立送达记录。")
        saved = db.execute("SELECT public_result_json FROM engineering_results WHERE job_id=?", (jid,)).fetchone()
        event = db.execute("SELECT 1 FROM agent_events WHERE event_id=? AND job_id=? AND conversation_id=? AND kind='job.result'",
                           (event_id,jid,cid)).fetchone()
        turn = db.execute("SELECT source_metadata_json FROM agent_turns WHERE turn_id=? AND conversation_id=?",
                          (job["source_turn_id"],cid)).fetchone()
        if not saved or not event or not turn or json.loads(saved[0]) != public_result or json.loads(turn[0]) != source_metadata:
            raise DeliveryError("工程送达来源与权威结果不一致。")
        prior = db.execute("SELECT delivery_id FROM delivery_outbox WHERE event_id=? ORDER BY part_index", (event_id,)).fetchall()
        if prior: return [row[0] for row in prior]
        route = {name: source_metadata.get(name, False if name == "is_direct" else "") for name in ROUTE_FIELDS}
        identity = source_metadata.get("delivery_identity_ref", "")
        text = public_result.get("text", "")
        if not isinstance(text,str) or not text.strip() or safe_text(text,len(text)) != text:
            raise DeliveryError("工程公开正文未通过送达检查。")
        channel = route["platform"]
        status, code = "pending", ""
        if channel == "desktop": status = "sent"
        elif channel not in {"dingtalk", "feishu"}: status,code = "failed","channel_unsupported"
        elif (str(route["bot_instance"]).startswith("dws-personal:")
              or not isinstance(identity,str) or not re.fullmatch(r"delivery-v1:[0-9a-f]{64}",identity)):
            status,code = "failed","identity_unverified"
        elif not route["chat_id"] or not route["sender_id"] or not route["platform_msg_id"]:
            status,code = "failed","route_incomplete"
        if public_result.get("files"):
            status,code = "failed","output_attachments_unsupported"
        parts = list(chunks(text, 3000))
        if len(parts)>32: raise DeliveryError("工程送达正文超过分段预算。")
        destination = route["sender_id"] if route["is_direct"] else route["chat_id"]
        now, result = time.time(), []
        for index, part in enumerate(parts):
            digest = hashlib.sha256((event_id+":"+str(index)).encode()).hexdigest()
            did = "delivery_" + digest[:32]
            receipt = {"kind":"local_history","accepted":True} if status=="sent" else {}
            db.execute("""INSERT INTO delivery_outbox(delivery_id,event_id,conversation_id,job_id,source_turn_id,
                channel,identity_ref,destination_ref,reply_message_id,route_json,part_index,part_count,idempotency_key,
                payload_ref,payload_text,payload_hash,status,receipt_json,error_code,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (did,event_id,cid,jid,job["source_turn_id"],channel,identity,destination,route["platform_msg_id"],_json(route),
                 index,len(parts),digest[:48],job["result_message_key"],part,hashlib.sha256(part.encode()).hexdigest(),
                 status,_receipt(receipt),code,now,now))
            result.append(did)
        return result

    def for_job(self, job_id, cid=None):
        with self.connect() as db:
            return [self._row(r) for r in db.execute("SELECT * FROM delivery_outbox WHERE job_id=? AND (? IS NULL OR conversation_id=?) ORDER BY part_index",(job_id,cid,cid))]

    def source(self, claim):
        with self.connect() as db:
            row=db.execute("""SELECT t.source_metadata_json,m.text FROM agent_turns t JOIN chat_messages m
                ON m.message_key=t.source_message_key AND m.conversation_id=t.conversation_id
                WHERE t.turn_id=? AND t.conversation_id=?""",(claim["source_turn_id"],claim["conversation_id"])).fetchone()
            result=db.execute("SELECT public_result_json FROM engineering_results WHERE job_id=?",(claim["job_id"],)).fetchone()
        if row is None or result is None:raise DeliveryError("送达来源缺失。")
        source=json.loads(row[0]); source["text"]=row[1]
        if ({name:source.get(name,False if name=='is_direct' else '') for name in ROUTE_FIELDS}!=claim["route"]
                or source.get("delivery_identity_ref","")!=claim["identity_ref"]):raise DeliveryError("送达路由已改变。")
        parts=list(chunks(json.loads(result[0])["text"],3000))
        if (len(parts)!=claim["part_count"] or parts[claim["part_index"]]!=claim["payload_text"]
                or hashlib.sha256(claim["payload_text"].encode()).hexdigest()!=claim["payload_hash"]):
            raise DeliveryError("送达正文与原结果不一致。")
        return source
