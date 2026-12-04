"""Conversation-serial reception; durable engineering receipts wake a worker."""
from __future__ import annotations

import time
import threading

from .progress import emit, report_to
from .reception_store import ReceptionStore, ReceptionStoreError, TurnOwner, FINAL_STATUSES


class ReceptionTurnFailed(Exception):
    def __init__(self, reply):
        self.reply = reply


def process_reception(router, msg, target_session_id="", on_accepted=None):
    from .message_router import IncomingMessage, OutgoingMessage
    from .reception_checkpoint import ReceptionCheckpointStore, CheckpointInvocationError, owner_is_dead

    store = ReceptionStore(router.config, router.attachment_store)
    from .engineering_service import (submission_factory, queued_result, wake_engineering,
                                      context_update_factory, context_update_result)
    from .engineering_store import EngineeringStore
    jobs = EngineeringStore(router.config, store)
    checkpoints = ReceptionCheckpointStore(router.desktop_store.path.with_name("reception-checkpoints.sqlite3"))
    prepared = store.prepare(msg)
    cid, key = prepared["conversation_id"], prepared["source_message_key"]
    owner = TurnOwner.current()

    def input_message(claim):
        return {"role": "user", "content": [{"type": "text", "text": p["text"]} if p["type"] == "text"
            else {"type": "image_ref" if p["type"] == "image" else "file_ref", "attachment_id": p["attachment_id"]} for p in claim["input_parts"]]}

    def execute(turn, source, target, lock, *, recovered=False, preparation_error=None, deadline=None, acknowledge=False):
        claim = store.claim(turn["turn_id"], owner, recover=recovered,
                            owner_dead_confirmed=recovered, conversation_lock_held=True)
        with router.desktop_store.connect() as db:
            old = db.execute("SELECT id FROM executions WHERE message_key=?", (claim["source_message_key"],)).fetchone()
            if old:
                rid = old[0]
                db.execute("UPDATE executions SET state='running',updated_at=?,ended_at=NULL,owner_pid=?,owner_started=? WHERE id=?",
                           (time.time(), owner.pid, owner.started, rid))
        if not old:
            rid = router.desktop_store.start_execution(cid, claim["source_message_key"])
        if acknowledge and on_accepted:
            try:
                on_accepted()
            except Exception:
                pass
        candidate = None
        committed = False
        failed_reply = []
        heartbeat_stop, heartbeat_failed = threading.Event(), threading.Event()
        def heartbeat():
            while not heartbeat_stop.wait(5):
                try:
                    store.renew(claim)
                except Exception:
                    heartbeat_failed.set()
                    return
        renewer = threading.Thread(target=heartbeat, name="reception-lease", daemon=True)
        renewer.start()
        try:
            with report_to(lambda *args: router.desktop_store.step(rid, *args)):
                emit("accepted", "status", "已接收，开始处理")
                if source.platform in {"dingtalk", "feishu"}:
                    from .reply_outbox import ReplyOutbox
                    with store.connect() as db:
                        if not ReplyOutbox.check_admitted_identity(db, router.config, claim):
                            raise ReceptionTurnFailed(OutgoingMessage(text="原消息的发送身份需要核对。", status="failed"))
                personal = router.personal_reply_rule(source)
                if ((source.bot_instance.startswith("dws-personal:") and not personal)
                        or (not personal and source.platform in {"dingtalk", "feishu"}
                            and not router.desktop_store.allows(source.platform, source.is_direct,
                                source.chat_id, source.sender_id, source.sender_corp_id))):
                    raise ReceptionTurnFailed(OutgoingMessage(
                        text="原消息的接待权限或身份规则已改变，本轮未继续处理。", status="failed"))
                if preparation_error is not None:
                    failed_reply.append(preparation_error)
                    raise ReceptionTurnFailed(preparation_error)
                memory_snapshot = None
                def invoke(previous):
                    nonlocal memory_snapshot
                    state = store.state(cid)
                    if router.config.agent.deepagents.memory_commit_mode == "deferred":
                        from .memory_queue import MemoryQueue
                        memory_snapshot = MemoryQueue(store).snapshot(cid)
                        state["memory_state"] = memory_snapshot["snapshot"]
                    update = jobs.context_update_for_turn(claim["turn_id"], cid)
                    if update:
                        result = context_update_result(update)
                        return {"result": result, "memory": state["memory_state"], "messages": [
                            input_message(claim), {"role": "assistant", "content": result["text"]}]}
                    existing_job = jobs.job_for_turn(claim["turn_id"], cid)
                    if existing_job:
                        result = queued_result(existing_job)
                        return {"result": result, "memory": state["memory_state"], "messages": [
                            input_message(claim),
                            {"role": "assistant", "content": result["text"]}]}
                    if deadline is not None and time.monotonic() >= deadline:
                        reply = OutgoingMessage(text="本轮接待准备或排队超时，未调用模型，请重新发送。", status="failed")
                        failed_reply.append(reply)
                        raise ReceptionTurnFailed(reply)
                    try:
                        reply = router._process_reception(source, cid, claim["source_message_key"], target,
                            prepared_parts=claim["input_parts"], deadline=deadline,
                            memory_state=state["memory_state"],
                            engineering_submit_factory=submission_factory(router, jobs, claim, source),
                            context_update_factory=context_update_factory(router, jobs, claim, source))
                    except Exception:
                        update = jobs.context_update_for_turn(claim["turn_id"], cid)
                        if not update:
                            raise
                        result = context_update_result(update)
                        return {"result": result, "memory": state["memory_state"], "messages": [
                            input_message(claim), {"role": "assistant", "content": result["text"]}]}
                    submitted = jobs.job_for_turn(claim["turn_id"], cid)
                    if submitted:
                        # Once a tool has committed, its receipt is a business
                        # fact even if model text, memory or work messages fail
                        # validation. Never turn it into an invitation to resubmit.
                        result = queued_result(submitted)
                        fallback = {"result": result, "memory": state["memory_state"], "messages": [
                            input_message(claim),
                            {"role": "assistant", "content": result["text"]}]}
                        try:
                            from .reception_checkpoint import _payload
                            memory = store.validate_memory(cid, reply.memory_state or state["memory_state"])
                            messages = list(reply.checkpoint_messages or fallback["messages"])
                            messages.append({"role": "assistant", "content": result["text"]})
                            payload = {"result": result, "memory": memory, "messages": messages}
                            _payload(payload)
                            return payload
                        except Exception:
                            return fallback
                    if reply.status == "failed":
                        failed_reply.append(reply)
                        raise ReceptionTurnFailed(reply)
                    result = {"status": reply.reception_status or "answered", "text": reply.text}
                    if reply.engineering_job_id:
                        result["job_id"] = reply.engineering_job_id
                    if reply.context_update_id:
                        result["context_update_id"] = reply.context_update_id
                    return {"result": result,
                            "memory": store.validate_memory(cid, reply.memory_state or state["memory_state"]),
                            "messages": reply.checkpoint_messages or [
                                input_message(claim),
                                {"role": "assistant", "content": reply.text}]}
                def checkpoint_invoke(previous):
                    payload = invoke(previous)
                    if router.config.agent.deepagents.memory_commit_mode == "deferred":
                        payload["memory"] = memory_snapshot
                    return payload
                candidate = checkpoints.run(claim, checkpoint_invoke, lock=lock)
                if heartbeat_failed.is_set():
                    raise ReceptionStoreError("reception_lease_lost", "接待租约需要核对。")
                store.complete(claim, candidate.checkpoint_id, candidate.result, candidate.memory)
                committed = True
            router.desktop_store.finish_execution(rid, "completed")
            wake_engineering(router)
            return OutgoingMessage(text=candidate.result["text"])
        except ReceptionTurnFailed as error:
            store.fail(claim, "reception_failed", error.reply.text)
            router.desktop_store.finish_execution(rid, "failed")
            return error.reply
        except CheckpointInvocationError:
            reply = failed_reply[0] if failed_reply else OutgoingMessage(
                text="本轮内容或接待结果未通过保存检查，请调整内容后重试。", status="failed")
            store.fail(claim, "reception_validation_failed", reply.text)
            router.desktop_store.finish_execution(rid, "failed")
            return reply
        except Exception:
            if committed:
                # Progress or runner infrastructure may fail after a durable
                # reception commit. Its receipt remains true and queryable.
                return OutgoingMessage(text=candidate.result["text"])
            if failed_reply:
                store.fail(claim, "reception_failed", failed_reply[0].text)
                router.desktop_store.finish_execution(rid, "failed")
                return failed_reply[0]
            # A checkpoint may have committed before an I/O/verification exception.
            # Retain the turn for dead-owner reconciliation; never overwrite a
            # potentially valid result with an ordinary failed final message.
            try:
                store.fail(claim, "checkpoint_reconciliation", status="needs_reconciliation")
            finally:
                router.desktop_store.finish_execution(rid, "failed")
            return OutgoingMessage(text="本轮接待状态待核对，请稍后重试。", status="failed")
        finally:
            heartbeat_stop.set()
            renewer.join(timeout=1)

    with checkpoints.lock(cid, blocking=True) as lock:
        prior = store.for_message(cid, key)
        # Metadata-only dedup for platform media events: do not re-download the
        # same immutable platform message after it has already been accepted.
        if prior and msg.attachment_loader:
            original = store.message(prior["turn_id"])
            if any(original.get(field) != getattr(msg, field) for field in
                   ("text", "sender_id", "platform", "bot_instance", "chat_id")):
                raise ReceptionStoreError("message_conflict", "同一消息标识不能用于不同内容。")
            if prior["status"] in FINAL_STATUSES:
                wake_engineering(router)
                return OutgoingMessage()
        elif prior:
            store.accept(msg, msg.parts or [{"type": "text", "text": msg.text}], prepared)
            if prior["status"] in FINAL_STATUSES:
                wake_engineering(router)
                return OutgoingMessage()
        else:
            # Pre-P3 receipts remain authoritative and are never silently rerun.
            with router.desktop_store.connect() as db:
                if db.execute("SELECT 1 FROM chat_messages WHERE message_key=?", (key,)).fetchone():
                    return OutgoingMessage()

        for pending in store.pending(cid):
            if pending["status"] != "accepted":
                if not owner_is_dead(pending["owner_pid"], pending["owner_started"]):
                    raise ReceptionStoreError("conversation_busy", "该会话有待核对的接待回合，请稍后重试。")
                candidate = checkpoints.recover(pending, lock=lock,
                    owner_pid=pending["owner_pid"], owner_started=pending["owner_started"])
                if candidate is not None:
                    store.complete(pending, candidate.checkpoint_id, candidate.result, candidate.memory)
                    with router.desktop_store.connect() as db:
                        execution = db.execute("SELECT id FROM executions WHERE message_key=?", (pending["source_message_key"],)).fetchone()
                    if execution:
                        router.desktop_store.finish_execution(execution[0], "completed")
                    wake_engineering(router)
                    if pending["turn_id"] == (prior or {}).get("turn_id"):
                        return OutgoingMessage(text=candidate.result["text"])
                    continue
            metadata = store.message(pending["turn_id"])
            source = IncomingMessage(**metadata)
            target = (router.desktop_store.conversation(cid).get("session_id", "")
                      if source.platform == "desktop" else "")
            preparation_error = (OutgoingMessage(text="图片接收或下载失败，请重新上传。 图片未完整准备好，本轮没有调用模型。",
                status="failed", user_visible_error=True) if source.attachment_error else None)
            reply = execute(pending, source, target, lock, recovered=pending["status"] != "accepted",
                            preparation_error=preparation_error,
                            deadline=(time.monotonic() + msg.reception_budget_seconds if msg.reception_budget_seconds is not None
                                      and pending["turn_id"] == (prior or {}).get("turn_id") else None))
            if pending["turn_id"] == (prior or {}).get("turn_id"):
                return reply
            if reply.status == "failed" and store.get(pending["turn_id"])["status"] == "needs_reconciliation":
                raise ReceptionStoreError("conversation_busy", "前一回合需要核对，暂不能开始新回合。")

        deadline = time.monotonic() + (msg.reception_budget_seconds if msg.reception_budget_seconds is not None
                                       else router.config.agent.deepagents.turn_timeout_seconds)
        parts, preparation_error = msg.parts or [{"type": "text", "text": msg.text}], None
        try:
            if msg.attachment_error:
                raise ValueError("attachment receipt failed")
            if msg.attachment_loader:
                parts = msg.attachment_loader(cid, deadline=deadline)
            if time.monotonic() >= deadline:
                raise ValueError("attachment deadline exceeded")
            turn = store.accept(msg, parts, prepared)
        except ReceptionStoreError:
            raise
        except Exception:
            # Failed media are accepted as a failed text receipt, without binding
            # unavailable image IDs and without entering the model.
            parts = [{"type": "text", "text": msg.text}]
            turn = store.accept(msg, parts, prepared)
            preparation_error = OutgoingMessage(text="图片接收或下载失败，请重新上传。 图片未完整准备好，本轮没有调用模型。",
                                                status="failed", user_visible_error=True)
        if not turn["fresh"]:
            return OutgoingMessage()
        return execute(turn, msg, target_session_id, lock, preparation_error=preparation_error,
                       deadline=deadline, acknowledge=True)
