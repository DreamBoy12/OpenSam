import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from im_bridge.agent_base import AgentResult
from im_bridge.codex_stream import MODEL_UNAVAILABLE_NOTICE
from im_bridge.config_loader import CodexConfig, Config, SessionConfig
from im_bridge.desktop_server import create_app


class DesktopAgentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(Path(temp.name) / "sessions.db")),
                             codex=CodexConfig(cli_working_dir=temp.name))
        self.http_calls = []
        calls = self.http_calls

        class Backend(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, body))
                sid = body.get("session_id") or f"http-session-{len(calls)}"
                response = json.dumps({
                    "choices": [{"message": {"content": "HTTP reply"}}],
                    "session_id": sid,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        self.client = self.app()
        self.settings_path = "/desktop-agents"
        self.cid = self.client.post("/conversations").json()["id"]
        self.messages = f"/conversations/{self.cid}/messages"

    def app(self, enabled=True):
        return TestClient(create_app(self.config, "unused", self.directory, "token",
                                     desktop_agent_routing=enabled),
                          headers={"X-Desktop-Token": "token"})

    def config_with_http(self):
        settings = self.client.get(self.settings_path).json()
        settings.pop("issues")
        settings["agents"].append({"id": "harness", "alias": "harness", "kind": "http",
                                   "name": "DeepSeek Harness", "url": self.endpoint,
                                   "model": "fixture"})
        return settings

    def send(self, key, text):
        return self.client.post(self.messages, json={"client_message_id": key, "text": text})

    @patch("im_bridge.desktop_agents.shutil.which", return_value="/test/codex")
    @patch("im_bridge.desktop_agents.CodexClient.execute", autospec=True)
    def test_settings_route_each_message_and_persist_independent_threads(self, codex, _):
        codex.return_value = AgentResult(True, text="Codex reply", native_session_id="codex-thread")
        proposed = self.config_with_http()
        proposed["agents"][0]["model"] = "codex-test-model"
        saved = self.client.put(self.settings_path, json=proposed)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIn("desktop_agent_routing", self.client.get("/capabilities").json()["features"])
        for key, text in [
            ("1", "用中文回答：先总结"),
            ("2", "这条请用 DeepSeek Harness 回复：只给三个要点"),
            ("3", "下一条继续"),
            ("4", "比较一下 DeepSeek Harness 和 Codex"),
            ("5", "@harness 继续第二条"),
            ("6", "引文中的「请用 DeepSeek Harness 回复」是什么意思"),
        ]:
            with self.subTest(key=key):
                self.assertEqual(self.send(key, text).status_code, 200)
        self.assertEqual(codex.call_count, 4)
        self.assertEqual(codex.call_args_list[0].args[0].config.cli_args, ["--model", "codex-test-model"])
        self.assertEqual(codex.call_args_list[1].kwargs["session_ctx"].native_session_id, "codex-thread")
        requests = [data["messages"] for _, data in self.http_calls]
        self.assertEqual(requests[0], [{"role": "user", "content": "只给三个要点"}])
        self.assertNotIn("session_id", self.http_calls[0][1])
        self.assertEqual(self.http_calls[1][1].get("session_id"), "http-session-1")
        self.assertEqual(requests[1][-1]["content"], "继续第二条")
        self.assertEqual([message["role"] for message in requests[1]], ["user", "assistant", "user"])
        history = self.client.get(self.messages).json()
        self.assertEqual([row["sender_name"] for row in history if row["role"] == "assistant"],
                         ["Codex", "DeepSeek Harness", "Codex", "Codex", "DeepSeek Harness", "Codex"])
        self.assertEqual(history[2]["execution"]["steps"][0]["title"], "DeepSeek Harness")
        self.assertIn("本条点名", history[2]["execution"]["steps"][0]["text"])

        settings = saved.json()
        settings.pop("issues")
        settings["default_id"] = "harness"
        self.assertEqual(self.client.put(self.settings_path, json=settings).status_code, 200)
        self.assertEqual(self.client.put(self.settings_path, json=settings).status_code, 409)
        self.assertEqual(self.app().get(self.settings_path).json()["default_id"], "harness")
        self.assertEqual(self.send("1", "用中文回答：先总结").status_code, 200)
        self.assertEqual(self.send("1", "覆盖原有输入").status_code, 409)
        self.assertEqual(self.send("7", "默认换成 HTTP").status_code, 200)
        self.assertEqual(len(self.http_calls), 3)
        self.assertEqual(self.http_calls[2][1].get("session_id"), "http-session-1")
        self.assertEqual(codex.call_count, 4)

        other_cid = self.client.post("/conversations").json()["id"]
        other_resp = self.client.post(f"/conversations/{other_cid}/messages",
                                      json={"client_message_id": "other-1", "text": "@harness 新对话首条"})
        self.assertEqual(other_resp.status_code, 200)
        self.assertNotIn("session_id", self.http_calls[3][1])
        second_resp = self.client.post(f"/conversations/{other_cid}/messages",
                                       json={"client_message_id": "other-2", "text": "@harness 新对话第二条"})
        self.assertEqual(second_resp.status_code, 200)
        self.assertEqual(self.http_calls[4][1].get("session_id"), "http-session-4")

    def test_opt_in_receipt_returns_exact_reply_on_retry(self):
        settings = self.config_with_http()
        self.assertEqual(self.client.put(self.settings_path, json=settings).status_code, 200)
        path = self.messages + "?include_reply=true"
        body = {"text": "@harness 第一条", "client_message_id": "original"}
        first = self.client.post(path, json=body).json()
        self.assertEqual(first["reply"]["message_key"], self.cid + ":original:reply")
        self.assertEqual(self.send("newer", "@harness 第二条").json(), {"saved": True})
        retry = self.client.post(path, json=body)
        self.assertEqual(retry.json(), first)
        self.assertEqual(len(self.http_calls), 2)

    def test_cli_model_failure_is_classified_without_leaking_provider_text_or_replaying(self):
        executable = Path(self.directory, "fixture-codex")
        calls = Path(self.directory, "calls")
        self.config.codex.cli_command = str(executable)
        for key, error, expected in [
            ("known", {"message": 'HTTP 400 Bad Request: {"code":"model_not_found","debug":"private-fixture"}'},
             MODEL_UNAVAILABLE_NOTICE),
            ("unknown", {"message": "private-fixture"},
             "Codex 未能完成回复，请检查连接、登录或模型配置后重试。"),
        ]:
            with self.subTest(key=key):
                event = json.dumps({"type": "error", **error})
                terminal = json.dumps({"type": "turn.failed", "error": {"message": "request failed"}})
                executable.write_text(
                    f"#!{sys.executable}\nfrom pathlib import Path\n"
                    f"with Path({str(calls)!r}).open('a') as f: f.write('x')\n"
                    f"print({event!r})\nprint({terminal!r})\n"
                )
                executable.chmod(0o700)
                received = self.client.post(self.messages + "?include_reply=true",
                                            json={"client_message_id": key, "text": "@codex 问好"})
                self.assertEqual(received.status_code, 200)
                self.assertEqual(received.json()["reply"]["status"], "failed")
                rows = self.client.get(self.messages).json()
                reply = next(row for row in rows if row["message_key"].endswith(":" + key + ":reply"))
                self.assertEqual(reply["status"], "failed")
                self.assertEqual(reply["text"], expected)
                self.assertNotIn("private-fixture", json.dumps(rows))
        self.assertEqual(calls.read_text(), "xx")

    def test_invalid_default_unavailable_and_ambiguous_requests(self):
        settings = self.config_with_http()
        settings["agents"][1]["enabled"] = False
        settings["default_id"] = "harness"
        self.assertEqual(self.client.put(self.settings_path, json=settings).status_code, 422)
        settings["default_id"] = "codex"
        self.assertEqual(self.client.put(self.settings_path, json=settings).status_code, 200)
        for text, status in [
            ("@missing 问题", 422),
            ("这条请用未知助手回复：问题", 422),
            ("@harness 问题", 409),
            ("@codex @harness 问题", 422),
            ("请用 Codex 回复：问题；请用 DeepSeek Harness 回复。", 422),
        ]:
            with self.subTest(text=text):
                reply = self.send("same", text)
                self.assertEqual(reply.status_code, status, reply.text)
        self.assertEqual(self.client.get(self.messages).json(), [])

    def test_auth_endpoint_and_legacy_app(self):
        self.assertEqual(self.client.get(self.settings_path, headers={"X-Desktop-Token": ""}).status_code, 401)
        self.assertEqual(self.app(enabled=False).get(self.settings_path).status_code, 404)
        settings = self.config_with_http()
        for url in ["http://api.example.com/v1/chat/completions", "https://user:pass@example.com/chat",
                    "http://127.0.0.1:0/"]:
            settings["agents"][1]["url"] = url
            response = self.client.put(self.settings_path, json=settings)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("user:pass", response.text)
