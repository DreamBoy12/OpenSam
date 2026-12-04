"""Transactional P3 reception records in the existing desktop database.

This module does not run models, checkpoints, jobs, or delivery workers. The
checkpoint owner must hold its conversation lock and verify a terminal checkpoint
before projection. A lease expiry alone never authorizes ownership takeover.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from .attachment_store import AttachmentStore
from .channel_status import process_started
from .desktop_store import DesktopStore
from .progress import safe_text


FINAL_STATUSES = frozenset({"answered", "awaiting_user", "engineering_simulated", "engineering_queued", "failed"})
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
MAX_MEMORY_BYTES = 64 * 1024


class ReceptionStoreError(ValueError):
    def __init__(self, code, message, http_status=409):
        super().__init__(message)
        self.code, self.http_status = code, http_status


@dataclass(frozen=True)
class TurnOwner:
    owner_id: str
    pid: int
    started: str

    @classmethod
    def current(cls):
        pid = os.getpid()
        started = process_started(pid)
        if not started:
            raise ReceptionStoreError("owner_unknown", "无法确认接待进程身份。")
        started_hash = hashlib.sha256(started.encode()).hexdigest()[:16]
        return cls(f"{uuid.uuid4().hex}-{pid}-{started_hash}", pid, started)


def _owner_dead(owner):
    """A missing PID or a positively different start identity proves the old owner ended."""
    try:
        os.kill(owner.pid, 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    try:
        observed = process_started(owner.pid)
    except Exception:
        return False
    return bool(observed and observed != owner.started)


def _identity(value, limit=512):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ReceptionStoreError("invalid_reception_identity", "接待消息标识无效。", 422)
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _canonical_parts(parts):
    """Normalize identity without touching image files, including completed retries."""
    if not isinstance(parts, list) or len(parts) > 128:
        raise ReceptionStoreError("invalid_reception_input", "消息内容格式无效。", 422)
    normalized, characters, images = [], 0, 0
    for part in parts:
        if not isinstance(part, dict):
            raise ReceptionStoreError("invalid_reception_input", "消息内容格式无效。", 422)
        if part.get("type") == "text" and set(part) == {"type", "text"} and isinstance(part["text"], str):
            characters += len(part["text"])
            normalized.append({"type": "text", "text": part["text"]})
        elif (part.get("type") in {"image", "file"} and not set(part) - {"type", "attachment_id", "label"}
              and isinstance(part.get("attachment_id"), str)
              and re.fullmatch(r"[a-f0-9]{32}", part["attachment_id"])):
            images += 1
            label = part.get("label", "")
            if not isinstance(label, str) or len(label) > 200:
                raise ReceptionStoreError("invalid_reception_input", "图片标签无效。", 422)
            item = {"type": part["type"], "attachment_id": part["attachment_id"]}
            if label:
                item["label"] = label
            normalized.append(item)
        else:
            raise ReceptionStoreError("invalid_reception_input", "只接受文字和已上传附件引用。", 422)
    if characters > 50000 or images > 4:
        raise ReceptionStoreError("invalid_reception_input", "消息内容超出输入限制。", 413)
    return normalized


class ReceptionStore:
    def __init__(self, config, attachments=None):
        self.config = config
        self.desktop = DesktopStore(config)
        self.path = self.desktop.path
        self.attachments = attachments if attachments is not None else AttachmentStore(config)
        if self.attachments.path != self.path:
            raise ReceptionStoreError("attachment_store_mismatch", "接待与附件数据库必须一致。")
        with self.connect() as db:
            # SQLite cannot extend a CHECK constraint in place. The v2 migration
            # rebuilds only this table, copying every column verbatim in one
            # transaction; original messages and checkpoint history are untouched.
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
                component TEXT NOT NULL, version INTEGER NOT NULL, applied_at REAL NOT NULL,
                PRIMARY KEY(component,version))""")
            version = db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='reception'").fetchone()[0]
            if version is not None and (type(version) is not int or version not in {1, 2, 3}):
                raise ReceptionStoreError("unsupported_reception_schema", "当前程序不支持此接待数据库版本。")
            deferred = config.agent.deepagents.memory_commit_mode == "deferred"
            if version == 3 and not deferred:
                raise ReceptionStoreError("memory_mode_conflict", "此库已启用分开提交；不能用原子模式覆盖记忆队列。")
            if version == 1:
                old_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='agent_turns'").fetchone()[0]
                if old_sql.count("'engineering_simulated'") != 1 or "'engineering_queued'" in old_sql:
                    raise ReceptionStoreError("unsupported_reception_schema", "接待表结构需要人工核对。")
                new_sql = re.sub(r'\ACREATE TABLE\s+"?agent_turns"?(?=\s*\()',
                                 "CREATE TABLE agent_turns_v2", old_sql, count=1)
                new_sql = new_sql.replace("'engineering_simulated'", "'engineering_simulated','engineering_queued'", 1)
                if new_sql == old_sql or "agent_turns_v2" not in new_sql:
                    raise ReceptionStoreError("unsupported_reception_schema", "接待表结构需要人工核对。")
                db.execute(new_sql)
                db.execute("INSERT INTO agent_turns_v2 SELECT * FROM agent_turns")
                db.execute("DROP TABLE agent_turns")
                db.execute("ALTER TABLE agent_turns_v2 RENAME TO agent_turns")
            schema = """
                CREATE TABLE IF NOT EXISTS agent_turns (
                    turn_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    source_message_key TEXT NOT NULL UNIQUE, client_message_id TEXT NOT NULL,
                    input_hash TEXT NOT NULL, input_parts_json TEXT NOT NULL,
                    source_metadata_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL CHECK(status IN ('accepted','interpreting','answered','awaiting_user',
                        'engineering_simulated','engineering_queued','failed','needs_reconciliation')),
                    owner_id TEXT NOT NULL DEFAULT '', owner_pid INTEGER NOT NULL DEFAULT 0,
                    owner_started TEXT NOT NULL DEFAULT '', owner_epoch INTEGER NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0, agent_thread_id TEXT NOT NULL DEFAULT '',
                    base_checkpoint_id TEXT NOT NULL DEFAULT '', applied_checkpoint_id TEXT NOT NULL DEFAULT '',
                    state_schema_version INTEGER NOT NULL DEFAULT 1,
                    result_json TEXT NOT NULL DEFAULT '{}', error_code TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, ended_at REAL,
                    UNIQUE(conversation_id,client_message_id),
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id),
                    FOREIGN KEY(source_message_key) REFERENCES chat_messages(message_key));
                CREATE TABLE IF NOT EXISTS agent_conversation_state (
                    conversation_id TEXT PRIMARY KEY, agent_thread_id TEXT NOT NULL UNIQUE,
                    state_schema_version INTEGER NOT NULL DEFAULT 1,
                    last_applied_event_seq INTEGER NOT NULL DEFAULT 0,
                    last_committed_checkpoint_id TEXT NOT NULL DEFAULT '',
                    facts_json TEXT NOT NULL DEFAULT '[]', pending_questions_json TEXT NOT NULL DEFAULT '[]',
                    active_job_id TEXT NOT NULL DEFAULT '', summary_version INTEGER NOT NULL DEFAULT 0,
                    memory_state_json TEXT NOT NULL DEFAULT '{}', thread_started INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id));
                CREATE TABLE IF NOT EXISTS agent_events (
                    event_seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
                    conversation_id TEXT NOT NULL, turn_id TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL, payload_json TEXT NOT NULL, created_at REAL NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id),
                    FOREIGN KEY(turn_id) REFERENCES agent_turns(turn_id));
                CREATE INDEX IF NOT EXISTS reception_turn_queue ON agent_turns(conversation_id,status,created_at);
                CREATE INDEX IF NOT EXISTS reception_events ON agent_events(conversation_id,event_seq);
            """
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('reception',1,?)", (time.time(),))
            db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('reception',2,?)", (time.time(),))
            if deferred:
                if version in {1, 2} and db.execute("SELECT 1 FROM agent_turns WHERE status IN ('accepted','interpreting','needs_reconciliation') LIMIT 1").fetchone():
                    raise ReceptionStoreError("memory_migration_busy", "先核对未完成的接待回合，再升级记忆提交模式。")
                from .memory_queue import initialize
                initialize(db)
                db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('reception',3,?)", (time.time(),))
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ReceptionStoreError("invalid_reception_schema", "接待迁移引用完整性检查失败。")

    @contextmanager
    def connect(self):
        if self.path.is_symlink():
            raise ReceptionStoreError("unsafe_reception_storage", "接待数据库路径不安全。", 507)
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _turn(row, fresh=False):
        if row is None:
            return None
        result = dict(row)
        result["input_parts"] = json.loads(result.pop("input_parts_json"))
        result["source_metadata"] = json.loads(result.pop("source_metadata_json"))
        result["result"] = json.loads(result.pop("result_json"))
        result["fresh"] = fresh
        return result

    @staticmethod
    def _state(row):
        if row is None:
            return None
        result = dict(row)
        result["facts"] = json.loads(result.pop("facts_json"))
        result["pending_questions"] = json.loads(result.pop("pending_questions_json"))
        result["memory_state"] = json.loads(result.pop("memory_state_json"))
        return result

    def prepare(self, msg):
        """Create only a conversation shell; attachment download can happen afterwards."""
        cid = _identity(DesktopStore.conversation_id(msg))
        client_id = _identity(msg.platform_msg_id or uuid.uuid4().hex)
        key = _identity(cid + ":" + client_id, 1024)
        with self.connect() as db:
            DesktopStore.upsert_conversation(db, cid, msg)
        return {"conversation_id": cid, "source_message_key": key, "client_message_id": client_id}

    def accept(self, msg, parts=None, prepared=None):
        prepared = prepared if prepared is not None else self.prepare(msg)
        cid, key, client_id = (prepared[name] for name in ("conversation_id", "source_message_key", "client_message_id"))
        if cid != DesktopStore.conversation_id(msg) or key != cid + ":" + client_id:
            raise ReceptionStoreError("invalid_reception_identity", "接待消息归属不一致。", 422)
        if msg.platform_msg_id and client_id != msg.platform_msg_id:
            raise ReceptionStoreError("invalid_reception_identity", "接待消息标识不一致。", 422)
        if not isinstance(msg.text, str) or len(msg.text) > 50000:
            raise ReceptionStoreError("invalid_reception_input", "接待文字超过输入限制。", 413)
        parts = parts if parts is not None else (msg.parts or [{"type": "text", "text": msg.text}])
        normalized = _canonical_parts(parts)
        payload = {"text": msg.text, "parts": normalized, "sender_id": msg.sender_id}
        digest = hashlib.sha256(_json(payload).encode()).hexdigest()
        body = _json(normalized)
        # Hold the same file lock as cleanup, validate before beginning the write
        # transaction, and then bind immutable IDs in the user/turn transaction.
        with self.attachments._locked() as directory, self.connect() as db:
            prior = db.execute("SELECT * FROM agent_turns WHERE conversation_id=? AND client_message_id=?", (cid, client_id)).fetchone()
            if prior:
                if prior["input_hash"] != digest or prior["source_message_key"] != key:
                    raise ReceptionStoreError("message_conflict", "同一消息标识不能用于不同内容。")
                return self._turn(prior)
            self.attachments._validate_parts(db, directory, cid, normalized)
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM chat_messages WHERE message_key=?", (key,)).fetchone():
                raise ReceptionStoreError("legacy_message_conflict", "该消息已由旧接待路径记录，不能重复执行。")
            now, turn_id = time.time(), uuid.uuid4().hex
            metadata = {name: getattr(msg, name) for name in (
                "platform", "bot_instance", "chat_id", "msg_type", "sender_id", "sender_name", "sender_corp_id",
                "is_direct", "platform_msg_id", "reply_to_msg_id", "history_conversation_id")}
            # Personal reply admission needs only the verified event kind, never
            # the original raw event with download links, tokens, or private data.
            metadata["raw"] = ({"type": msg.raw["type"]} if isinstance(msg.raw, dict)
                               and isinstance(msg.raw.get("type"), str) else None)
            from .delivery_sender import identity_ref
            metadata["delivery_identity_ref"] = identity_ref(self.config, metadata)
            metadata["attachment_error"] = "media_unavailable" if msg.attachment_error else ""
            db.execute("""INSERT INTO chat_messages
                (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES (?,?,'user',?,?,?,?, '[]','received',?)""",
                (cid, key, msg.sender_id, msg.sender_name, msg.sender_corp_id, msg.text, now))
            db.execute("""INSERT INTO agent_turns
                (turn_id,conversation_id,source_message_key,client_message_id,input_hash,input_parts_json,source_metadata_json,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,'accepted',?,?)""", (turn_id, cid, key, client_id, digest, body, _json(metadata), now, now))
            if msg.durable_reply and msg.platform in {"dingtalk", "feishu"}:
                from .reply_outbox import ReplyOutbox
                ReplyOutbox.admit_tx(db, self.config, turn_id, metadata)
            db.execute("INSERT INTO message_attachment_sets VALUES (?,?,?,?,?)",
                       (key, cid, body, hashlib.sha256(body.encode()).hexdigest(), now))
            for index, part in enumerate(normalized):
                if part["type"] in {"image", "file"}:
                    db.execute("INSERT INTO message_attachments VALUES (?,?,?,?)", (key, part["attachment_id"], index, part.get("label", "")))
                    db.execute("UPDATE attachments SET last_referenced_at=? WHERE attachment_id=?", (now, part["attachment_id"]))
            db.execute("""INSERT OR IGNORE INTO agent_conversation_state
                (conversation_id,agent_thread_id,updated_at) VALUES (?,?,?)""", (cid, uuid.uuid4().hex, now))
            self._event(db, turn_id, cid, "accepted", "message.accepted", {"source_message_key": key})
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (turn_id,)).fetchone(), True)

    @staticmethod
    def _event(db, turn_id, cid, suffix, kind, payload):
        event_id = "turn:" + turn_id + ":" + suffix
        db.execute("""INSERT OR IGNORE INTO agent_events
            (event_id,conversation_id,turn_id,kind,payload_json,created_at) VALUES (?,?,?,?,?,?)""",
            (event_id, cid, turn_id, kind, _json(payload), time.time()))
        return db.execute("SELECT event_seq FROM agent_events WHERE event_id=?", (event_id,)).fetchone()[0]

    def get(self, turn_id, cid=None):
        with self.connect() as db:
            row = db.execute("SELECT * FROM agent_turns WHERE turn_id=? AND (? IS NULL OR conversation_id=?)", (turn_id, cid, cid)).fetchone()
        return self._turn(row)

    def for_message(self, cid, key):
        with self.connect() as db:
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE conversation_id=? AND source_message_key=?", (cid, key)).fetchone())

    def state(self, cid):
        with self.connect() as db:
            return self._state(db.execute("SELECT * FROM agent_conversation_state WHERE conversation_id=?", (cid,)).fetchone())

    def pending(self, cid):
        with self.connect() as db:
            return [self._turn(row) for row in db.execute("""SELECT * FROM agent_turns WHERE conversation_id=?
                AND status IN ('accepted','interpreting','needs_reconciliation') ORDER BY created_at,rowid""", (cid,))]

    def message(self, turn_id, cid=None):
        """Reconstruct only persisted transport data; never rehydrate raw events or paths."""
        with self.connect() as db:
            row = db.execute("""SELECT t.source_metadata_json,t.input_parts_json,t.client_message_id,u.text
                FROM agent_turns t JOIN chat_messages u ON u.message_key=t.source_message_key
                    AND u.conversation_id=t.conversation_id
                WHERE t.turn_id=? AND (? IS NULL OR t.conversation_id=?)""", (turn_id, cid, cid)).fetchone()
        if row is None:
            return None
        result = json.loads(row["source_metadata_json"])
        result.pop("delivery_identity_ref", None)
        result.update(text=row["text"], parts=json.loads(row["input_parts_json"]), local_files=[])
        result["platform_msg_id"] = result.get("platform_msg_id") or row["client_message_id"]
        return result

    @staticmethod
    def _owner(owner):
        if (not isinstance(owner, TurnOwner) or type(owner.pid) is not int or owner.pid < 2
                or not isinstance(owner.started, str) or not owner.started.strip()):
            raise ReceptionStoreError("owner_unknown", "接待进程身份无效。")
        _identity(owner.owner_id, 200)
        _identity(owner.started, 200)

    @staticmethod
    def _matching(row, claim):
        if row is None:
            raise ReceptionStoreError("turn_not_found", "找不到接待回合。", 404)
        for name in ("turn_id", "conversation_id", "input_hash", "owner_id", "owner_pid", "owner_started",
                     "owner_epoch", "agent_thread_id", "base_checkpoint_id", "state_schema_version"):
            if row[name] != claim.get(name):
                raise ReceptionStoreError("stale_turn_owner", "接待回合已由其他进程处理，不能覆盖状态。")

    def claim(self, turn_id, owner, *, lease_seconds=30, recover=False,
              owner_dead_confirmed=False, conversation_lock_held=False):
        self._owner(owner)
        if type(lease_seconds) not in (int, float) or not 0 < lease_seconds <= 300:
            raise ReceptionStoreError("invalid_lease", "接待租约参数无效。", 422)
        observed = self.get(turn_id)
        if observed is None:
            raise ReceptionStoreError("turn_not_found", "找不到接待回合。", 404)
        if recover:
            if (not owner_dead_confirmed or not conversation_lock_held or not observed["owner_pid"]
                    or not _owner_dead(TurnOwner(observed["owner_id"], observed["owner_pid"], observed["owner_started"]))):
                raise ReceptionStoreError("turn_owner_unconfirmed", "旧接待进程尚未确认结束，不能接管。")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (turn_id,)).fetchone()
            if recover:
                self._matching(row, observed)
            if (row["status"] == "interpreting" and not recover
                    and (row["owner_id"], row["owner_pid"], row["owner_started"]) == (owner.owner_id, owner.pid, owner.started)):
                return self._turn(row)
            allowed = {"interpreting", "needs_reconciliation"} if recover else {"accepted"}
            if row["status"] not in allowed:
                raise ReceptionStoreError("turn_not_claimable", "该回合当前不可领取。")
            first = db.execute("""SELECT turn_id FROM agent_turns WHERE conversation_id=?
                AND status IN ('accepted','interpreting','needs_reconciliation') ORDER BY created_at,rowid LIMIT 1""", (row["conversation_id"],)).fetchone()
            if first["turn_id"] != turn_id:
                raise ReceptionStoreError("conversation_busy", "该会话有尚未完成的接待回合。")
            state = db.execute("SELECT * FROM agent_conversation_state WHERE conversation_id=?", (row["conversation_id"],)).fetchone()
            if state["state_schema_version"] != 1 or row["state_schema_version"] != 1:
                raise ReceptionStoreError("unsupported_reception_state", "接待工作状态版本不受支持。")
            thread_id = state["agent_thread_id"]
            if not state["last_committed_checkpoint_id"] and state["thread_started"]:
                thread_id = uuid.uuid4().hex
            now = time.time()
            db.execute("""UPDATE agent_conversation_state SET agent_thread_id=?,thread_started=1,updated_at=?
                WHERE conversation_id=?""", (thread_id, now, row["conversation_id"]))
            changed = db.execute("""UPDATE agent_turns SET status='interpreting',owner_id=?,owner_pid=?,owner_started=?,
                owner_epoch=owner_epoch+1,lease_until=?,agent_thread_id=?,base_checkpoint_id=?,updated_at=?,error_code=''
                WHERE turn_id=? AND owner_id=? AND owner_epoch=? AND status=?""",
                (owner.owner_id, owner.pid, owner.started, now + lease_seconds, thread_id,
                 state["last_committed_checkpoint_id"], now, turn_id, row["owner_id"], row["owner_epoch"], row["status"]))
            if changed.rowcount != 1:
                raise ReceptionStoreError("stale_turn_owner", "接待回合领取发生冲突。")
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (turn_id,)).fetchone())

    def renew(self, claim, lease_seconds=30):
        if type(lease_seconds) not in (int, float) or not 0 < lease_seconds <= 300:
            raise ReceptionStoreError("invalid_lease", "接待租约参数无效。", 422)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] != "interpreting":
                raise ReceptionStoreError("turn_not_running", "该回合未在处理。")
            changed = db.execute("""UPDATE agent_turns SET lease_until=?,updated_at=?
                WHERE turn_id=? AND owner_id=? AND owner_epoch=? AND status='interpreting'""",
                (time.time() + lease_seconds, time.time(), claim["turn_id"], claim["owner_id"], claim["owner_epoch"]))
            if changed.rowcount != 1:
                raise ReceptionStoreError("stale_turn_owner", "接待回合续约发生冲突。")
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone())

    @staticmethod
    def _result(public_result):
        def field(name, default=None):
            return public_result.get(name, default) if isinstance(public_result, dict) else getattr(public_result, name, default)
        text, status = field("text", ""), field("reception_status", field("status", ""))
        if (field("success", True) is not True or status not in FINAL_STATUSES - {"failed"}
                or not isinstance(text, str) or not text.strip() or len(text) > 12000
                or field("files", []) or field("task_id", "") or field("native_session_id", "")
                or safe_text(text, 12000) != text):
            raise ReceptionStoreError("invalid_reception_result", "接待结果未通过公开输出校验。", 422)
        job_id = field("job_id", "")
        if bool(job_id) != (status == "engineering_queued") or (job_id and
                (not isinstance(job_id, str) or not _IDENTIFIER.fullmatch(job_id))):
            raise ReceptionStoreError("invalid_reception_result", "接待工程回执无效。", 422)
        result = {"success": True, "text": text, "reception_status": status}
        update_id = field("context_update_id", "")
        if update_id:
            if status != "answered" or not isinstance(update_id, str) or not _IDENTIFIER.fullmatch(update_id):
                raise ReceptionStoreError("invalid_reception_result", "工程补充回执无效。", 422)
            result["context_update_id"] = update_id
        if job_id:
            result["job_id"] = job_id
        return result

    @staticmethod
    def _memory(db, cid, memory):
        if memory is None:
            return None
        if not isinstance(memory, dict):
            raise ReceptionStoreError("invalid_reception_memory", "接待记忆格式无效。", 422)

        def reference(table, column, value):
            if not isinstance(value, str) or not db.execute(
                    f"SELECT 1 FROM {table} WHERE conversation_id=? AND {column}=?", (cid, value)).fetchone():
                raise ReceptionStoreError("memory_source_mismatch", "接待记忆引用不属于本会话。", 422)

        def walk(value, depth=0):
            if depth > 16:
                raise ReceptionStoreError("invalid_reception_memory", "接待记忆结构过深。", 422)
            if isinstance(value, dict):
                if len(value) > 200 or any(not isinstance(key, str) for key in value):
                    raise ReceptionStoreError("invalid_reception_memory", "接待记忆格式无效。", 422)
                for key, item in value.items():
                    if key == "conversation_id" and item != cid:
                        raise ReceptionStoreError("memory_source_mismatch", "接待记忆引用不属于本会话。", 422)
                    refs = {"message_key": ("chat_messages", "message_key"), "source_message_key": ("chat_messages", "message_key"),
                            "correction_message_key": ("chat_messages", "message_key"), "last_message_key": ("chat_messages", "message_key"),
                            "attachment_id": ("attachments", "attachment_id"), "turn_id": ("agent_turns", "turn_id"),
                            "source_attachment_id": ("attachments", "attachment_id"), "source_turn_id": ("agent_turns", "turn_id")}
                    if key == "attachment_sources":
                        if not isinstance(item, dict):
                            raise ReceptionStoreError("invalid_reception_memory", "图片来源映射格式无效。", 422)
                        for aid, source_key in item.items():
                            reference("attachments", "attachment_id", aid)
                            reference("chat_messages", "message_key", source_key)
                            if not db.execute("""SELECT 1 FROM message_attachments a
                                JOIN message_attachment_sets s ON s.message_key=a.message_key
                                WHERE s.conversation_id=? AND a.message_key=? AND a.attachment_id=?""",
                                (cid, source_key, aid)).fetchone():
                                raise ReceptionStoreError("memory_source_mismatch", "图片记忆来源与原消息绑定不一致。", 422)
                    singular = key[:-1] if key.endswith("s") else key
                    if singular in refs:
                        items = item if key.endswith("s") else [item]
                        if not isinstance(items, list):
                            raise ReceptionStoreError("invalid_reception_memory", "接待记忆引用格式无效。", 422)
                        for identity in items:
                            # The memory schema uses empty singular fields for
                            # an unset topic/correction and text-only facts.
                            # Empty list entries still purport to be references.
                            optional_empty = key in {"source_message_key", "correction_message_key", "last_message_key"}
                            optional_empty |= key == "attachment_id" and value.get("kind") == "user_stated"
                            if identity == "" and optional_empty:
                                continue
                            reference(*refs[singular], identity)
                    walk(item, depth + 1)
            elif isinstance(value, list):
                if len(value) > 200:
                    raise ReceptionStoreError("invalid_reception_memory", "接待记忆条目过多。", 422)
                for item in value:
                    walk(item, depth + 1)
            elif value is not None and not isinstance(value, (str, int, float, bool)):
                raise ReceptionStoreError("invalid_reception_memory", "接待记忆不能包含二进制内容。", 422)
            elif isinstance(value, float) and not math.isfinite(value):
                raise ReceptionStoreError("invalid_reception_memory", "接待记忆数值无效。", 422)

        walk(memory)
        body = _json(memory)
        if (len(body.encode()) > MAX_MEMORY_BYTES or re.search(r"data:[^,]*;base64,", body, re.I)
                or safe_text(body, len(body)) != body):
            raise ReceptionStoreError("invalid_reception_memory", "接待记忆超出预算或包含不可持久化内容。", 422)
        version = memory.get("summary_version", 0)
        if type(version) is not int or version < 0:
            raise ReceptionStoreError("invalid_reception_memory", "摘要版本无效。", 422)
        return body

    def complete(self, claim, verified_checkpoint_id, public_result, memory_state=None):
        if not isinstance(verified_checkpoint_id, str) or not _IDENTIFIER.fullmatch(verified_checkpoint_id):
            raise ReceptionStoreError("invalid_checkpoint", "已验证的检查点标识无效。", 422)
        result = self._result(public_result)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] in FINAL_STATUSES:
                return self._turn(row)
            if row["status"] not in {"interpreting", "needs_reconciliation"}:
                raise ReceptionStoreError("turn_not_running", "该回合未在处理。")
            # A checkpoint is evidence of a model response, not evidence that
            # its claimed tool side effects actually exist.
            job_id = row["job_id"] if "job_id" in row.keys() else ""
            if job_id != result.get("job_id", ""):
                raise ReceptionStoreError("engineering_receipt_mismatch", "工程回执与实际任务不一致。")
            if job_id and not db.execute("SELECT 1 FROM engineering_jobs WHERE job_id=? AND source_turn_id=? AND conversation_id=?",
                    (job_id, row["turn_id"], row["conversation_id"])).fetchone():
                raise ReceptionStoreError("engineering_receipt_mismatch", "工程回执没有对应的实际任务。")
            update_id = row["context_update_id"] if "context_update_id" in row.keys() else ""
            if update_id != result.get("context_update_id", "") or (update_id and not db.execute(
                    "SELECT 1 FROM engineering_context_updates WHERE update_id=? AND source_turn_id=? AND conversation_id=?",
                    (update_id, row["turn_id"], row["conversation_id"])).fetchone()):
                raise ReceptionStoreError("context_update_receipt_mismatch", "工程补充回执与实际队列不一致。")
            state = db.execute("SELECT * FROM agent_conversation_state WHERE conversation_id=?", (row["conversation_id"],)).fetchone()
            if (state["agent_thread_id"] != claim["agent_thread_id"]
                    or state["state_schema_version"] != claim["state_schema_version"]
                    or state["last_committed_checkpoint_id"] != claim["base_checkpoint_id"]
                    or verified_checkpoint_id == claim["base_checkpoint_id"]):
                raise ReceptionStoreError("checkpoint_conflict", "会话已提交检查点与本轮基础不一致。")
            deferred = self.config.agent.deepagents.memory_commit_mode == "deferred"
            # Deferred checkpoint memory is an explicitly versioned read snapshot,
            # never a write candidate. A worker may have advanced it meanwhile.
            if deferred and (not isinstance(memory_state, dict) or memory_state.get("commit_mode") != "deferred"
                    or type(memory_state.get("verified_version")) is not int or memory_state["verified_version"] < 0):
                raise ReceptionStoreError("memory_checkpoint_contract", "检查点缺少独立记忆版本。")
            memory_body = None if deferred else self._memory(db, row["conversation_id"], memory_state)
            final_key, now = "turn:" + row["turn_id"] + ":final", time.time()
            if db.execute("SELECT 1 FROM chat_messages WHERE message_key=?", (final_key,)).fetchone():
                raise ReceptionStoreError("final_message_conflict", "该回合已存在最终消息，需核对状态。")
            db.execute("""INSERT INTO chat_messages
                (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                VALUES (?,?,'assistant','assistant','SAM','',?,'[]','generated',?)""",
                (row["conversation_id"], final_key, result["text"], now))
            db.execute("UPDATE chat_messages SET status='generated' WHERE message_key=?", (row["source_message_key"],))
            changed = db.execute("""UPDATE agent_turns SET status=?,applied_checkpoint_id=?,result_json=?,updated_at=?,ended_at=?,lease_until=0
                WHERE turn_id=? AND owner_id=? AND owner_epoch=? AND status IN ('interpreting','needs_reconciliation')""",
                (result["reception_status"], verified_checkpoint_id, _json(result), now, now, row["turn_id"], row["owner_id"], row["owner_epoch"]))
            if changed.rowcount != 1:
                raise ReceptionStoreError("stale_turn_owner", "接待回合完成状态发生冲突。")
            event_seq = self._event(db, row["turn_id"], row["conversation_id"], "completed", "turn.completed",
                                    {"status": result["reception_status"], "message_key": final_key})
            from .reply_outbox import ReplyOutbox
            ReplyOutbox.enqueue_tx(db, row, result["text"])
            if memory_body is None:
                memory_body = state["memory_state_json"]
            memory = json.loads(memory_body)
            changed = db.execute("""UPDATE agent_conversation_state SET last_committed_checkpoint_id=?,last_applied_event_seq=?,
                memory_state_json=?,facts_json=?,pending_questions_json=?,summary_version=?,updated_at=?
                WHERE conversation_id=? AND agent_thread_id=? AND last_committed_checkpoint_id=?""",
                (verified_checkpoint_id, event_seq, memory_body, _json(memory.get("facts", [])),
                 _json(memory.get("pending_questions", [])), memory.get("summary_version", 0), now,
                 row["conversation_id"], claim["agent_thread_id"], claim["base_checkpoint_id"]))
            if changed.rowcount != 1:
                raise ReceptionStoreError("checkpoint_conflict", "会话检查点提交发生冲突。")
            if deferred:
                from .memory_queue import enqueue
                enqueue(db, row, verified_checkpoint_id, now)
            db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, row["conversation_id"]))
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (row["turn_id"],)).fetchone(), True)

    def validate_memory(self, cid, memory):
        """Read-only preflight before checkpoint write; complete validates again."""
        with self.connect() as db:
            if db.execute("SELECT 1 FROM conversations WHERE id=?", (cid,)).fetchone() is None:
                raise ReceptionStoreError("conversation_not_found", "找不到接待会话。", 404)
            body = self._memory(db, cid, memory)
        return json.loads(body) if body is not None else None

    def fail(self, claim, error_code, public_text="本轮接待失败，请稍后重试。", *, status="failed"):
        if status not in {"failed", "needs_reconciliation"} or not isinstance(error_code, str) or not _ERROR_CODE.fullmatch(error_code):
            raise ReceptionStoreError("invalid_failure", "接待失败状态无效。", 422)
        if not isinstance(public_text, str) or not public_text.strip() or safe_text(public_text, 12000) != public_text:
            raise ReceptionStoreError("invalid_reception_result", "失败提示未通过公开输出校验。", 422)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] in FINAL_STATUSES:
                return self._turn(row)
            now = time.time()
            result = {"success": False, "text": "", "error": public_text, "reception_status": status}
            if status == "failed":
                db.execute("""INSERT INTO chat_messages
                    (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
                    VALUES (?,?,'assistant','assistant','SAM','',?,'[]','failed',?)""",
                    (row["conversation_id"], "turn:" + row["turn_id"] + ":final", public_text, now))
                db.execute("UPDATE chat_messages SET status='failed' WHERE message_key=?", (row["source_message_key"],))
                from .reply_outbox import ReplyOutbox
                ReplyOutbox.enqueue_tx(db, row, public_text, failed=True)
            changed = db.execute("""UPDATE agent_turns SET status=?,result_json=?,error_code=?,updated_at=?,ended_at=?,lease_until=0
                WHERE turn_id=? AND owner_id=? AND owner_epoch=? AND status=?""", (status, _json(result), error_code, now,
                now if status == "failed" else None, row["turn_id"], row["owner_id"], row["owner_epoch"], row["status"]))
            if changed.rowcount != 1:
                raise ReceptionStoreError("stale_turn_owner", "接待回合失败状态发生冲突。")
            self._event(db, row["turn_id"], row["conversation_id"], status, "turn." + status, {"error_code": error_code})
            return self._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (row["turn_id"],)).fetchone(), True)

    def history(self, cid, before_message_key=None, max_turns=30):
        if type(max_turns) is not int or not 1 <= max_turns <= 100:
            raise ReceptionStoreError("invalid_history_limit", "接待历史范围无效。", 422)
        with self.connect() as db:
            cutoff = None
            if before_message_key is not None:
                source = db.execute("SELECT id FROM chat_messages WHERE conversation_id=? AND message_key=? AND role='user'",
                                    (cid, before_message_key)).fetchone()
                if source is None:
                    raise ReceptionStoreError("message_not_found", "找不到本会话的历史边界。", 404)
                cutoff = source["id"]
            rows = db.execute("""SELECT u.message_key,u.text,u.created_at,t.turn_id,t.status,
                    a.text AS assistant,a.message_key AS assistant_message_key,s.parts_json
                FROM chat_messages u
                LEFT JOIN agent_turns t ON t.source_message_key=u.message_key AND t.conversation_id=u.conversation_id
                JOIN chat_messages a ON a.conversation_id=u.conversation_id AND a.role='assistant'
                    AND a.message_key=CASE WHEN t.turn_id IS NULL THEN u.message_key||':reply' ELSE 'turn:'||t.turn_id||':final' END
                LEFT JOIN message_attachment_sets s ON s.message_key=u.message_key AND s.conversation_id=u.conversation_id
                WHERE u.conversation_id=? AND u.role='user' AND (? IS NULL OR u.id<?)
                ORDER BY u.id DESC LIMIT ?""", (cid, cutoff, cutoff, max_turns)).fetchall()
            return [{"message_key": row["message_key"], "text": row["text"], "assistant": row["assistant"],
                     "assistant_message_key": row["assistant_message_key"], "turn_id": row["turn_id"],
                     "status": row["status"], "created_at": row["created_at"],
                     "parts": json.loads(row["parts_json"]) if row["parts_json"] else [{"type": "text", "text": row["text"]}]}
                    for row in reversed(rows)]
