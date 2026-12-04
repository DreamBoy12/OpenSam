"""Authoritative engineering jobs; registry tasks are replayable projections only.

Worker leases never authorize takeover by time alone. Once launch intent exists,
uncertainty retains the global and session slots until explicitly reconciled.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import time
import uuid

from .agent_base import AgentResult
from .output_guard import contains_private_output
from .progress import safe_text
from .reception_store import ReceptionStore, TurnOwner, _owner_dead
from .engineering_queue import EngineeringQueueMixin, ensure_queue_schema_tx


TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
ACTIVE_STATUSES = frozenset({"dispatching", "running", "needs_reconciliation"})


class EngineeringStoreError(ValueError):
    def __init__(self, code, message, http_status=409):
        super().__init__(message)
        self.code, self.http_status = code, http_status


@dataclass(frozen=True)
class ExecutionBinding:
    session_id: str
    project_id: str
    device_id: str
    working_dir: str
    native_session_id: str = ""
    actor_id: str = ""
    target_session_id: str = ""
    continue_from_job_id: str = ""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _identifier(value, *, empty=False, limit=512):
    if (not isinstance(value, str) or len(value) > limit or (not empty and not value.strip())
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise EngineeringStoreError("invalid_engineering_identity", "工程任务标识无效。", 422)
    return value


class EngineeringStore(EngineeringQueueMixin):
    def __init__(self, config, reception=None):
        self.reception = reception or ReceptionStore(config)
        self.path = self.reception.path
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='engineering'").fetchone()[0]
            if version is not None and (type(version) is not int or version not in {1, 2}):
                raise EngineeringStoreError("unsupported_engineering_schema", "工程数据库版本不受支持。")
            if "job_id" not in {r[1] for r in db.execute("PRAGMA table_info(agent_turns)")}:
                db.execute("ALTER TABLE agent_turns ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
            schema = """
                CREATE TABLE IF NOT EXISTS engineering_jobs (
                    job_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                    source_turn_id TEXT NOT NULL UNIQUE, submit_key TEXT NOT NULL, tool_call_id TEXT NOT NULL,
                    session_id TEXT NOT NULL, target_session_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    device_id TEXT NOT NULL, working_dir TEXT NOT NULL, native_session_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL, continue_from_job_id TEXT NOT NULL,
                    request_json TEXT NOT NULL, request_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('queued','dispatching','running','succeeded','failed','cancelled','needs_reconciliation')),
                    owner_id TEXT NOT NULL DEFAULT '',owner_pid INTEGER NOT NULL DEFAULT 0,
                    owner_started TEXT NOT NULL DEFAULT '',owner_epoch INTEGER NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0,attempt INTEGER NOT NULL DEFAULT 0,
                    launch_intent_at REAL,process_pid INTEGER,process_started TEXT NOT NULL DEFAULT '',
                    native_session_id_observed TEXT NOT NULL DEFAULT '',
                    slot_key TEXT NOT NULL DEFAULT 'engineering:global',result_message_key TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',revision INTEGER NOT NULL DEFAULT 1,
                    projection_revision INTEGER NOT NULL DEFAULT 0,projection_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,started_at REAL,updated_at REAL NOT NULL,ended_at REAL,
                    UNIQUE(source_turn_id,submit_key),
                    FOREIGN KEY(source_turn_id) REFERENCES agent_turns(turn_id),
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id));
                CREATE UNIQUE INDEX IF NOT EXISTS engineering_global_slot ON engineering_jobs(slot_key)
                    WHERE status IN ('dispatching','running','needs_reconciliation');
                CREATE TABLE IF NOT EXISTS engineering_results (
                    job_id TEXT PRIMARY KEY,result_json TEXT NOT NULL,result_hash TEXT NOT NULL,
                    public_result_json TEXT NOT NULL,created_at REAL NOT NULL,
                    FOREIGN KEY(job_id) REFERENCES engineering_jobs(job_id));
            """
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('engineering',1,?)", (time.time(),))
            ensure_queue_schema_tx(db, migrate=version != 2)
            from .delivery_outbox import OutboxStore
            OutboxStore.ensure_schema_tx(db)
            db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('engineering',2,?)", (time.time(),))

    @staticmethod
    def _job(row, *, fresh=False):
        if row is None:
            return None
        value = dict(row)
        value["request"] = json.loads(value.pop("request_json"))
        value["fresh"] = fresh
        return value

    def get(self, job_id, cid=None):
        with self.reception.connect() as db:
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=? AND (? IS NULL OR conversation_id=?)",
                                        (job_id, cid, cid)).fetchone())

    def job_for_turn(self, turn_id, cid=None):
        with self.reception.connect() as db:
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE source_turn_id=? AND (? IS NULL OR conversation_id=?)",
                                        (turn_id, cid, cid)).fetchone())

    @staticmethod
    def _event(db, job, suffix, kind, payload):
        db.execute("""INSERT OR IGNORE INTO agent_events
            (event_id,conversation_id,turn_id,job_id,kind,payload_json,created_at) VALUES (?,?,?,?,?,?,?)""",
            (f"job:{job['job_id']}:{suffix}", job["conversation_id"], job["source_turn_id"], job["job_id"], kind, _json(payload), time.time()))

    @staticmethod
    def _request(db, claim, request, binding):
        if not isinstance(request, dict):
            raise EngineeringStoreError("invalid_engineering_request", "工程交接格式无效。", 422)
        cid, key = claim["conversation_id"], claim["source_message_key"]
        forbidden = {"session_id", "target_session_id", "working_dir", "cwd", "path", "native_session_id", "device_id",
                     "project_id", "actor_id", "owner_id", "sender_id", "approval", "approver", "approved_by", "permissions"}
        def source(source_key):
            _identifier(source_key, limit=1024)
            row = db.execute("SELECT 1 FROM chat_messages WHERE conversation_id=? AND message_key=? AND role='user'", (cid, source_key)).fetchone()
            if not row:
                raise EngineeringStoreError("engineering_source_mismatch", "工程资料来源不属于本会话。", 422)
        def walk(value, depth=0):
            if depth > 16:
                raise EngineeringStoreError("invalid_engineering_request", "工程交接结构过深。", 422)
            if isinstance(value, dict):
                if len(value) > 200 or any(not isinstance(k, str) or k in forbidden for k in value):
                    raise EngineeringStoreError("untrusted_execution_binding", "工程资料不能指定执行身份或路径。", 422)
                for k, v in value.items():
                    if k == "conversation_id" and v != cid:
                        raise EngineeringStoreError("engineering_source_mismatch", "工程资料归属不一致。", 422)
                    if k in {"source_message_key", "message_key"}:
                        source(v)
                    if k == "source_message_keys":
                        if not isinstance(v, list):
                            raise EngineeringStoreError("invalid_engineering_request", "工程来源列表无效。", 422)
                        for item in v:
                            source(item)
                    if k == "attachment_id":
                        if v == "" and value.get("kind") == "user_stated":
                            continue
                        _identifier(v)
                        source_key = value.get("source_message_key")
                        if source_key is not None:
                            _identifier(source_key, limit=1024)
                        if not db.execute("""SELECT 1 FROM message_attachments a JOIN message_attachment_sets s ON s.message_key=a.message_key
                            WHERE s.conversation_id=? AND a.attachment_id=? AND (? IS NULL OR a.message_key=?)""", (cid, v, source_key, source_key)).fetchone():
                            raise EngineeringStoreError("engineering_source_mismatch", "工程图片来源无法确认。", 422)
                    walk(v, depth + 1)
            elif isinstance(value, list):
                if len(value) > 200:
                    raise EngineeringStoreError("invalid_engineering_request", "工程资料条目过多。", 422)
                for item in value:
                    walk(item, depth + 1)
            elif value is not None and not isinstance(value, (str, bool, int, float)):
                raise EngineeringStoreError("invalid_engineering_request", "工程资料必须是安全 JSON。", 422)
            elif isinstance(value, float) and not math.isfinite(value):
                raise EngineeringStoreError("invalid_engineering_request", "工程资料数值无效。", 422)
        walk(request)
        if request.get("source_message_key", key) != key or request.get("continue_job_id", "") != binding.continue_from_job_id:
            raise EngineeringStoreError("engineering_source_mismatch", "工程提交来源不一致。", 422)
        original = db.execute("SELECT text FROM chat_messages WHERE conversation_id=? AND message_key=?", (cid, key)).fetchone()
        if "original_text" in request and request["original_text"] != original["text"]:
            raise EngineeringStoreError("engineering_source_mismatch", "工程原始需求与原消息不一致。", 422)
        aids = request.get("attachment_ids", [])
        if not isinstance(aids, list) or len(aids) > 4:
            raise EngineeringStoreError("invalid_engineering_request", "工程图片超过预算。", 422)
        for aid in aids:
            _identifier(aid)
            if not db.execute("""SELECT 1 FROM message_attachments a JOIN message_attachment_sets s ON s.message_key=a.message_key
                WHERE s.conversation_id=? AND a.attachment_id=?""", (cid, aid)).fetchone():
                raise EngineeringStoreError("engineering_source_mismatch", "工程图片不属于本会话。", 422)
        body = _json(request)
        if len(body.encode()) > 65536 or re.search(r"data:[^,]*;base64,", body, re.I) or safe_text(body, len(body)) != body:
            raise EngineeringStoreError("invalid_engineering_request", "工程资料超出预算或包含敏感内容。", 422)
        return body

    def submit(self, claim, request, *, binding, tool_call_id=""):
        return self._submit(claim, request, binding=binding, tool_call_id=tool_call_id)

    def _submit(self, claim, request, *, binding, tool_call_id="", context_update_id=""):
        if not isinstance(binding, ExecutionBinding):
            raise EngineeringStoreError("untrusted_execution_binding", "工程执行绑定缺失。", 422)
        values = asdict(binding)
        for name, value in values.items():
            _identifier(value, empty=name in {"native_session_id", "continue_from_job_id"}, limit=4096 if name == "working_dir" else 512)
        if not Path(binding.working_dir).is_absolute() or binding.device_id.startswith("personal-"):
            raise EngineeringStoreError("untrusted_execution_binding", "工程执行绑定无效。", 422)
        _identifier(tool_call_id, empty=True)
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            update = None
            if context_update_id:
                update = db.execute("SELECT * FROM engineering_context_updates WHERE update_id=?", (context_update_id,)).fetchone()
                if not update:
                    raise EngineeringStoreError("context_update_not_found", "找不到工程补充记录。", 404)
                if update["state"] == "applied":
                    return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (update["applied_job_id"],)).fetchone())
                ready = next((r for r in self._ready_context_rows(db) if r["update_id"] == context_update_id), None)
                if not ready or binding.continue_from_job_id != ready["effective_parent_job_id"]:
                    raise EngineeringStoreError("context_update_not_ready", "前序工程尚未核对结束，补充继续排队。")
                claim = self.reception._turn(db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (update["source_turn_id"],)).fetchone())
                request = json.loads(update["request_json"])
                request["continue_job_id"] = ready["effective_parent_job_id"]
            turn = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone()
            self.reception._matching(turn, claim)
            prior = db.execute("SELECT * FROM engineering_jobs WHERE source_turn_id=?", (claim["turn_id"],)).fetchone()
            if prior:
                if any(prior[k] != v for k, v in values.items()):
                    raise EngineeringStoreError("engineering_binding_conflict", "工程任务已绑定其他执行上下文。")
                return self._job(prior)
            if ((turn["status"] != ("answered" if update else "interpreting")) or turn["job_id"]
                    or (turn["context_update_id"] and not update)
                    or (update and turn["context_update_id"] != context_update_id)):
                raise EngineeringStoreError("turn_not_running", "本接待回合当前不能提交工程。")
            from .memory_queue import has_pending
            if has_pending(db, turn['conversation_id'], before_turn=turn['turn_id']):
                raise EngineeringStoreError("memory_pending", "前序记忆尚未通过验证，不能创建工程任务。")
            metadata = json.loads(turn["source_metadata_json"])
            if binding.actor_id != metadata["sender_id"]:
                raise EngineeringStoreError("untrusted_execution_binding", "工程执行身份与原消息不一致。", 422)
            if binding.continue_from_job_id:
                previous = db.execute("SELECT * FROM engineering_jobs WHERE job_id=? AND conversation_id=?", (binding.continue_from_job_id, claim["conversation_id"])).fetchone()
                if (not previous or previous["status"] not in TERMINAL_STATUSES
                        or any(previous[k] != values[k] for k in ("session_id", "target_session_id", "project_id", "device_id", "working_dir"))
                        or previous["native_session_id_observed"] != binding.native_session_id):
                    raise EngineeringStoreError("engineering_binding_conflict", "只能明确续接本会话已核对的工程任务。")
            elif binding.native_session_id:
                raise EngineeringStoreError("engineering_binding_conflict", "新工程任务不能继承已有原生线程。")
            body = self._request(db, claim, request, binding)
            job_id, now = "job_" + uuid.uuid4().hex, time.time()
            submit_key = hashlib.sha256((claim["turn_id"] + ":engineering:v1").encode()).hexdigest()
            columns = ["job_id", "conversation_id", "source_turn_id", "submit_key", "tool_call_id", *values,
                       "request_json", "request_hash", "status", "created_at", "updated_at"]
            args = [job_id, claim["conversation_id"], claim["turn_id"], submit_key, tool_call_id, *values.values(),
                    body, hashlib.sha256(body.encode()).hexdigest(), "queued", now, now]
            db.execute(f"INSERT INTO engineering_jobs ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", args)
            db.execute("UPDATE agent_turns SET job_id=? WHERE turn_id=? AND job_id=''", (job_id, claim["turn_id"]))
            if update:
                changed = db.execute("""UPDATE engineering_context_updates SET state='applied',applied_job_id=?,updated_at=?
                    WHERE update_id=? AND state='queued' AND applied_job_id=''""", (job_id, now, context_update_id))
                if changed.rowcount != 1:
                    raise EngineeringStoreError("context_update_conflict", "工程补充已由其他进程处理。")
            job = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (job_id,)).fetchone()
            self._event(db, job, "queued", "job.queued", {"job_id": job_id, "status": "queued"})
            return self._job(job, fresh=True)

    @staticmethod
    def _matching(row, claim):
        if row is None:
            raise EngineeringStoreError("job_not_found", "找不到工程任务。", 404)
        for field in ("job_id", "conversation_id", "source_turn_id", "owner_id", "owner_pid", "owner_started", "owner_epoch"):
            if row[field] != claim.get(field):
                raise EngineeringStoreError("stale_job_owner", "工程执行身份已失效，不能覆盖状态。")

    def claim_for_execution(self, job_id, owner, *, execution_lock_held=False, recover=False, lease_seconds=30):
        self.reception._owner(owner)
        if not execution_lock_held or type(lease_seconds) not in (int, float) or not 0 < lease_seconds <= 300:
            raise EngineeringStoreError("execution_lock_required", "工程执行必须持有可信执行锁。")
        observed = self.get(job_id)
        if not observed:
            raise EngineeringStoreError("job_not_found", "找不到工程任务。", 404)
        dead = bool(observed["owner_pid"] and _owner_dead(TurnOwner(observed["owner_id"], observed["owner_pid"], observed["owner_started"])))
        uncertain = False
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (job_id,)).fetchone()
            self._matching(row, observed)
            if row["status"] in TERMINAL_STATUSES:
                return self._job(row)
            if row["status"] != "queued":
                if not recover or not dead:
                    raise EngineeringStoreError("job_busy", "工程执行状态尚未核对，不能再次启动。")
                if row["launch_intent_at"] is not None or row["status"] == "needs_reconciliation":
                    self._reconcile(db, row, "launch_status_unknown")
                    uncertain = True
                elif row["status"] != "dispatching":
                    raise EngineeringStoreError("job_busy", "工程任务不能重新领取。")
            if not uncertain:
                if db.execute("SELECT 1 FROM engineering_jobs WHERE status IN ('dispatching','running','needs_reconciliation') AND job_id<>?", (job_id,)).fetchone():
                    raise EngineeringStoreError("engineering_busy", "已有工程执行或待核对任务，暂不能启动。")
                now = time.time()
                changed = db.execute("""UPDATE engineering_jobs SET status='dispatching',owner_id=?,owner_pid=?,owner_started=?,
                    owner_epoch=owner_epoch+1,lease_until=?,started_at=COALESCE(started_at,?),updated_at=?,revision=revision+1
                    WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?""",
                    (owner.owner_id, owner.pid, owner.started, now+lease_seconds, now, now, job_id, row["owner_id"], row["owner_epoch"], row["status"]))
                if changed.rowcount != 1:
                    raise EngineeringStoreError("stale_job_owner", "工程执行领取发生冲突。")
                updated = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (job_id,)).fetchone()
                self._occupy_slots(db, row, updated)
                return self._job(updated)
        raise EngineeringStoreError("needs_reconciliation", "工程可能已经启动，必须先核对执行状态。")

    def _update(self, claim, allowed, assignments, values):
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] not in allowed:
                raise EngineeringStoreError("invalid_job_state", "工程任务当前状态不允许此操作。")
            self._require_slots(db, row)
            changed = db.execute(f"UPDATE engineering_jobs SET {assignments},updated_at=?,revision=revision+1 WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?",
                                 (*values, time.time(), row["job_id"], row["owner_id"], row["owner_epoch"], row["status"]))
            if changed.rowcount != 1:
                raise EngineeringStoreError("stale_job_owner", "工程执行身份已失效。")
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def mark_launch_intent(self, claim):
        current = self.get(claim["job_id"])
        self._matching(current, claim)
        if current["launch_intent_at"] is not None or current["attempt"]:
            raise EngineeringStoreError("launch_already_recorded", "工程启动已登记，不能再次启动。")
        return self._update(claim, {"dispatching"}, "launch_intent_at=?,attempt=1,status='running'", (time.time(),))

    def observe_process(self, claim, pid, started):
        if type(pid) is not int or pid < 2:
            raise EngineeringStoreError("process_identity_unknown", "无法确认工程进程身份。")
        _identifier(started, limit=200)
        current = self.get(claim["job_id"])
        self._matching(current, claim)
        if current["process_pid"] is not None and (current["process_pid"], current["process_started"]) != (pid, started):
            self.needs_reconciliation(claim, "process_identity_conflict")
            raise EngineeringStoreError("process_identity_conflict", "工程进程身份发生冲突。")
        return self._update(claim, {"running"}, "process_pid=?,process_started=?", (pid, started))

    def observe_native(self, claim, native_session_id, registry=None):
        _identifier(native_session_id)
        current = self.get(claim["job_id"])
        self._matching(current, claim)
        known = current["native_session_id_observed"] or current["native_session_id"]
        if known and known != native_session_id:
            self.needs_reconciliation(claim, "native_thread_conflict")
            raise EngineeringStoreError("native_thread_conflict", "工程原生线程发生冲突。")
        updated = self._update(claim, {"running"}, "native_session_id_observed=?", (native_session_id,))
        if registry is not None:
            try:
                registry.set_native_session_id(updated["session_id"], native_session_id)
            except Exception:
                self.needs_reconciliation(claim, "native_projection_conflict")
                raise EngineeringStoreError("native_projection_conflict", "原生线程映射待核对，已保留观察记录。") from None
        return updated

    @classmethod
    def _reconcile(cls, db, row, code):
        if row["status"] in TERMINAL_STATUSES:
            return
        cls._require_slots(db, row)
        changed = db.execute("""UPDATE engineering_jobs SET status='needs_reconciliation',error_code=?,updated_at=?,revision=revision+1
            WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?""", (code, time.time(), row["job_id"], row["owner_id"], row["owner_epoch"], row["status"]))
        if changed.rowcount != 1:
            raise EngineeringStoreError("stale_job_owner", "工程执行身份已失效。")
        for key in cls._slot_keys(row):
            db.execute("UPDATE execution_slots SET blocked_reason=? WHERE slot_key=? AND job_id=? AND owner_id=? AND owner_epoch=?",
                (code, key, row["job_id"], row["owner_id"], row["owner_epoch"]))
        cls._event(db, row, "reconciliation", "job.needs_reconciliation", {"error_code": code})

    def needs_reconciliation(self, claim, code="execution_unknown"):
        if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            raise EngineeringStoreError("invalid_error_code", "工程错误标识无效。", 422)
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] not in ACTIVE_STATUSES:
                raise EngineeringStoreError("invalid_job_state", "工程任务当前不可标记待核对。")
            self._reconcile(db, row, code)
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def complete(self, claim, result):
        if (not isinstance(result, AgentResult) or type(result.success) is not bool
                or not isinstance(result.text, str) or not isinstance(result.error, str)
                or not isinstance(result.native_session_id, str)
                or not isinstance(result.files, list) or len(result.files) > 100
                or any(not isinstance(path, str) or len(path) > 4096 for path in result.files)):
            raise EngineeringStoreError("invalid_engineering_result", "工程结果必须来自执行协议。", 422)
        status = "succeeded" if result.success else "failed"
        raw = {"success": result.success, "text": safe_text(result.text, 50000), "error": safe_text(result.error, 12000),
               "files": [] if contains_private_output("", result.files) else list(result.files),
               "native_session_id": result.native_session_id}
        public_text = raw["text"] if result.success else raw["error"] or raw["text"]
        public_text = public_text or ("工程执行已完成。" if result.success else "工程执行失败。")
        public_text = (f"任务 {claim['job_id']}｜执行状态：{status}\n"
                       "以下为 Codex 结果；测试和部署以正文记录为准。\n\n" + safe_text(public_text, 10000))
        public = {"job_id": claim["job_id"], "status": status, "text": public_text, "files": raw["files"]}
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] in TERMINAL_STATUSES:
                return self._job(row)
            if row["status"] not in {"dispatching", "running"} or (row["status"] == "dispatching" and result.success):
                raise EngineeringStoreError("invalid_job_state", "工程任务尚无可确认的协议结果。")
            self._require_slots(db, row)
            if result.native_session_id and result.native_session_id != row["native_session_id_observed"]:
                raise EngineeringStoreError("native_thread_unobserved", "工程结果的原生线程尚未核对。")
            return self.record_terminal_tx(db, row, raw, public)

    def record_terminal_tx(self, db, row, raw, public):
        """Commit a verified protocol result or an explicitly audited closure."""
        status = public["status"]
        now, final_key = time.time(), f"job:{row['job_id']}:result"
        body = _json(raw)
        db.execute("INSERT INTO engineering_results VALUES (?,?,?,?,?)", (row["job_id"], body, hashlib.sha256(body.encode()).hexdigest(), _json(public), now))
        db.execute("""INSERT INTO chat_messages (conversation_id,message_key,role,sender_id,sender_name,corp_id,text,files,status,created_at)
            VALUES (?,?,'assistant','assistant','SAM','',?,?,?,?)""",
            (row["conversation_id"], final_key, public["text"], _json(raw["files"]), "generated" if status == "succeeded" else "failed", now))
        changed = db.execute("""UPDATE engineering_jobs SET status=?,result_message_key=?,ended_at=?,updated_at=?,lease_until=0,revision=revision+1
            WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?""", (status, final_key, now, now, row["job_id"], row["owner_id"], row["owner_epoch"], row["status"]))
        if changed.rowcount != 1:
            raise EngineeringStoreError("stale_job_owner", "工程执行身份已失效。")
        self._event(db, row, "result", "job.result", {"job_id": row["job_id"], "status": status, "result_message_key": final_key})
        from .delivery_outbox import OutboxStore
        metadata = db.execute("SELECT source_metadata_json FROM agent_turns WHERE turn_id=?", (row["source_turn_id"],)).fetchone()[0]
        terminal = dict(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())
        OutboxStore.enqueue_tx(db, terminal, event_id=f"job:{row['job_id']}:result", public_result=public,
                               source_metadata=json.loads(metadata))
        self._release_slots(db, row)
        return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def result(self, job_id, cid=None):
        with self.reception.connect() as db:
            row = db.execute("""SELECT r.* FROM engineering_results r JOIN engineering_jobs j ON j.job_id=r.job_id
                WHERE j.job_id=? AND (? IS NULL OR j.conversation_id=?)""", (job_id, cid, cid)).fetchone()
            if row is None:
                return None
            return {"job_id": row["job_id"], "result": json.loads(row["result_json"]),
                    "public_result": json.loads(row["public_result_json"]), "result_hash": row["result_hash"], "created_at": row["created_at"]}

    def project(self, job_id, registry):
        job = self.get(job_id)
        if job is None:
            raise EngineeringStoreError("job_not_found", "找不到工程任务。", 404)
        statuses = {"dispatching": "queued", "needs_reconciliation": "waiting_input"}
        status = statuses.get(job["status"], job["status"])
        summary = "执行状态待核对" if status == "waiting_input" else ""
        outcome = self.result(job_id)
        if outcome:
            summary = safe_text(outcome["public_result"]["text"], 1000)
        try:
            task = registry.project_engineering_task(job_id, job["session_id"], status=status,
                revision=job["revision"], progress_summary=summary, started_at=job["started_at"] or job["created_at"],
                ended_at=job["ended_at"] or 0)
        except Exception:
            with self.reception.connect() as db:
                db.execute("UPDATE engineering_jobs SET projection_error='registry_projection_failed' WHERE job_id=? AND revision=?", (job_id, job["revision"]))
            raise EngineeringStoreError("registry_projection_failed", "工程权威记录已保存，兼容任务视图待同步。") from None
        with self.reception.connect() as db:
            db.execute("UPDATE engineering_jobs SET projection_revision=?,projection_error='' WHERE job_id=? AND revision=?", (job["revision"], job_id, job["revision"]))
        return task
