import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
import yaml
from fastapi.testclient import TestClient

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.config_loader import load_config
from im_bridge.deepseek_provider import FLASH, PRO
from im_bridge.desktop_server import create_app
from im_bridge.process_control import owned_feishu_bus, release_feishu_bus


def until(read, condition, timeout=7):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = read()
        if condition(value):
            return value
        time.sleep(.04)
    raise AssertionError(f"Timed out: {value!r}")


class ManagedDesktopTests(unittest.TestCase):
    def test_new_deepseek_key_supersedes_inflight_model_check(self):
        del self.config["agent"]  # The standard Codex CLI profile starts the DeepSeek service by default.
        started, release = threading.Event(), threading.Event()
        checked = []

        def models(_url, *, headers, **kwargs):
            key = headers["Authorization"]
            checked.append(key)
            if key == "Bearer first-test-key":
                started.set()
                if not release.wait(5):
                    raise AssertionError("first model check did not finish")
                return httpx.Response(200, json={"data": [{"id": FLASH}, {"id": PRO}]})
            return httpx.Response(401)

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}), patch("im_bridge.deepseek_provider.httpx.get", side_effect=models), self.app() as client:
            def loop_status():
                return next(row for row in client.get("/bridge").json()["services"] if row["id"] == "loop")

            until(loop_status, lambda row: row["state"] == "failed")
            key_path = "/desktop-agents/deepseek-key"
            try:
                self.assertEqual(client.put(key_path, json={"key": "first-test-key"}).json(), {"saved": True})
                self.assertTrue(started.wait(3))
                self.assertEqual(client.put(key_path, json={"key": "second-test-key"}).json(), {"saved": True})
            finally:
                release.set()
            until(loop_status, lambda row: row["state"] == "failed" and "401" in row["detail"])
            self.assertEqual(checked, ["Bearer first-test-key", "Bearer second-test-key"])

    def setUp(self):
        isolate_keychain(self)
        tmp = tempfile.TemporaryDirectory(prefix="sam managed ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = self.root / "desktop.yml"
        self.config = {"dingtalk": {"enabled": False}, "feishu": {"enabled": False}, "agent": {"loop_enabled": False},
                       "session": {"db_path": str(self.root / "session.db")}, "desktop": {}}

    def app(self):
        self.file.write_text(yaml.safe_dump(self.config))
        app = create_app(load_config(self.file), self.file, self.root, "test",
                         desktop_agent_routing=True, manage_services=True)
        return TestClient(app, headers={"X-Desktop-Token": "test"})

    def test_helper_conflict_retry_identity_and_cleanup(self):
        helper = self.root / "worker.py"
        helper.write_text(
            "import json, os, socket, sys, time\nfrom pathlib import Path\n"
            "with os.fdopen(int(os.environ['CYBERSAM_READY_FD']), 'w') as ready:\n"
            " assert len(os.environ['TEST_SAM_TOKEN']) >= 24\n"
            " assert 'HARNESS_DESKTOP_TOKEN' not in os.environ\n"
            " sock = socket.socket()\n"
            " try: sock.bind(('127.0.0.1', int(sys.argv[1])))\n"
            " except OSError:\n  print(json.dumps({'error': '端口已被占用'}), file=ready)\n  sys.exit(1)\n"
            " sock.listen()\n Path(sys.argv[2]).write_text(str(os.getpid()))\n"
            " print(json.dumps({'ready': True}), file=ready)\n"
            "time.sleep(60)\n")
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            def spec(name, port):
                return {"name": name, "command": [sys.executable, str(helper), str(port), name]}
            self.config["desktop"] = {"service_token_env": "TEST_SAM_TOKEN", "local_services": [
                spec("healthy", 0), spec("busy", port), {**spec("opt-out", 0), "when_file_exists": "off"}]}
            with self.app() as client:
                fetch = lambda: {r["name"]: r for r in client.get("/bridge").json()["services"]}
                rows = until(fetch, lambda r: r["busy"]["state"] == "failed")
                self.assertEqual(set(rows), {"healthy", "busy"})
                self.assertEqual(rows["healthy"]["state"], "ready")
                self.assertIn("端口已被占用", rows["busy"]["detail"])
                healthy = int((self.root / "healthy").read_text())
                occupied.close()
                for _ in range(2):
                    self.assertEqual(client.post("/services/retry").status_code, 200)
                until(fetch, lambda r: r["busy"]["state"] == "ready")
                self.assertEqual(healthy, int((self.root / "healthy").read_text()))
                busy = int((self.root / "busy").read_text())
        for pid in (busy, healthy):
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_receiver_is_owned_and_subscriptions_checked(self):
        package = self.root / "im_bridge"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "__main__.py").write_text(
            "import json, os, subprocess, sys, time\nfrom pathlib import Path\n"
            "assert '--feishu-only' in sys.argv and '--no-api' in sys.argv\n"
            "pid = os.getpid()\n"
            "started = subprocess.check_output(['ps','-p',str(pid),'-o','lstart='], text=True).strip()\n"
            "path = Path('data/channel-status.json')\npath.parent.mkdir(exist_ok=True)\n"
            "path.write_text(json.dumps(dict(pid=pid, started=started, updated_at=time.time(),"
            " channels=[dict(platform='feishu', state='online')])))\ntime.sleep(60)\n")
        self.config["desktop"]["independent_feishu_config"] = "receiver.yml"
        (self.root / "receiver.yml").write_text("dingtalk: {enabled: false}\nfeishu: {enabled: true, cli_path: ./fake-cli}\n")
        with self.app() as client:
            data = until(lambda: client.get("/bridge").json(),
                         lambda row: row["services"][0]["state"] == "ready")
            self.assertEqual(data["state"], "managed")
            pid = data["pid"]
            self.assertEqual(client.post("/bridge/stop").json()["services"][0]["state"], "stopped")
            self.assertEqual(client.post("/bridge/start").status_code, 200)
            new = until(lambda: client.get("/bridge").json(), lambda row: row["services"][0]["state"] == "ready")
            self.assertNotEqual(new["pid"], pid)
        with self.assertRaises(ProcessLookupError):
            os.kill(new["pid"], 0)

    def test_quit_while_child_initializes(self):
        self.config["desktop"]["local_services"] = [{"name": "slow", "command": [sys.executable, "-c",
            "import os,time;from pathlib import Path;Path('pid').write_text(str(os.getpid()));time.sleep(60)"]}]
        with self.app():
            pidfile = self.root / "pid"
            until(pidfile.is_file, bool)
            pid = int(pidfile.read_text())
            start = time.monotonic()
        self.assertLess(time.monotonic() - start, 4)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_quit_can_signal_each_owned_child_when_darwin_rejects_group_signal(self):
        self.config["desktop"]["local_services"] = [
            {"name": name, "command": [sys.executable, "-c",
             "import json,os,sys,time;from pathlib import Path;"
             "Path(sys.argv[1]).write_text(str(os.getpid()));"
             "os.write(int(os.environ['CYBERSAM_READY_FD']),b'{\"ready\":true}\\n');time.sleep(60)", name]}
            for name in ("first", "second")]
        with patch("im_bridge.desktop_services.os.killpg", side_effect=PermissionError):
            with self.app() as client:
                until(lambda: client.get("/bridge").json()["services"],
                      lambda rows: all(row["state"] == "ready" for row in rows))
        for name in ("first", "second"):
            with self.assertRaises(ProcessLookupError):
                os.kill(int((self.root / name).read_text()), 0)

    def test_invalid_profile_returns_specific_private_handshake(self):
        self.file.write_text("desktop: [invalid\n")
        ready = self.root / "ready.json"
        result = subprocess.run([sys.executable, "-m", "im_bridge.desktop_server", "--workspace", str(self.root),
                                 "--config", str(self.file), "--ready-file", str(ready), "--manage-services"],
                                capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(ready.exists())
        self.assertIn("YAML", json.loads((self.root / "startup-error.json").read_text())["detail"])

    def test_missing_python_dependencies_are_reported_before_server_import(self):
        ready = self.root / "ready.json"
        result = subprocess.run([sys.executable, "-S", "-m", "im_bridge.desktop_server",
                                 "--ready-file", str(ready)], capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        failure = self.root / "startup-error.json"
        self.assertIn("依赖", json.loads(failure.read_text())["detail"])
        self.assertEqual(failure.stat().st_mode & 0o777, 0o600)

    def test_release_only_event_bus_started_by_owned_subscriber_and_now_idle(self):
        cmd = ["example-lark", "--profile", "test"]
        bus = {"app_id": "cli_example", "pid": 301, "consumers": [{"pid": 104}], "active_consumers": 1}
        with patch("im_bridge.process_control.current_feishu_bus", return_value=bus), \
             patch("im_bridge.process_control.subprocess.check_output", return_value=b"104"), \
             patch("im_bridge.process_control.os.getpgid", return_value=100), \
             patch("im_bridge.process_control.subprocess.run") as run:
            self.assertIsNone(owned_feishu_bus(cmd, 200))
            identity = owned_feishu_bus(cmd, 100)
            self.assertEqual(identity, ("cli_example", 301))
            release_feishu_bus(cmd, identity)
            run.assert_not_called()
            del bus["active_consumers"]
            del bus["consumers"]
            release_feishu_bus(cmd, ("cli_example", 305))
            run.assert_not_called()
            release_feishu_bus(cmd, identity)
            self.assertEqual(run.call_args.args[0], [*cmd, "event", "stop", "--app-id", "cli_example", "--json"])
