"""Trusted handoff, explicit supplement queue and background-worker wakeups."""
from __future__ import annotations

from dataclasses import replace

from .engineering_store import EngineeringStore, EngineeringStoreError, TERMINAL_STATUSES


def _authorized(router, source):
    if source.bot_instance.startswith("dws-personal:") or router.personal_reply_rule(source):
        return False
    return source.platform not in {"dingtalk", "feishu"} or router.desktop_store.allows(
        source.platform, source.is_direct, source.chat_id, source.sender_id, source.sender_corp_id)


def _policy(router, source):
    from .engineering_handoff import EngineeringHandoffPolicy
    return EngineeringHandoffPolicy(router.registry, router.attachment_store,
        authorize=lambda: _authorized(router, source), sender_name=source.sender_name,
        heartbeat_timeout=router.config.session.heartbeat_timeout)


def queued_result(job):
    return {"status": "engineering_queued", "job_id": job["job_id"],
            "text": f"已接收工程任务 {job['job_id']}，可用 /task {job['job_id']} 查询实际结果。"}


def context_update_result(update):
    return {"status": "answered", "context_update_id": update["update_id"],
            "text": f"补充已保存，将在当前工程结束且线程核对后依次处理。可用 /task {update['job_id']} 查询。"}


def wake_engineering(router):
    runtime = getattr(router, "runtime", None)
    if runtime is not None:
        runtime.wake()


def context_update_factory(router, store, claim, source):
    def enqueue(context):
        with store.reception.connect() as db:
            from .memory_queue import has_pending
            if has_pending(db, context.conversation_id, before_turn=claim['turn_id']):
                raise EngineeringStoreError("memory_pending", "历史上下文尚未核对，暂不能续接工程。")
        if not _authorized(router, source):
            raise EngineeringStoreError("engineering_not_authorized", "本会话没有工程执行身份。")
        # Only a parsed, explicit /continue can reach this path. Save immutable
        # original text/images; no running process receives stdin or new facts.
        goal = source.text.split(maxsplit=2)[2].strip()
        # The selected job already owns its earlier thread context. A later chat
        # topic must not contribute unrelated facts to this explicit supplement.
        supplement_context = replace(context, memory_state={}, memory_sources=())
        request, _ = _policy(router, source).build(supplement_context, {"goal": goal[:2000]})
        update = store.queue_context_update(claim, context.continue_job_id, request)
        return context_update_result(update)
    return enqueue


def materialize_context_updates(router, store):
    from .message_router import IncomingMessage
    from .engineering_store import ExecutionBinding
    for update in store.ready_context_updates():
        try:
            parent = store.get(update["effective_parent_job_id"], update["conversation_id"])
            source = IncomingMessage(**store.reception.message(update["source_turn_id"]))
            policy = _policy(router, source)
            store.project(parent["job_id"], router.registry)
            session = router.registry.get_session(parent["session_id"])
            if not session or session.native_session_id != parent["native_session_id_observed"]:
                continue
            binding = ExecutionBinding(session_id=session.session_id, device_id=session.device_id,
                project_id=parent["project_id"], working_dir=parent["working_dir"],
                native_session_id=session.native_session_id, actor_id=source.sender_id,
                target_session_id=parent["target_session_id"], continue_from_job_id=parent["job_id"])
            request = dict(update["request"], continue_job_id=parent["job_id"])
            policy.validate_for_launch(request, binding)
            store.submit_context_update(update["update_id"], binding=binding)
        except Exception:
            # Keep the durable supplement pending when ACL, images or target
            # cannot be validated. Never silently omit it or create a new thread.
            continue


def submission_factory(router, store, claim, source):
    def factory(context):
        def submit(proposal, tool_call_id):
            if not router.registry or not _authorized(router, source):
                raise EngineeringStoreError("engineering_not_authorized", "本会话没有工程执行身份。")
            previous = store.job_for_turn(claim["turn_id"], context.conversation_id)
            if previous:
                return {"job_id": previous["job_id"], "queued": True, "status": previous["status"]}
            with store.reception.connect() as db:
                from .memory_queue import has_pending
                if has_pending(db, context.conversation_id, before_turn=claim['turn_id']):
                    raise EngineeringStoreError("memory_pending", "历史上下文尚未核对，暂不能提交工程。请稍后重试。")
            policy = _policy(router, source)
            request, binding = policy.build(context, proposal)
            if context.continue_job_id:
                old = store.get(context.continue_job_id, context.conversation_id)
                if (not old or old["status"] not in TERMINAL_STATUSES
                        or old["target_session_id"] != context.target_session_id
                        or not old["native_session_id_observed"]):
                    raise EngineeringStoreError("engineering_continuation_invalid", "只能续接本会话已结束且线程已核对的任务。")
                store.project(old["job_id"], router.registry)
                session = router.registry.get_session(old["session_id"])
                if not session or session.native_session_id != old["native_session_id_observed"]:
                    raise EngineeringStoreError("engineering_continuation_invalid", "原任务线程需要核对。")
            else:
                session = router.registry.ensure_engineering_session(claim["turn_id"], context.conversation_id,
                    context.target_session_id, source.sender_id)
            binding = replace(binding, session_id=session.session_id, device_id=session.device_id,
                              native_session_id=session.native_session_id,
                              continue_from_job_id=context.continue_job_id)
            policy.validate_for_launch(request, binding)
            job = store.submit(claim, request, binding=binding, tool_call_id=tool_call_id)
            # The authoritative receipt survives a registry I/O failure. Execution
            # will retry projection before launch, never submit another job.
            try:
                store.project(job["job_id"], router.registry)
            except Exception:
                pass
            return {"job_id": job["job_id"], "queued": True, "status": job["status"]}
        return submit
    return factory


def execute_submitted(router, store, turn, source):
    """Keep the committed receipt truthful across first-run, retry and recovery."""
    try:
        return _execute_submitted(router, store, turn, source)
    except Exception:
        try:
            job = store.job_for_turn(turn["turn_id"], turn["conversation_id"])
            if job:
                result = store.result(job["job_id"], turn["conversation_id"])
                return result["public_result"]["text"] if result else queued_result(job)["text"]
        except Exception:
            pass
        return "接待结果已保存，后续处理状态暂时无法读取，请稍后查询。"


def _execute_submitted(router, store, turn, source):
    """Called after reception commit, while the router holds its global flock."""
    job = store.job_for_turn(turn["turn_id"], turn["conversation_id"])
    if not job or job["status"] in TERMINAL_STATUSES:
        return ""
    from .message_router import IncomingMessage
    source = IncomingMessage(**store.reception.message(turn["turn_id"]))
    from .progress import report_to
    from contextlib import nullcontext
    with router.desktop_store.connect() as db:
        execution = db.execute("SELECT id FROM executions WHERE message_key=?", (turn["source_message_key"],)).fetchone()
        if execution:
            db.execute("UPDATE executions SET state='running',ended_at=NULL WHERE id=?", (execution[0],))
    progress = (report_to(lambda *args: router.desktop_store.step(execution[0], *args))
                if execution else nullcontext())
    try:
        from .engineering_runner import EngineeringRunner
        runner = EngineeringRunner(router.config, store=store, registry=router.registry,
                                   handoff=_policy(router, source))
        with progress:
            job = runner.run(job["job_id"], execution_lock_held=True)
    except Exception:
        # The runner owns launch reconciliation. A reception terminal must never
        # be changed because a subsequent engineering step could not finish.
        job = store.get(job["job_id"], turn["conversation_id"])
    if execution:
        router.desktop_store.finish_execution(execution[0], "completed" if job["status"] == "succeeded" else "failed")
    result = store.result(job["job_id"], turn["conversation_id"])
    if result:
        return result["public_result"]["text"]
    label = "执行状态待核对，未自动重跑" if job["status"] == "needs_reconciliation" else "尚未完成"
    return f"工程任务 {job['job_id']}：{label}。可用 /task {job['job_id']} 查询。"


def engineering_control(router, cid, parts, target_session_id=""):
    from .message_router import OutgoingMessage
    command = parts[0].lower()
    if len(parts) != (2 if command == "/task" else 3):
        return OutgoingMessage(text="用法：/task <任务编号> 或 /continue <任务编号> <需求>"), None
    store = EngineeringStore(router.config)
    job = store.get(parts[1], cid)
    if not job:
        return OutgoingMessage(text="找不到本会话的该工程任务。"), None
    if command == "/task":
        result = store.result(job["job_id"], cid)
        labels = {"queued": "已排队", "dispatching": "准备执行", "running": "处理中",
                  "succeeded": "已完成", "failed": "失败", "cancelled": "已取消",
                  "needs_reconciliation": "执行状态待核对，未自动重跑"}
        text = f"工程任务 {job['job_id']}：{labels[job['status']]}。"
        if result:
            text += "\n" + result["public_result"]["text"]
            from .delivery_outbox import OutboxStore
            deliveries = OutboxStore(router.config).for_job(job["job_id"], cid)
            delivery_labels = {"pending": "待发送", "sending": "发送中", "sent": "已保存到本地/平台已接收",
                               "failed": "发送失败", "unknown": "发送结果未知，未自动重发"}
            if deliveries:
                text += "\n送达：" + "；".join(
                    f"{d['part_index'] + 1}/{d['part_count']} {delivery_labels[d['status']]}" for d in deliveries)
        updates = store.list_context_updates(job["job_id"], cid)
        if updates:
            text += "\n补充需求：" + "；".join(
                (f"已排入任务 {u['applied_job_id']}" if u["state"] == "applied" else
                 "等待原工程结束或核对目标、权限及图片" if u["state"] == "queued" else "补充未被采用")
                for u in updates)
        from .progress import safe_text
        return OutgoingMessage(text=safe_text(text, 11800)), None
    if target_session_id and target_session_id != job["target_session_id"]:
        return OutgoingMessage(text="工程目标不一致，请先用 /task 查询。"), None
    return None, (job["job_id"], job["target_session_id"], parts[2].strip())
