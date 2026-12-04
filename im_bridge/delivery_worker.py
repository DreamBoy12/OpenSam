"""One delivery iteration; lifecycle owns the worker thread and shutdown."""
from __future__ import annotations

import threading

from .delivery_outbox import DeliveryError, OutboxStore
from .delivery_sender import DeliveryOutcome, EngineeringResultSender
from .desktop_store import DesktopStore


class DeliveryWorker:
    def __init__(self, config, *, router=None, store=None, sender=None):
        self.config = config
        self.store = store or OutboxStore(config)
        desktop = getattr(router, "desktop_store", None) or DesktopStore(config)
        self.sender = sender or EngineeringResultSender(config, allows=desktop.allows)
        self.stopped = threading.Event()
        self.running = threading.Lock()
        self.pending_finish = None

    def _finish(self, claim, outcome, invoked):
        # If SQLite is temporarily unavailable after a network write, retry only
        # the local commit on the next iteration. Never call the sender again.
        self.pending_finish = (claim, outcome, invoked)
        try:
            self.store.finish(claim, outcome)
        except DeliveryError:
            outcome = DeliveryOutcome("unknown" if invoked else "failed", "delivery_receipt_invalid",
                                      definitely_not_sent=not invoked)
            self.pending_finish = (claim, outcome, invoked)
            self.store.finish(claim, outcome)
        self.pending_finish = None

    def stop(self):
        self.stopped.set()
        self.sender.stop()

    def run_once(self):
        if self.stopped.is_set() or not self.running.acquire(blocking=False):
            return False
        try:
            if self.pending_finish is not None:
                self._finish(*self.pending_finish)
                return True
            self.store.recover()
            claim = self.store.claim()
            if claim is None:
                return False
            invoked = False
            def before_invoke():
                nonlocal invoked
                if self.stopped.is_set():
                    raise DeliveryError("送达已停止。")
                self.store.mark_invoked(claim)
                invoked = True
            try:
                source = self.store.source(claim)
                outcome = self.sender.send(claim, source, before_invoke=before_invoke)
            except Exception:
                outcome = DeliveryOutcome("unknown" if invoked else "failed", "delivery_validation_failed",
                                          definitely_not_sent=not invoked)
            self._finish(claim, outcome, invoked)
            return True
        finally:
            self.running.release()


def build_delivery_worker(config, router):
    return DeliveryWorker(config, router=router)
