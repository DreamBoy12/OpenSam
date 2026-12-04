"""Shared-connection reads wait for short write transactions, never for models."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from im_bridge.session_registry import SessionRegistry


class RegistryConcurrencyTests(unittest.TestCase):
    def test_legacy_registration_and_engineering_connection_allocate_distinct_short_codes(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SessionRegistry(str(Path(root) / "registry.db"))
            worker = SessionRegistry(registry.db_path)
            self.addCleanup(registry.close)
            self.addCleanup(worker.close)
            registry.register_project("project", "合成项目", root)
            target = registry.register_session("project", "target", "codex", "", root)
            allocated, release, worker_started = threading.Event(), threading.Event(), threading.Event()
            allocate = registry._next_short_code

            def paused_allocation():
                code = allocate()
                allocated.set()
                if not release.wait(5):
                    raise RuntimeError("test release missing")
                return code

            def create_engineering():
                worker_started.set()
                return worker.ensure_engineering_session("turn", "cid", target.session_id, "actor")

            with patch.object(registry, "_next_short_code", paused_allocation):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    creating = pool.submit(registry.register_session, "project", "other", "codex", "", root)
                    try:
                        self.assertTrue(allocated.wait(2))
                        engineering = pool.submit(create_engineering)
                        self.assertTrue(worker_started.wait(2))
                        # The other connection cannot consume the chosen short
                        # code before the legacy registration commits.
                        with self.assertRaises(TimeoutError):
                            engineering.result(timeout=.05)
                    finally:
                        release.set()
                    created = creating.result(timeout=2)
                    projected = engineering.result(timeout=2)
            self.assertEqual({created.short_code, projected.short_code}, {"S02", "S03"})
            self.assertEqual(len(worker.list_sessions()), 3)
            self.assertFalse(registry._conn.in_transaction)

    def test_failed_legacy_registration_rolls_back_session_and_releases_write_transaction(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SessionRegistry(str(Path(root) / "registry.db"))
            worker = SessionRegistry(registry.db_path)
            self.addCleanup(registry.close)
            self.addCleanup(worker.close)
            registry.register_project("project", "合成项目", root)
            registry._conn.execute("""CREATE TEMP TRIGGER reject_connection BEFORE INSERT ON session_connections
                BEGIN SELECT RAISE(ABORT, 'synthetic connection failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic connection failure"):
                registry.register_session("project", "device", "codex", "native", root)
            self.assertFalse(registry._conn.in_transaction)
            self.assertEqual(registry.list_sessions(), [])
            # A different connection must be able to write immediately after
            # the first failed between its two inserts.
            worker._conn.execute("PRAGMA busy_timeout=100")
            created = worker.register_session("project", "worker", "codex", "native", root)
            self.assertEqual(registry.get_session(created.session_id), created)

    def test_same_millisecond_native_sessions_have_distinct_stable_ids(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SessionRegistry(str(Path(root) / "registry.db"))
            self.addCleanup(registry.close)
            registry.register_project("project", "合成项目", root)
            with patch.object(registry, "_now", return_value=1234567.125):
                first = registry.register_session("project", "same-device", "codex", "native-a", root)
                second = registry.register_session("project", "same-device", "codex", "native-b", root)
                replay = registry.register_session("project", "same-device", "codex", "native-a", root)
            self.assertNotEqual(first.session_id, second.session_id)
            self.assertEqual(replay.session_id, first.session_id)
            self.assertEqual(len(registry.list_sessions()), 2)

    def test_reader_cannot_see_an_engineering_session_that_later_rolls_back(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SessionRegistry(str(Path(root) / "registry.db"))
            self.addCleanup(registry.close)
            registry.register_project("project", "合成项目", root)
            target = registry.register_session("project", "device", "codex", "", root)
            inserted, release, read_started = threading.Event(), threading.Event(), threading.Event()
            original = registry._conn

            class PausedConnection:
                def __enter__(self):
                    original.__enter__()
                    return self
                def __exit__(self, *args):
                    return original.__exit__(*args)
                def __getattr__(self, name):
                    return getattr(original, name)
                def execute(self, sql, *args):
                    if "INSERT INTO engineering_session_bindings" in sql:
                        raise RuntimeError("synthetic rollback")
                    result = original.execute(sql, *args)
                    if "INSERT INTO sessions" in sql:
                        inserted.set()
                        if not release.wait(5):
                            raise RuntimeError("test release missing")
                    return result

            registry._conn = PausedConnection()
            session_id = "engses_" + hashlib.sha256(b"cid\0turn").hexdigest()[:32]
            def read():
                read_started.set()
                return registry.get_session(session_id), registry.list_sessions()
            with ThreadPoolExecutor(max_workers=2) as pool:
                writer = pool.submit(registry.ensure_engineering_session, "turn", "cid", target.session_id, "actor")
                try:
                    self.assertTrue(inserted.wait(2))
                    reader = pool.submit(read)
                    self.assertTrue(read_started.wait(2))
                    # Before the fix, this returned the uncommitted session.
                    with self.assertRaises(TimeoutError):
                        reader.result(timeout=.05)
                finally:
                    release.set()
                with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
                    writer.result(timeout=2)
                session, sessions = reader.result(timeout=2)
            self.assertIsNone(session)
            self.assertEqual([s.session_id for s in sessions], [target.session_id])

    def test_nested_read_helpers_remain_reentrant_and_legacy_writes_work(self):
        with tempfile.TemporaryDirectory() as root:
            registry = SessionRegistry(str(Path(root) / "registry.db"))
            self.addCleanup(registry.close)
            registry.register_project("project", "合成项目", root)
            target = registry.register_session("project", "device", "codex", "", root)
            with ThreadPoolExecutor(max_workers=2) as pool:
                future = pool.submit(registry.get_effective_connection_state, target.session_id, 90)
                self.assertIn(future.result(2), {"unknown", "online", "offline"})
                task = pool.submit(registry.create_task, target.session_id).result(2)
                self.assertEqual(pool.submit(registry.get_active_task_for_session, target.session_id).result(2).task_id, task.task_id)
            registry.set_user_binding("desktop", "bot", "chat", "actor", target.session_id)
            self.assertEqual(registry.get_user_binding("desktop", "bot", "chat", "actor"), target.session_id)
