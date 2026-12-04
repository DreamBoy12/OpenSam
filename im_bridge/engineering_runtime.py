"""Managed P5 engineering and delivery workers shared by desktop and Bridge.

Each process competes through the same business database. Reception uses its own
dispatcher and conversation locks; this runtime never owns a reception model.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import logging
import threading
import time

from .engineering_runner import EngineeringRunner, EngineeringRunnerBusy
from .engineering_store import EngineeringStore, EngineeringStoreError
from .reception_checkpoint import owner_is_dead
from .session_registry import SessionRegistry


logger = logging.getLogger(__name__)


class P5Runtime:
    def __init__(self, config, router, *, store=None, runner_factory=EngineeringRunner,
                 policy_factory=None, outbox_worker=None, poll_interval=1,
                 recover_desktop_pending=False):
        from .sqlite_runtime import require_safe_sqlite
        require_safe_sqlite()
        if not isinstance(poll_interval, (int, float)) or not 0 < poll_interval <= 30:
            raise ValueError("Invalid runtime polling interval")
        self.config, self.router = config, router
        self.store = store or EngineeringStore(config)
        self.runner_factory = runner_factory
        self.policy_factory = policy_factory
        self.outbox_worker = outbox_worker
        self.poll_interval = poll_interval
        self.recover_desktop_pending = recover_desktop_pending
        self._stopping = threading.Event()
        self._engineering_wake = threading.Event()
        self._delivery_wake = threading.Event()
        self._engineering_lock = threading.Lock()
        self._delivery_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._threads = []
        self._controls = set()
        self._active_runner = None

    @property
    def stopping(self):
        return self._stopping.is_set()

    def wake(self):
        self._engineering_wake.set()
        self._delivery_wake.set()

    def _delivery(self):
        if self.outbox_worker is None:
            from .delivery_worker import build_delivery_worker
            self.outbox_worker = build_delivery_worker(self.config, self.router)
        return self.outbox_worker

    def start(self):
        with self._state_lock:
            if self.stopping:
                raise RuntimeError("A stopped runtime cannot be restarted")
            if self._threads:
                return self
            self._delivery()
            self._threads = [threading.Thread(target=self._engineering_loop,
                name="engineering-worker", daemon=True)]
            if self.outbox_worker is not False:
                self._threads.append(threading.Thread(target=self._delivery_loop,
                    name="delivery-worker", daemon=True))
            for thread in self._threads:
                thread.start()
        self.wake()
        if self.recover_desktop_pending:
            self._resume_desktop_reception()
        return self

    def _resume_desktop_reception(self):
        """One bounded startup scan; IM replies require their transport retry.

        This only schedules persisted input. The normal reception path still
        checks owner death, conversation flock and checkpoint provenance before
        it claims anything, so selection never itself transfers ownership.
        """
        from .message_router import IncomingMessage
        from .reception_dispatcher import ReceptionBusy
        dispatcher = getattr(self.router, "dispatcher", None)
        if dispatcher is None or self.stopping:
            return
        with self.store.reception.connect() as db:
            candidates = db.execute("""SELECT t.turn_id,t.conversation_id,t.status,t.owner_pid,t.owner_started
                FROM agent_turns t JOIN (
                    SELECT conversation_id,MIN(rowid) AS first_row FROM agent_turns
                    WHERE status IN ('accepted','interpreting','needs_reconciliation') GROUP BY conversation_id
                ) q ON t.rowid=q.first_row
                WHERE t.status IN ('accepted','interpreting')
                  AND json_extract(t.source_metadata_json,'$.platform')='desktop'
                ORDER BY t.rowid LIMIT 64""").fetchall()
        def enqueue(candidate):
            if self.stopping:
                return
            if candidate["status"] not in {"accepted", "interpreting"}:
                return
            if candidate["status"] != "accepted" and not owner_is_dead(candidate["owner_pid"], candidate["owner_started"]):
                return
            source = self.store.reception.message(candidate["turn_id"], candidate["conversation_id"])
            conversation = self.store.reception.desktop.conversation(candidate["conversation_id"])
            if not source or source.get("platform") != "desktop" or not conversation:
                return
            message = IncomingMessage(**source)
            target = conversation.get("session_id", "")
            turn_id, cid = candidate["turn_id"], candidate["conversation_id"]
            def resume(message=message, target=target):
                try:
                    self.router.process(message, target_session_id=target)
                except Exception:
                    logger.warning("Desktop reception recovery remains pending")
                    return
                # Keep just one queued callback per recovered conversation.
                # Only a committed turn advances the scan, so an unchanged
                # accepted/unknown owner cannot create an infinite retry loop.
                current = self.store.reception.get(turn_id, cid)
                if not current or current["status"] in {"accepted", "interpreting", "needs_reconciliation"}:
                    return
                with self.store.reception.connect() as db:
                    following = db.execute("""SELECT turn_id,conversation_id,status,owner_pid,owner_started
                        FROM agent_turns WHERE conversation_id=?
                        AND status IN ('accepted','interpreting','needs_reconciliation') ORDER BY rowid LIMIT 1""", (cid,)).fetchone()
                if following is not None:
                    enqueue(following)
            try:
                dispatcher.submit(cid, resume)
            except ReceptionBusy:
                return  # Persisted input remains available for an explicit retry.
        for candidate in candidates:
            enqueue(candidate)

    @contextmanager
    def _engineering_router(self):
        # SessionRegistry owns one connection. Give this worker its own instance
        # rather than sharing reception's connection/RLock across long operations.
        registry = SessionRegistry(self.config.session.db_path)
        worker = copy.copy(self.router)
        worker._registry = registry
        worker._attachment_store = self.store.reception.attachments
        worker.desktop_store = self.store.reception.desktop
        try:
            yield worker
        finally:
            registry.close()

    def _engineering_once(self, worker):
        if self.stopping:
            return False
        from . import engineering_service
        for finished in self.store.projection_candidates():
            if self.stopping:
                return False
            try:
                self.store.project(finished["job_id"], worker.registry)
            except Exception:
                logger.warning("Engineering result projection remains pending")
        materialize = getattr(engineering_service, "materialize_context_updates", None)
        if materialize is not None:
            materialize(worker, self.store)
        for job in self.store.candidate_jobs():
            if self.stopping:
                return False
            if job["status"] == "needs_reconciliation":
                if job["projection_revision"] != job["revision"] or job["projection_error"]:
                    try:
                        self.store.project(job["job_id"], worker.registry)
                    except EngineeringStoreError:
                        pass
                return False  # The unresolved global slot is deliberately held.
            if job["status"] in {"dispatching", "running"} and not owner_is_dead(
                    job["owner_pid"], job["owner_started"]):
                return False
            from .message_router import IncomingMessage
            source = IncomingMessage(**self.store.reception.message(job["source_turn_id"], job["conversation_id"]))
            policy = (self.policy_factory or engineering_service._policy)(worker, source)
            runner = self.runner_factory(self.config, store=self.store, registry=worker.registry,
                handoff=policy, stop_event=self._stopping)
            with self._state_lock:
                self._active_runner = runner
                self._controls.add(runner.control)
                if self.stopping:
                    runner.request_stop()
            try:
                runner.run(job["job_id"])
                self._delivery_wake.set()
                return True
            except EngineeringRunnerBusy:
                return False
            except EngineeringStoreError as error:
                if error.code in {"engineering_busy", "job_busy", "stale_job_owner"}:
                    return False
                raise
            finally:
                with self._state_lock:
                    self._active_runner = None
                    self._controls = {control for control in self._controls if control.has_live_children()}
        return False

    def _delivery_once(self):
        if self.stopping or self._delivery() is False:
            return False
        if not self._delivery_lock.acquire(blocking=False):
            return False
        try:
            return bool(self.outbox_worker.run_once())
        finally:
            self._delivery_lock.release()

    def run_once(self):
        """Drain at most one engineering job and one delivery; useful in tests."""
        if self.stopping:
            return False
        worked = False
        if self._engineering_lock.acquire(blocking=False):
            try:
                with self._engineering_router() as worker:
                    worked = self._engineering_once(worker)
            finally:
                self._engineering_lock.release()
        return self._delivery_once() or worked

    def _engineering_loop(self):
        try:
            with self._engineering_router() as worker:
                while not self.stopping:
                    self._engineering_wake.clear()
                    try:
                        with self._engineering_lock:
                            self._engineering_once(worker)
                    except Exception:
                        logger.warning("Engineering worker iteration failed; durable state retained")
                    self._engineering_wake.wait(self.poll_interval)
        except Exception:
            logger.warning("Engineering worker could not start")

    def _delivery_loop(self):
        while not self.stopping:
            self._delivery_wake.clear()
            try:
                self._delivery_once()
            except Exception:
                logger.warning("Delivery worker iteration failed; durable state retained")
            self._delivery_wake.wait(self.poll_interval)

    def stop(self, timeout=6):
        """Stop claiming, stop only owned children/transports, then bounded join."""
        self._stopping.set()
        self.wake()
        deadline = time.monotonic() + max(0, timeout)
        with self._state_lock:
            controls = tuple(self._controls)
            threads = tuple(self._threads)
        for control in controls:
            control.request_stop()
        if self.outbox_worker not in (None, False):
            stop = getattr(self.outbox_worker, "stop", None)
            if stop is not None:
                stop()
        for control in controls:
            control.stop(timeout=min(3, max(0, deadline - time.monotonic())))
        for thread in threads:
            if thread is not threading.current_thread() and thread.ident is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        with self._state_lock:
            active = self._active_runner is not None
        complete = (not any(thread.is_alive() for thread in threads)
                    and not active
                    and not any(control.has_live_children() for control in controls))
        if not complete:
            logger.warning("Runtime shutdown remains pending; unconfirmed jobs are not replayable")
        return complete
