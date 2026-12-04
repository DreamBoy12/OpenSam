import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from im_bridge.config_loader import AgentHTTPConfig, CodexConfig
from im_bridge.http_agent_client import HTTPAgentClient
from im_bridge.reply_attribution import codex_session


class SessionTitleTests(unittest.TestCase):
    def test_http_completion_and_session_metadata_require_backend_evidence(self):
        client = HTTPAgentClient(AgentHTTPConfig(base_url="http://127.0.0.1:9000"))
        payload = {"choices": [{"message": {"content": "收到"}}], "session_name": "本机周报"}
        for code, completed, session, expected in [(200, True, "t1", True), (202, True, "t1", False),
                                                    (200, "true", "", False)]:
            with self.subTest(code=code, completed=completed):
                response = httpx.Response(code, request=httpx.Request("POST", "http://127.0.0.1:9000"),
                                          json={**payload, "task_completed": completed, "session_id": session})
                with patch("im_bridge.http_agent_client.httpx.post", return_value=response):
                    result = client.execute("回读状态", history=[])
                self.assertEqual((result.success, result.task_completed), (True, expected))
                self.assertEqual(result.native_session_name, "本机周报" if session else "")

    def test_only_the_executed_threads_public_title_is_used(self):
        thread = "11111111-2222-4333-8444-555555555555"
        other = "11111111-2222-4333-8444-666666666666"
        with tempfile.TemporaryDirectory() as root:
            config = CodexConfig(cli_env={"CODEX_SQLITE_HOME": root})
            self.assertEqual(codex_session(config, thread), "未命名会话 · 55555555")
            with sqlite3.connect(Path(root) / "state_5.sqlite") as db:
                db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, title TEXT, first_user_message TEXT)")
                db.executemany("INSERT INTO threads VALUES(?,?,?)", [
                    (thread, "私聊原文", "私聊原文"), (other, "另一个任务", "原文")])
            self.assertEqual(codex_session(config, thread, "验收会话"), "验收会话")
            self.assertEqual(codex_session(config, other), "另一个任务")
            with sqlite3.connect(Path(root) / "state_5.sqlite") as db:
                db.execute("ALTER TABLE threads ADD COLUMN name TEXT")
                db.execute("UPDATE threads SET name=? WHERE id=?", ("token=fixture", thread))
            self.assertEqual(codex_session(config, thread), "未命名会话 · 55555555")
            self.assertEqual(codex_session(config, ""), "会话名称未提供")
