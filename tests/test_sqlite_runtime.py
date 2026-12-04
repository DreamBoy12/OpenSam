"""Version checks are deterministic and never change the loaded SQLite library."""
import importlib.util
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from im_bridge.sqlite_runtime import require_safe_sqlite


class SQLiteRuntimeTests(unittest.TestCase):
    def test_unsafe_versions_and_thread_unsafe_build_are_rejected(self):
        for version, threadsafety in [((3, 43, 2), 3), ((3, 51, 0), 3),
                                      ((3, 51, 1), 3), ((3, 51, 2), 3), ((3, 51, 3), 0)]:
            with self.subTest(version=version, threadsafety=threadsafety), \
                 patch('im_bridge.sqlite_runtime.sqlite3.sqlite_version_info', version), \
                 patch('im_bridge.sqlite_runtime.sqlite3.threadsafety', threadsafety):
                with self.assertRaisesRegex(RuntimeError, 'SQLite 3.51.3'):
                    require_safe_sqlite()

    def test_safe_versions_and_thread_modes_are_accepted(self):
        for version, threadsafety in [((3, 51, 3), 1), ((3, 51, 3), 3), ((3, 53, 1), 3)]:
            with self.subTest(version=version, threadsafety=threadsafety), \
                 patch('im_bridge.sqlite_runtime.sqlite3.sqlite_version_info', version), \
                 patch('im_bridge.sqlite_runtime.sqlite3.threadsafety', threadsafety):
                require_safe_sqlite()

    def test_deep_router_fails_before_opening_desktop_store(self):
        from im_bridge.message_router import MessageRouter
        config = SimpleNamespace(agent=SimpleNamespace(type='deepagents'))
        with patch('im_bridge.sqlite_runtime.sqlite3.sqlite_version_info', (3, 51, 1)), \
             patch('im_bridge.desktop_store.DesktopStore') as store:
            with self.assertRaisesRegex(RuntimeError, 'SQLite 3.51.3'):
                MessageRouter(config)
            store.assert_not_called()

    def test_legacy_router_does_not_add_new_sqlite_requirement(self):
        from im_bridge.message_router import MessageRouter
        config = SimpleNamespace(agent=SimpleNamespace(type='codex'))
        with patch('im_bridge.sqlite_runtime.require_safe_sqlite') as gate, \
             patch('im_bridge.desktop_store.DesktopStore', side_effect=LookupError('synthetic legacy boundary')):
            with self.assertRaises(LookupError): MessageRouter(config)
            gate.assert_not_called()

    def test_deep_desktop_fails_before_opening_desktop_store(self):
        from im_bridge.desktop_server import create_app
        config = SimpleNamespace(agent=SimpleNamespace(type='deepagents'))
        with patch('im_bridge.sqlite_runtime.sqlite3.sqlite_version_info', (3, 51, 1)), \
             patch('im_bridge.desktop_server.DesktopStore') as store:
            with self.assertRaisesRegex(RuntimeError, 'SQLite 3.51.3'):
                create_app(config, 'unused', 'unused', 'synthetic-token')
            store.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec('langgraph'), 'Optional Deep Agents dependencies required')
    def test_runtime_fails_before_store_construction_or_threads(self):
        from im_bridge.engineering_runtime import P5Runtime
        with patch('im_bridge.sqlite_runtime.sqlite3.sqlite_version_info', (3, 51, 1)), \
             patch('im_bridge.engineering_runtime.EngineeringStore') as store, \
             patch('im_bridge.engineering_runtime.threading.Thread') as thread:
            with self.assertRaisesRegex(RuntimeError, 'SQLite 3.51.3'):
                P5Runtime(object(), object())
            store.assert_not_called(); thread.assert_not_called()


if __name__ == '__main__': unittest.main()
