"""Bounded desktop-only admission pump; persisted turns are the queue authority."""
import logging
import threading

from .message_router import IncomingMessage
from .reception_dispatcher import ReceptionBusy


logger = logging.getLogger(__name__)


class DesktopTurnAdmission:
    def __init__(self, read_model, get_router, *, interval=1):
        self.read_model, self.get_router, self.interval = read_model, get_router, interval
        self._stop, self._wake = threading.Event(), threading.Event()
        self._thread = None
        self._scan_lock = threading.Lock()

    def wake(self):
        self._wake.set()

    def start(self):
        if self._stop.is_set(): raise RuntimeError('Stopped desktop admission cannot restart')
        if self._thread is not None: return self
        self._thread = threading.Thread(target=self._loop, name='desktop-turn-admission', daemon=True)
        self._thread.start(); self.wake()
        return self

    def stop(self, timeout=2):
        self._stop.set(); self.wake()
        if self._thread is not None and self._thread is not threading.current_thread() and self._thread.ident is not None:
            self._thread.join(timeout=timeout)
        return self._thread is None or not self._thread.is_alive()

    def schedule(self, cid):
        if self._stop.is_set(): raise ReceptionBusy('桌面接待正在停止。')
        model = self.read_model()
        with model.snapshot(cid) as db:
            if not model._has_table(db, 'agent_turns'): return False
            row = db.execute("""SELECT * FROM agent_turns WHERE conversation_id=?
                AND status IN ('accepted','interpreting','needs_reconciliation') ORDER BY created_at,rowid LIMIT 1""", (cid,)).fetchone()
            if row is None or row['status'] != 'accepted': return False
            conversation = db.execute('SELECT session_id FROM conversations WHERE id=?', (cid,)).fetchone()
        source = model.reception.message(row['turn_id'], cid)
        if not source or source.get('platform') != 'desktop': return False
        message, target = IncomingMessage(**source), conversation['session_id']
        router = self.get_router()
        def process():
            try:
                return router.process(message, target_session_id=target)
            finally:
                self.wake()
        future = router.dispatcher.submit_if_idle(cid, process)
        if future is not None:
            future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return future is not None

    def run_once(self):
        if self._stop.is_set() or not self._scan_lock.acquire(blocking=False): return 0
        try:
            model = self.read_model()
            with model.snapshot() as db:
                if not model._has_table(db, 'agent_turns'): return 0
                rows = db.execute("""SELECT t.conversation_id FROM agent_turns t
                    WHERE t.status='accepted' AND json_extract(t.source_metadata_json,'$.platform')='desktop'
                    AND NOT EXISTS(SELECT 1 FROM agent_turns earlier WHERE earlier.conversation_id=t.conversation_id
                      AND earlier.status IN ('accepted','interpreting','needs_reconciliation')
                      AND (earlier.created_at<t.created_at OR (earlier.created_at=t.created_at AND earlier.rowid<t.rowid)))
                    ORDER BY t.created_at,t.rowid LIMIT 64""").fetchall()
            count = 0
            for row in rows:
                if self._stop.is_set(): break
                try: count += bool(self.schedule(row['conversation_id']))
                except ReceptionBusy: break
            return count
        finally:
            self._scan_lock.release()

    def _loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try: self.run_once()
            except Exception: logger.warning('Desktop admission scan remains pending')
            self._wake.wait(self.interval)
