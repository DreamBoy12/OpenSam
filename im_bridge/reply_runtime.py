"""Bridge-owned recovery of newly enrolled IM turns and their replies."""
import logging
import threading
import time

from .delivery_worker import DeliveryWorker
from .message_router import IncomingMessage
from .reception_checkpoint import owner_is_dead
from .reception_dispatcher import ReceptionBusy
from .reception_service import process_reception
from .reception_store import ReceptionStore
from .reply_outbox import ReplyOutbox
from .reply_sender import ReplySender

logger = logging.getLogger(__name__)


class ReplyWorker(DeliveryWorker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.listeners = {}

    def _finish(self, claim, outcome, invoked):
        super()._finish(claim, outcome, invoked)
        listener = self.listeners.get((claim["channel"], claim["route"]["bot_instance"]))
        if listener is None:
            return
        saved = self.store.get(claim["delivery_id"])
        if saved["error_code"] == "fallback_started" or saved["status"] == "pending":
            return
        last = saved["part_index"] + 1 == saved["part_count"]
        if saved["status"] in {"failed", "unknown"} or (last and saved["status"] == "sent"):
            try:
                listener(claim["route"], "done" if saved["status"] == "sent" else "failed")
            except Exception:
                logger.warning("IM reaction update unavailable")


class ReplyRuntime:
    def __init__(self, config, router, channels, *, sender=None):
        self.router = router
        self.reception = ReceptionStore(config, router.attachment_store)
        self.store = ReplyOutbox(config)
        self.store.channels = tuple(channels)
        self.worker = ReplyWorker(config, router=router, store=self.store,
                                  sender=sender or ReplySender(config, allows=router.desktop_store.allows))
        self.wakeup = threading.Event()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name="ordinary-replies", daemon=True)

    def start(self):
        self.thread.start()

    def wake(self):
        self.wakeup.set()

    def stop(self):
        self.stopped.set()
        self.worker.stop()
        self.wake()
        if self.thread.ident is not None:
            self.thread.join(timeout=6)

    def owns(self, message):
        cid = self.router.desktop_store.conversation_id(message)
        with self.store.connect() as db:
            return bool(db.execute("""SELECT 1 FROM reply_admissions a JOIN agent_turns t USING(turn_id)
                WHERE t.conversation_id=? AND t.client_message_id=?""", (cid, message.platform_msg_id)).fetchone())

    def recover_inputs(self):
        """The ordinary receiver can only recover explicitly enrolled inputs."""
        if self.stopped.is_set() or not self.store.channels:
            return
        marks = ",".join("?" for _ in self.store.channels)
        with self.store.connect() as db:
            rows = db.execute(f"""SELECT t.turn_id,t.conversation_id,t.status,t.owner_pid,t.owner_started
                FROM reply_admissions a JOIN agent_turns t USING(turn_id)
                WHERE t.status IN ('accepted','interpreting')
                  AND json_extract(t.source_metadata_json,'$.platform') IN ({marks})
                  AND NOT EXISTS(SELECT 1 FROM agent_turns p WHERE p.conversation_id=t.conversation_id
                      AND p.status IN ('accepted','interpreting','needs_reconciliation') AND p.rowid<t.rowid)
                ORDER BY t.rowid LIMIT 64""", self.store.channels).fetchall()
        for row in rows:
            if self.stopped.is_set():
                break
            if row["status"] == "interpreting" and not owner_is_dead(row["owner_pid"], row["owner_started"]):
                continue
            source = self.reception.message(row["turn_id"], row["conversation_id"])
            if not source:
                continue
            message = IncomingMessage(**source)
            def resume(msg=message):
                try:
                    # Reuses the conversation lock, ACL, owner and checkpoint checks.
                    process_reception(self.router, msg)
                except Exception:
                    logger.warning("IM reception recovery remains pending")
                finally:
                    self.wake()
            try:
                self.router.dispatcher.submit_if_idle(row["conversation_id"], resume)
            except ReceptionBusy:
                break

    def _run(self):
        next_scan = 0
        while not self.stopped.is_set():
            self.wakeup.clear()
            try:
                if time.monotonic() >= next_scan:
                    self.recover_inputs()
                    next_scan = time.monotonic() + 1
                if self.worker.run_once():
                    continue
            except Exception:
                logger.warning("Ordinary reply pending; durable state retained")
            self.wakeup.wait(0.5)
