import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from im_bridge.process_control import ReceiverLock, discover_receivers, stop_verified
from im_bridge.desktop_server import BridgeProcess


class ProcessControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='harness process test ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        package = self.root / 'im_bridge'
        package.mkdir()
        (package / '__init__.py').write_text('')
        (package / '__main__.py').write_text('import time; time.sleep(60)')
        self.child = subprocess.Popen([sys.executable, '-m', 'im_bridge', '--dingtalk-only'], cwd=self.root)
        self.addCleanup(self.cleanup)
        time.sleep(.08)

    def cleanup(self):
        if self.child.poll() is None: self.child.terminate()
        self.child.wait(timeout=5)

    def test_real_discovery_scope_external_status_and_explicit_stop(self):
        rows = discover_receivers(self.root)
        self.assertEqual([p['pid'] for p in rows], [self.child.pid])
        self.assertEqual(discover_receivers(self.root / 'other'), [])
        manager = BridgeProcess(self.root / 'config.yaml', self.root)
        self.assertEqual(manager.status()['state'], 'external')
        with self.assertRaises(Exception) as error: manager.start()
        self.assertEqual(error.exception.status_code, 409)
        manager.stop()  # shutdown never implicitly stops external receivers
        self.assertIsNone(self.child.poll())
        stop_verified(self.root, rows)
        self.child.wait(timeout=5)
        self.assertEqual(manager.status()['state'], 'stopped')

    def test_reused_identity_never_signals(self):
        rows = discover_receivers(self.root)
        rows[0]['fingerprint'] = 'x' * 64
        with patch('im_bridge.process_control.os.kill') as kill:
            with self.assertRaises(ValueError): stop_verified(self.root, rows)
            kill.assert_not_called()

    def test_singleton_lock_releases_and_other_workspace_is_independent(self):
        lock = ReceiverLock(self.root)
        try:
            with self.assertRaises(RuntimeError): ReceiverLock(self.root)
            other = ReceiverLock(self.root / 'other'); other.close()
        finally: lock.close()
        new = ReceiverLock(self.root); new.close()

    def test_shell_command_mention_is_not_receiver(self):
        with patch('im_bridge.process_control.subprocess.run') as run:
            from unittest.mock import Mock
            run.return_value = Mock(stdout=f'998 {os.getuid()} Sat Sep 26 10:00:00 2026 /bin/zsh /bin/zsh -c python -m im_bridge')
            self.assertEqual(discover_receivers(self.root), [])

    def test_python_command_mention_is_not_receiver(self):
        from unittest.mock import Mock
        listing = f'998 {os.getuid()} Sat Sep 26 10:00:00 2026 /usr/bin/python /usr/bin/python -c "print(\" -m im_bridge\")"'
        with patch('im_bridge.process_control.subprocess.run', side_effect=[Mock(stdout=listing), Mock(stdout='/usr/bin/python'), Mock(stdout='/usr/bin/python -c "-m im_bridge"')]):
            self.assertEqual(discover_receivers(self.root), [])
