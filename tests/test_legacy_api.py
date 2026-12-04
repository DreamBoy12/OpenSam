"""Exercise legacy API requests without an IM account or receiver."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from im_bridge import api_server as api
from im_bridge.config_loader import load_config
from im_bridge.sender import SendResult


class LegacyAPITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "custom.yaml"
        self.path.write_text("other:\n  allow_self_messages: false\ndingtalk:\n  enabled: false # keep\n")
        self.cfg = load_config(str(self.path))
        self.cfg.api.api_key = "synthetic"
        api.init_app(self.cfg)
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)
        self.auth = {"X-API-Key": "synthetic"}

    def test_management_endpoints_deny_before_side_effects(self):
        before = self.path.read_bytes()
        for header in ({}, {"X-API-Key":"wrong"}):
            with patch("im_bridge.api_control.subprocess.Popen") as launch:
                for method, path in (("GET", "/bridge/status"), ("POST", "/bridge/start"),
                                     ("POST", "/bridge/stop"), ("GET", "/bridge/logs"),
                                     ("GET", "/config/self-reply"), ("POST", "/config/self-reply")):
                    response = self.client.request(method, "/api"+path, headers=header, json={"value":True})
                    self.assertEqual(response.status_code, 401, path)
                launch.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.client.get("/api/health").status_code, 200)

    def test_custom_config_boolean_and_concurrent_start(self):
        url = "/api/config/self-reply"
        self.assertEqual(self.client.post(url, json={"value":"false"}, headers=self.auth).status_code, 422)
        self.assertTrue(self.client.post(url, json={"value":True}, headers=self.auth).json()["success"])
        self.assertIn("other:\n  allow_self_messages: false", self.path.read_text())
        self.assertIn("# keep", self.path.read_text())
        self.assertTrue(load_config(str(self.path)).dingtalk.allow_self_messages)
        proc = Mock(pid=123)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("test", 2), 0]
        with patch("im_bridge.api_control.subprocess.Popen", return_value=proc) as launch:
            with ThreadPoolExecutor(2) as pool:
                result = list(pool.map(lambda _: self.client.post("/api/bridge/start", headers=self.auth).json(), range(2)))
            self.assertEqual(sum(r["success"] for r in result), 1)
            self.assertIn(str(self.path.resolve()), launch.call_args.args[0])
            self.assertEqual(launch.call_count, 1)
            self.assertTrue(self.client.post("/api/bridge/stop", headers=self.auth).json()["success"])
            proc.terminate.assert_called_once()

    def test_loopback_compatibility_and_unsafe_binding(self):
        self.cfg.api.api_key = ""
        self.assertEqual(self.client.get("/api/bridge/status").status_code, 200)
        self.cfg.api.host = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "non-loopback"):
            api.init_app(self.cfg)

    def test_limits_and_partial_batch(self):
        self.assertEqual(self.client.post("/api/send/batch", headers=self.auth, json={"items":[{}]*33}).status_code, 413)
        sender = Mock()
        sender.send.side_effect = [SendResult(True, "ok"), SendResult(False, "error")]
        with patch.object(api, "_sender", sender):
            result = self.client.post("/api/send/batch", headers=self.auth,
                json={"items":[{"target":"one"},{"target":"two"}]}).json()["results"]
            self.assertEqual([item["success"] for item in result], [True,False])
        self.assertEqual(self.client.get("/api/bridge/logs?lines=0", headers=self.auth).status_code, 422)
        with patch("im_bridge.api_guard.MAX_UPLOAD_BYTES", 16):
            response = self.client.post("/api/send", headers=self.auth, content=b"x"*70000)
        self.assertEqual(response.status_code, 413)

    def test_slow_send_does_not_block_health(self):
        entered, release = threading.Event(), threading.Event()
        def slow(**kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError("health request did not run concurrently")
            return SendResult(True, "ok")
        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
                send = asyncio.create_task(client.post("/api/send/json", json={"text":"synthetic"}, headers=self.auth))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    self.assertEqual((await asyncio.wait_for(client.get("/api/health"), 1)).status_code, 200)
                finally:
                    release.set()
                    self.assertEqual((await send).status_code, 200)
        with patch.object(api._sender, "send", side_effect=slow):
            asyncio.run(exercise())
