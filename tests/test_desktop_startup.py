import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from im_bridge.config_loader import load_config
from im_bridge.desktop_server import bind_desktop_socket, create_app
from im_bridge.process_control import discover_receivers, stop_verified


class DesktopStartupTests(unittest.TestCase):
    def test_separate_receiver_uses_own_profile_and_outlives_desktop(self):
        with tempfile.TemporaryDirectory(prefix="sam receiver ") as directory:
            root = Path(directory)
            profiles = root / "profiles"
            profiles.mkdir()
            desktop = profiles / "desktop.yaml"
            desktop.write_text("dingtalk: {enabled: false}\nfeishu: {enabled: false}\n"
                               "desktop: {independent_feishu_config: receiver.yaml}\n"
                               f"session: {{db_path: '{root / 'sessions.db'}'}}\n")
            receiver = profiles / "receiver.yaml"
            package = root / "im_bridge"
            package.mkdir()
            (package / "__init__.py").touch()
            (package / "__main__.py").write_text(
                "import json, sys, time\nfrom pathlib import Path\n"
                "Path('args.json').write_text(json.dumps(sys.argv[1:]))\ntime.sleep(60)\n")
            config = load_config(desktop)
            app = create_app(config, desktop, root, "test", desktop_agent_routing=True)
            try:
                with TestClient(app, headers={"X-Desktop-Token": "test"}) as client:
                    self.assertEqual(client.post("/bridge/start").status_code, 422)
                    receiver.write_text("dingtalk: {enabled: true}\nfeishu: {enabled: false}\n")
                    self.assertIn("未启用飞书", client.post("/bridge/start").json()["detail"])
                    self.assertFalse((root / "args.json").exists())
                    receiver.write_text("dingtalk: {enabled: false}\n"
                                        "feishu: {enabled: false, comments: {enabled: true}}\n")
                    with patch("im_bridge.desktop_server.require_safe_sqlite"):
                        response = client.post("/bridge/start")
                    self.assertEqual(response.status_code, 200, response.text)
                    status = response.json()
                    self.assertEqual(status["state"], "external")
                    self.assertEqual(len(status["external"]), 1)
                    self.assertEqual(status["external"][0]["mode"], "飞书")
                    self.assertEqual(json.loads((root / "args.json").read_text()),
                                     ["--config", str(receiver.resolve()), "--no-api", "--feishu-only"])
                    self.assertEqual(client.post("/bridge/start").status_code, 409)
                rows = discover_receivers(root)
                self.assertEqual([r["pid"] for r in rows], [status["external"][0]["pid"]])
            finally:
                stop_verified(root, discover_receivers(root))

    def test_free_port_is_preserved_and_bound_to_loopback(self):
        with bind_desktop_socket(0) as sock:
            host, port = sock.getsockname()
            self.assertEqual(host, '127.0.0.1')
            with socket.socket() as competing:
                with self.assertRaises(OSError): competing.bind((host, port))

    def test_occupied_port_falls_back_without_disturbing_owner(self):
        with socket.socket() as owner:
            owner.bind(('127.0.0.1', 0)); owner.listen()
            preferred = owner.getsockname()[1]
            with bind_desktop_socket(preferred) as sock:
                self.assertNotEqual(preferred, sock.getsockname()[1])
                self.assertEqual(owner.getsockname()[1], preferred)

    def test_real_server_handshake_and_authenticated_connection(self):
        with tempfile.TemporaryDirectory() as directory, socket.socket() as owner:
            root = Path(directory)
            config = root / 'config.yaml'
            config.write_text('dingtalk:\n  enabled: false\nfeishu:\n  enabled: false\nsession:\n  enabled: true\n  db_path: "' + str(root / 'sessions.db') + '"\n')
            ready = root / 'ready.json'
            owner.bind(('127.0.0.1', 0)); owner.listen()
            preferred = owner.getsockname()[1]
            env = dict(os.environ, HARNESS_DESKTOP_TOKEN='startup-test-token')
            env.pop('HARNESS_DESKTOP_PARENT', None)
            process = subprocess.Popen([sys.executable, '-m', 'im_bridge.desktop_server',
                '--workspace', directory, '--config', str(config), '--port', str(preferred),
                '--ready-file', str(ready)], cwd=Path(__file__).resolve().parent.parent,
                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                result = None
                with httpx.Client(timeout=1, trust_env=False) as client:
                    for _ in range(100):
                        self.assertIsNone(process.poll(), 'control server exited')
                        if ready.exists():
                            endpoint = json.loads(ready.read_text())
                            self.assertEqual(endpoint['pid'], process.pid)
                            self.assertNotEqual(endpoint['port'], preferred)
                            url = f'http://127.0.0.1:{endpoint["port"]}/health'
                            try:
                                result = client.get(url, headers={'X-Desktop-Token': 'startup-test-token'})
                                if result.status_code == 200: break
                            except httpx.TransportError: pass
                        time.sleep(.05)
                    self.assertIsNotNone(result)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()['version'], '1.3.0')
                    self.assertEqual(client.get(url).status_code, 401)
                    self.assertEqual(ready.stat().st_mode & 0o777, 0o600)
            finally:
                process.terminate()
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait()
            self.assertFalse(ready.exists())
