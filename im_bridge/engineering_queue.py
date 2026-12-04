"""Database-only queue, execution-slot and explicit continuation primitives."""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from .progress import safe_text


def _error(code, message):
    from .engineering_store import EngineeringStoreError
    raise EngineeringStoreError(code, message)


def ensure_queue_schema_tx(db, *, migrate=False):
    columns = {r[1] for r in db.execute("PRAGMA table_info(agent_turns)")}
    if "context_update_id" not in columns:
        db.execute("ALTER TABLE agent_turns ADD COLUMN context_update_id TEXT NOT NULL DEFAULT ''")
    schema = """
        CREATE TABLE IF NOT EXISTS execution_slots (
            slot_key TEXT PRIMARY KEY,job_id TEXT NOT NULL,owner_id TEXT NOT NULL,
            owner_epoch INTEGER NOT NULL,lease_until REAL NOT NULL,blocked_reason TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(job_id) REFERENCES engineering_jobs(job_id));
        CREATE TABLE IF NOT EXISTS engineering_context_updates (
            update_id TEXT PRIMARY KEY,job_id TEXT NOT NULL,conversation_id TEXT NOT NULL,
            source_turn_id TEXT NOT NULL UNIQUE,message_key TEXT NOT NULL,
            request_json TEXT NOT NULL,request_hash TEXT NOT NULL,attachment_refs_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('queued','applied','rejected')),
            applied_job_id TEXT NOT NULL DEFAULT '',error_code TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,updated_at REAL NOT NULL,
            UNIQUE(job_id,source_turn_id),
            FOREIGN KEY(job_id) REFERENCES engineering_jobs(job_id),
            FOREIGN KEY(source_turn_id) REFERENCES agent_turns(turn_id));
    """
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)
    # A P4 task may still own its slot during upgrade. Never erase that fact.
    jobs = db.execute("SELECT * FROM engineering_jobs WHERE status IN ('dispatching','running','needs_reconciliation')").fetchall() if migrate else []
    for job in jobs:
        for key in ("engineering:global", "engineering:session:" + job["session_id"]):
            db.execute("""INSERT OR IGNORE INTO execution_slots VALUES (?,?,?,?,?,?)""",
                (key, job["job_id"], job["owner_id"], job["owner_epoch"], job["lease_until"],
                 job["error_code"] if job["status"] == "needs_reconciliation" else ""))


class EngineeringQueueMixin:
    _EXECUTABLE = """((t.status='engineering_queued' AND t.job_id=j.job_id) OR EXISTS (
        SELECT 1 FROM engineering_context_updates u WHERE u.source_turn_id=t.turn_id
        AND u.state='applied' AND u.applied_job_id=j.job_id AND t.context_update_id=u.update_id
        AND t.status='answered'))"""

    @staticmethod
    def _slot_keys(job):
        return ("engineering:global", "engineering:session:" + job["session_id"])

    @classmethod
    def _require_slots(cls, db, job):
        for key in cls._slot_keys(job):
            slot = db.execute("SELECT * FROM execution_slots WHERE slot_key=?", (key,)).fetchone()
            if not slot or (slot["job_id"], slot["owner_id"], slot["owner_epoch"]) != (job["job_id"], job["owner_id"], job["owner_epoch"]):
                _error("execution_slot_conflict", "工程执行槽归属无法确认，不能继续写入。")

    @classmethod
    def _occupy_slots(cls, db, old, new):
        for key in cls._slot_keys(new):
            prior = db.execute("SELECT * FROM execution_slots WHERE slot_key=?", (key,)).fetchone()
            if prior:
                if (prior["job_id"], prior["owner_id"], prior["owner_epoch"]) != (old["job_id"], old["owner_id"], old["owner_epoch"]):
                    _error("engineering_busy", "工程执行槽仍被占用，不能启动新任务。")
                changed = db.execute("""UPDATE execution_slots SET owner_id=?,owner_epoch=?,lease_until=?,blocked_reason=''
                    WHERE slot_key=? AND job_id=? AND owner_id=? AND owner_epoch=?""",
                    (new["owner_id"], new["owner_epoch"], new["lease_until"], key, old["job_id"], old["owner_id"], old["owner_epoch"]))
                if changed.rowcount != 1:
                    _error("execution_slot_conflict", "工程执行槽领取发生冲突。")
            else:
                db.execute("INSERT INTO execution_slots VALUES (?,?,?,?,?,'')",
                    (key, new["job_id"], new["owner_id"], new["owner_epoch"], new["lease_until"]))

    @classmethod
    def _release_slots(cls, db, job):
        cls._require_slots(db, job)
        for key in cls._slot_keys(job):
            changed = db.execute("DELETE FROM execution_slots WHERE slot_key=? AND job_id=? AND owner_id=? AND owner_epoch=?",
                                (key, job["job_id"], job["owner_id"], job["owner_epoch"]))
            if changed.rowcount != 1:
                _error("execution_slot_conflict", "工程执行槽释放发生冲突。")

    def candidate_jobs(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            _error("invalid_queue_limit", "工程队列范围无效。")
        with self.reception.connect() as db:
            rows = db.execute(f"""SELECT j.* FROM engineering_jobs j JOIN agent_turns t ON t.turn_id=j.source_turn_id
                WHERE j.status IN ('queued','dispatching','running','needs_reconciliation') AND
                {self._EXECUTABLE}
                ORDER BY CASE WHEN j.status='queued' THEN 1 ELSE 0 END,j.rowid LIMIT ?""", (limit,)).fetchall()
            return [self._job(row) for row in rows]

    def can_execute(self, job):
        with self.reception.connect() as db:
            return db.execute(f"""SELECT 1 FROM engineering_jobs j JOIN agent_turns t ON t.turn_id=j.source_turn_id
                WHERE j.job_id=? AND j.conversation_id=? AND {self._EXECUTABLE}""",
                (job["job_id"], job["conversation_id"])).fetchone() is not None

    def projection_candidates(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            _error("invalid_queue_limit", "任务视图同步范围无效。")
        with self.reception.connect() as db:
            return [self._job(row) for row in db.execute("""SELECT * FROM engineering_jobs
                WHERE status IN ('succeeded','failed','cancelled')
                AND (projection_revision<>revision OR projection_error<>'') ORDER BY rowid LIMIT ?""", (limit,))]

    def renew(self, claim, lease_seconds=30):
        if type(lease_seconds) not in (int, float) or not 0 < lease_seconds <= 300:
            _error("invalid_lease", "工程租约参数无效。")
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] not in {"dispatching", "running"}:
                _error("invalid_job_state", "已停止的工程任务不能续约。")
            self._require_slots(db, row)
            now, lease = time.time(), time.time() + lease_seconds
            changed = db.execute("""UPDATE engineering_jobs SET lease_until=?,updated_at=?
                WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?""",
                (lease, now, row["job_id"], row["owner_id"], row["owner_epoch"], row["status"]))
            if changed.rowcount != 1:
                _error("stale_job_owner", "工程执行身份已失效。")
            for key in self._slot_keys(row):
                db.execute("UPDATE execution_slots SET lease_until=? WHERE slot_key=? AND job_id=? AND owner_id=? AND owner_epoch=?",
                    (lease, key, row["job_id"], row["owner_id"], row["owner_epoch"]))
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def progress(self, claim, key, kind, title, text="", status="running"):
        from .engineering_store import _identifier
        _identifier(key, limit=160)
        if kind not in {"status", "plan", "summary", "message", "command", "tool", "search", "file", "error"} or status not in {"running", "completed", "failed"}:
            _error("invalid_progress", "工程进度格式无效。")
        payload = {"key": key, "kind": kind, "title": safe_text(title, 120), "text": safe_text(text, 6000), "status": status}
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] not in {"dispatching", "running"}:
                _error("invalid_job_state", "已停止的工程任务不能更新进度。")
            self._require_slots(db, row)
            changed = db.execute("""UPDATE engineering_jobs SET updated_at=?,revision=revision+1
                WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status=?""",
                (time.time(), row["job_id"], row["owner_id"], row["owner_epoch"], row["status"]))
            if changed.rowcount != 1:
                _error("stale_job_owner", "工程执行身份已失效。")
            self._event(db, row, "progress:" + str(row["revision"] + 1), "job.progress", payload)
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def release_unlaunched(self, claim):
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (claim["job_id"],)).fetchone()
            self._matching(row, claim)
            if row["status"] != "dispatching" or row["launch_intent_at"] is not None or row["attempt"]:
                _error("launch_already_recorded", "工程可能已经启动，不能释放执行槽。")
            self._release_slots(db, row)
            changed = db.execute("""UPDATE engineering_jobs SET status='queued',owner_id='',owner_pid=0,owner_started='',
                lease_until=0,updated_at=?,revision=revision+1 WHERE job_id=? AND owner_id=? AND owner_epoch=? AND status='dispatching'""",
                (time.time(), row["job_id"], row["owner_id"], row["owner_epoch"]))
            if changed.rowcount != 1:
                _error("stale_job_owner", "工程执行身份已失效。")
            return self._job(db.execute("SELECT * FROM engineering_jobs WHERE job_id=?", (row["job_id"],)).fetchone())

    def shutdown(self, claim):
        current = self.get(claim["job_id"])
        self._matching(current, claim)
        if current["status"] in {"succeeded", "failed", "cancelled"}:
            return current
        if current["launch_intent_at"] is not None:
            return self.needs_reconciliation(claim, "worker_shutdown_unknown")
        return self.release_unlaunched(claim)

    @staticmethod
    def _context_update(row, *, fresh=False):
        if row is None:
            return None
        value = dict(row)
        value["request"] = json.loads(value.pop("request_json"))
        value["attachment_refs"] = json.loads(value.pop("attachment_refs_json"))
        value["fresh"] = fresh
        return value

    def context_update(self, update_id, cid=None):
        with self.reception.connect() as db:
            return self._context_update(db.execute("SELECT * FROM engineering_context_updates WHERE update_id=? AND (? IS NULL OR conversation_id=?)", (update_id, cid, cid)).fetchone())

    def context_update_for_turn(self, turn_id, cid=None):
        with self.reception.connect() as db:
            return self._context_update(db.execute("SELECT * FROM engineering_context_updates WHERE source_turn_id=? AND (? IS NULL OR conversation_id=?)", (turn_id, cid, cid)).fetchone())

    def list_context_updates(self, parent_job_id, cid, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            _error("invalid_queue_limit", "工程补充查询范围无效。")
        with self.reception.connect() as db:
            return [self._context_update(row) for row in db.execute("""SELECT u.* FROM engineering_context_updates u
                JOIN engineering_jobs j ON j.job_id=u.job_id AND j.conversation_id=u.conversation_id
                WHERE u.job_id=? AND u.conversation_id=? ORDER BY u.rowid LIMIT ?""", (parent_job_id, cid, limit))]

    def queue_context_update(self, claim, parent_job_id, request):
        from .engineering_store import ExecutionBinding, _json
        with self.reception.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            turn = db.execute("SELECT * FROM agent_turns WHERE turn_id=?", (claim["turn_id"],)).fetchone()
            self.reception._matching(turn, claim)
            parent = db.execute("SELECT * FROM engineering_jobs WHERE job_id=? AND conversation_id=?", (parent_job_id, claim["conversation_id"])).fetchone()
            if not parent:
                _error("job_not_found", "找不到本会话的原工程任务。")
            binding = ExecutionBinding(**{k: parent[k] for k in ExecutionBinding.__dataclass_fields__})
            from dataclasses import replace
            body = self._request(db, claim, request, replace(binding, continue_from_job_id=parent_job_id))
            digest = hashlib.sha256(body.encode()).hexdigest()
            prior = db.execute("SELECT * FROM engineering_context_updates WHERE source_turn_id=?", (claim["turn_id"],)).fetchone()
            if prior:
                if prior["job_id"] != parent_job_id or prior["request_hash"] != digest:
                    _error("context_update_conflict", "同一补充回合不能覆盖原资料。")
                return self._context_update(prior)
            if turn["status"] != "interpreting" or turn["job_id"] or turn["context_update_id"]:
                _error("turn_not_running", "本回合不能再排队工程补充。")
            update_id, now = "update_" + uuid.uuid4().hex, time.time()
            db.execute("""INSERT INTO engineering_context_updates
                (update_id,job_id,conversation_id,source_turn_id,message_key,request_json,request_hash,attachment_refs_json,state,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,'queued',?,?)""", (update_id, parent_job_id, claim["conversation_id"], claim["turn_id"],
                    claim["source_message_key"], body, digest, _json(request.get("attachment_refs", [])), now, now))
            db.execute("UPDATE agent_turns SET context_update_id=? WHERE turn_id=? AND context_update_id=''", (update_id, claim["turn_id"]))
            event_job = dict(parent)
            event_job["source_turn_id"] = claim["turn_id"]
            self._event(db, event_job, "context:" + update_id, "job.context_queued", {"update_id": update_id})
            return self._context_update(db.execute("SELECT * FROM engineering_context_updates WHERE update_id=?", (update_id,)).fetchone(), fresh=True)

    @staticmethod
    def _ready_context_rows(db):
        rows = db.execute("""SELECT u.*,j.session_id FROM engineering_context_updates u
            JOIN engineering_jobs j ON j.job_id=u.job_id WHERE u.state='queued' ORDER BY u.rowid""").fetchall()
        seen, ready = set(), []
        for update in rows:
            session_id = update["session_id"]
            if session_id in seen:
                continue
            seen.add(session_id)
            turn = db.execute("SELECT status,context_update_id FROM agent_turns WHERE turn_id=?", (update["source_turn_id"],)).fetchone()
            if not turn or turn["status"] != "answered" or turn["context_update_id"] != update["update_id"]:
                continue
            # Every previous continuation in this execution session must finish
            # before the next input is materialized; never mutate a running job.
            jobs = db.execute("SELECT * FROM engineering_jobs WHERE session_id=? ORDER BY rowid", (session_id,)).fetchall()
            if not jobs or any(j["status"] not in {"succeeded", "failed", "cancelled"} for j in jobs):
                continue
            predecessor = jobs[-1]
            if not predecessor["native_session_id_observed"]:
                continue
            value = dict(update)
            value.pop("session_id")
            value["effective_parent_job_id"] = predecessor["job_id"]
            ready.append(value)
        return ready

    def ready_context_updates(self):
        with self.reception.connect() as db:
            return [self._context_update(row) for row in self._ready_context_rows(db)]

    def submit_context_update(self, update_id, *, binding):
        return self._submit(None, None, binding=binding, tool_call_id="", context_update_id=update_id)
