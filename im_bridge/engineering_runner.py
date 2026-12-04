"""Synchronous P4 executor with durable launch fencing and strict Codex terminals.

Only EngineeringStore jobs authorize this boundary. Registry tasks are projections
and can never start Codex. The router may lend its existing global execution lock;
standalone calls acquire the same lock themselves. The P5 runtime owns scheduling
and bounded shutdown; this runner performs one durably fenced invocation.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import logging
import os
import threading

from .agent_base import AgentResult
from .codex_client import CodexClient, EngineeringCodexResult
from .codex_stream import CodexControl, CodexObserver
from .engineering_store import EngineeringStoreError, TERMINAL_STATUSES
from .reception_checkpoint import owner_is_dead
from .reception_store import TurnOwner


logger = logging.getLogger(__name__)


class EngineeringRunnerBusy(RuntimeError):
    """Safe refusal to overlap an existing or unverified execution."""


class _PreflightFailed(ValueError):
    pass


class EngineeringRunner:
    def __init__(self, config, *, store, registry, handoff, client=None,
                 stop_event=None, control=None, heartbeat_interval=5):
        self.config, self.store, self.registry, self.handoff = config, store, registry, handoff
        self.client = client
        self.owner = TurnOwner.current()
        self.lock_path = self.store.path.with_suffix(".execution.lock")
        self.stop_event = stop_event
        self.control = control or CodexControl()
        self.heartbeat_interval = heartbeat_interval

    def _stopping(self):
        return self.control.stopped or (self.stop_event is not None and self.stop_event.is_set())

    def request_stop(self):
        self.control.request_stop()

    def stop(self, timeout=3):
        return self.control.stop(timeout)

    @contextmanager
    def _heartbeat(self, claim):
        done = threading.Event()
        def renew():
            while not done.wait(self.heartbeat_interval):
                if self._stopping():
                    break
                try:
                    self.store.renew(claim)
                except Exception:
                    # A failed fence/heartbeat is not permission to keep doing
                    # external work. Only this runner's owned child is stopped.
                    self.control.request_stop()
                    break
        thread = threading.Thread(target=renew, name="engineering-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(timeout=.5)

    @contextmanager
    def _progress(self, claim):
        from .progress import _sink, report_to
        previous = _sink.get()
        def save(key, kind, title, text="", status="running"):
            # The legacy parser's oversize notice is a safe status update.
            args = (key, "status" if kind == "notice" else kind, title, text, status)
            try:
                self.store.progress(claim, *args)
            except Exception:
                self.control.request_stop()
                raise
            if previous is not None:
                previous(*args)
        with report_to(save):
            yield

    @contextmanager
    def _execution_lock(self, already_held):
        if already_held:
            # This flag is supplied only by the trusted router, never a tool arg.
            yield
            return
        descriptor = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise EngineeringRunnerBusy("已有工程调用持有执行锁，未启动本任务。") from None
            yield
        finally:
            os.close(descriptor)

    def retry_projection(self, job_id):
        """Repair compatibility views only; even queued jobs never execute here."""
        self.store.project(job_id, self.registry)
        return self.store.get(job_id)

    def _project(self, job_id):
        try:
            self.retry_projection(job_id)
        except Exception:
            # The authority/result has committed. A view failure is not a reason
            # to call Codex or overwrite that result with a second answer.
            logger.warning("Engineering registry projection remains pending")
        return self.store.get(job_id)

    def _uncertain(self, claim, code):
        current = self.store.get(claim["job_id"])
        if current["status"] in TERMINAL_STATUSES:
            return self._project(claim["job_id"])
        if current["status"] != "needs_reconciliation":
            self.store.needs_reconciliation(claim, code)
        return self._project(claim["job_id"])

    def run(self, job_id, *, execution_lock_held=False):
        """Execute an unlaunched authoritative job once, or return its saved state."""
        with self._execution_lock(execution_lock_held):
            job = self.store.get(job_id)
            if job is None:
                raise EngineeringStoreError("job_not_found", "找不到工程任务。", 404)
            if self._stopping():
                return job
            if job["status"] in TERMINAL_STATUSES or job["status"] == "needs_reconciliation":
                return self._project(job_id)
            if not self.store.can_execute(job):
                raise EngineeringRunnerBusy("工程交接的接待终态尚未提交，未启动 Codex。")
            recover = job["status"] != "queued"
            if recover and not owner_is_dead(job["owner_pid"], job["owner_started"]):
                raise EngineeringRunnerBusy("原工程进程身份尚未确认结束，不能重新执行。")
            try:
                claim = self.store.claim_for_execution(job_id, self.owner,
                    execution_lock_held=True, recover=recover)
            except EngineeringStoreError as error:
                if error.code == "needs_reconciliation":
                    return self._project(job_id)
                raise
            with self._heartbeat(claim), self._progress(claim):
                return self._run_claim(claim)

    def _run_claim(self, claim):
        job_id = claim["job_id"]
        try:
            if self._stopping():
                self.store.shutdown(claim)
                return self._project(job_id)
            # Recheck ACL, source text, target and execution-session snapshots;
            # stage verified original images before committing launch intent.
            with self.handoff.launch(claim, self.registry) as payload:
                if self.client is None:
                    self.client = CodexClient(self.config.codex)
                denial = self.client.preflight_engineering(payload.prompt,
                    authorization_text=payload.original_text, session_ctx=payload.session_ctx,
                    file_paths=payload.file_paths)
                if denial:
                    raise _PreflightFailed(denial)
                if self._stopping():
                    self.store.shutdown(claim)
                    return self._project(job_id)
                claim = self.store.mark_launch_intent(claim)
                if self._stopping():
                    return self._uncertain(claim, "shutdown_after_launch_intent")

                def on_spawn(pid, started):
                    nonlocal claim
                    claim = self.store.observe_process(claim, pid, started)

                def on_thread(native):
                    nonlocal claim
                    claim = self.store.observe_native(claim, native, self.registry)

                result = self.client.execute_engineering(payload.prompt,
                    authorization_text=payload.original_text, sender_name=payload.sender_name,
                    file_paths=list(payload.file_paths), session_ctx=payload.session_ctx,
                    observer=CodexObserver(on_spawn=on_spawn, on_thread=on_thread, control=self.control))
                current = self.store.get(job_id)
                if current["status"] == "needs_reconciliation":
                    return self._project(job_id)
                if not isinstance(result, EngineeringCodexResult) or result.protocol_terminal not in {"completed", "failed"}:
                    return self._uncertain(claim, "codex_terminal_missing")
                if result.success != (result.protocol_terminal == "completed"):
                    return self._uncertain(claim, "codex_terminal_conflict")
                if (not current["process_pid"] or not current["process_started"]
                        or (result.process_pid and result.process_pid != current["process_pid"])
                        or (result.process_started and result.process_started != current["process_started"])):
                    return self._uncertain(claim, "codex_process_unobserved")
                observed = current["native_session_id_observed"]
                if ((result.success and not observed) or result.native_session_id != observed):
                    return self._uncertain(claim, "codex_thread_unobserved")
                self.store.complete(claim, result)
            return self._project(job_id)
        except Exception:
            # Intent may have committed even if the writing call raised.
            # Reload authority before deciding whether anything was launched.
            current = self.store.get(job_id)
            if current["status"] in TERMINAL_STATUSES:
                return self._project(job_id)
            if current["launch_intent_at"] is not None:
                return self._uncertain(claim, "shutdown_without_terminal" if self._stopping() else "codex_execution_unknown")
            if self._stopping():
                self.store.shutdown(claim)
                return self._project(job_id)
            self.store.complete(claim, AgentResult(False,
                error="工程交接或启动前检查未通过，未启动 Codex；请核对目标、权限和附件。"))
            return self._project(job_id)
