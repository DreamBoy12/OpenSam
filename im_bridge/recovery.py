"""Local operator reconciliation. All writes are scoped, idempotent and audited."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import time

from .engineering_store import EngineeringStoreError
from .progress import safe_text
from .reception_checkpoint import owner_is_dead

# Identifiers are server constants; request data are always SQL parameters.
TARGETS = {
    "engineering": ("engineering_jobs", "job_id"),
    "engineering_delivery": ("delivery_outbox", "delivery_id"),
    "reply_delivery": ("reply_deliveries", "delivery_id"),
}


def overview(model, cid):
    issues, notes = [], []
    with model.snapshot(cid) as db:
        for kind, (table, ident) in TARGETS.items():
            if not model._has_table(db, table):
                continue
            where = "status='needs_reconciliation'" if kind == "engineering" else (
                "status='unknown' OR (status='failed' AND error_code='operator_not_sent')")
            rows = db.execute(
                f"SELECT {ident} AS reference,source_turn_id,status,error_code,updated_at FROM {table} "
                f"WHERE conversation_id=? AND ({where}) ORDER BY updated_at LIMIT 100", (cid,))
            issues.extend(dict(row, kind=kind) for row in rows)
        if model._has_table(db, "agent_events"):
            for row in db.execute("""SELECT payload_json,created_at FROM agent_events
                WHERE conversation_id=? AND kind='operator.recovery' ORDER BY event_seq DESC LIMIT 20""", (cid,)):
                notes.append(dict(json.loads(row[0]), created_at=row[1]))
    return {"issues":issues, "history":notes}


@contextmanager
def _execution_lock(store, required):
    if not required:
        yield
        return
    fd = os.open(store.path.with_suffix(".execution.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EngineeringStoreError("execution_busy", "仍有执行器占用工程锁。") from None
        yield
    finally:
        os.close(fd)


def _close_interrupted(store, db, row):
    if not owner_is_dead(row["owner_pid"],row["owner_started"]):
        raise EngineeringStoreError("owner_active", "工程拥有者仍存活或身份待确认。")
    if row["launch_intent_at"] is not None and not owner_is_dead(row["process_pid"],row["process_started"]):
        raise EngineeringStoreError("child_unconfirmed", "无法证实原工程子进程已退出，可先登记核对依据。")
    store._require_slots(db, row)
    text = "本机操作者已核对进程退出，原任务缺少执行终态，已结束跟踪。"
    raw = dict(success=False, text="", error=text, files=[], native_session_id=row["native_session_id_observed"])
    public = dict(job_id=row["job_id"], status="failed", text=text, files=[])
    store.record_terminal_tx(db, row, raw, public)


def reconcile(store, cid, request):
    data = request.model_dump()
    evidence = data["evidence"].strip()
    if len(evidence) < 4 or safe_text(evidence, 512) != evidence:
        raise EngineeringStoreError("invalid_evidence", "请填写可保存的核对依据或平台回执编号。", 422)
    kind, action = data["kind"], data["action"]
    reference = data["reference"]
    event_id = "review:" + hashlib.sha256((cid+"\0"+data["request_id"]).encode()).hexdigest()
    record = dict(actor="local-owner", target_kind=kind, reference=reference, decision=action, evidence=evidence,
                  observed_at=data["observed_at"])
    table, ident = TARGETS[kind]
    with _execution_lock(store, action == "close_interrupted"), store.reception.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT payload_json FROM agent_events WHERE event_id=? AND conversation_id=?", (event_id,cid)).fetchone()
        if prior:
            saved = json.loads(prior[0])
            if any(saved[k] != v for k,v in record.items()):
                raise EngineeringStoreError("review_conflict", "请求编号已用于另一项核对。")
            return {"saved": True}
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            raise EngineeringStoreError("not_found", "找不到本会话的记录。", 404)
        row = db.execute(f"SELECT * FROM {table} WHERE conversation_id=? AND {ident}=?", (cid,reference)).fetchone()
        if not row:
            raise EngineeringStoreError("not_found", "找不到本会话的记录。", 404)
        if row["updated_at"] != data["observed_at"]:
            raise EngineeringStoreError("stale_review", "状态已改变，请刷新后核对。")
        before = row["status"]
        after = before
        if kind == "engineering":
            if before != "needs_reconciliation" or action not in {"note","close_interrupted"}:
                raise EngineeringStoreError("invalid_review", "任务当前不可核对。")
            if action == "close_interrupted":
                _close_interrupted(store, db, row)
                after = "failed"
        elif action == "retry_not_sent":
            if before != "failed" or row["error_code"] != "operator_not_sent":
                raise EngineeringStoreError("invalid_review", "仅已核实未送达的步骤可重新排队。")
            after = "pending"
            db.execute(f"""UPDATE {table} SET status='pending',error_code='',attempts=0,next_attempt_at=0,
                invoked_at=NULL,updated_at=? WHERE delivery_id=?""", (time.time(),reference))
        elif before == "unknown" and action in {"confirm_sent","confirm_not_sent","note"}:
            if action != "note":
                sent = action == "confirm_sent"
                after = "sent" if sent else "failed"
                result = json.dumps({"kind":"operator_review","accepted":sent})
                db.execute(f"UPDATE {table} SET status=?,receipt_json=?,error_code=?,updated_at=? WHERE delivery_id=?",
                           (after,result,"operator_sent" if sent else "operator_not_sent",time.time(),reference))
        else:
            raise EngineeringStoreError("invalid_review", "送达步骤当前不可执行此操作。")
        record.update(previous=before,status=after,previous_error=row["error_code"])
        if kind != "engineering":
            record["previous_receipt"] = json.loads(row["receipt_json"])
        jid = row["job_id"] if kind != "reply_delivery" else ""
        db.execute("""INSERT INTO agent_events(event_id,conversation_id,turn_id,job_id,kind,payload_json,created_at)
            VALUES (?,?,?,?,'operator.recovery',?,?)""", (event_id,cid,row["source_turn_id"],jid,
            json.dumps(record,ensure_ascii=False),time.time()))
    return {"saved": True}
