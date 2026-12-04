import fcntl
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from im_bridge.agent_base import AgentResult
from im_bridge.codex_client import CodexClient
from im_bridge.codex_stream import run_codex
from im_bridge.config_loader import CodexConfig, Config, SessionConfig
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, OutgoingMessage
from im_bridge.session_registry import SessionRegistry


class DesktopFollowupTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Config(
            session=SessionConfig(enabled=True, db_path=str(Path(home) / "sessions.db")),
            codex=CodexConfig(cli_working_dir=home),
        )
        self.agent = Mock()
        self.agent.name = "codex"
        self.agent.working_dir = home
        self.agent.execute.return_value = AgentResult(True, text="本机答复")
        self.agent.execute_local_followup.return_value = AgentResult(True, text="评论续问答复")
        self.store = DesktopStore(self.config)
        self.client = self.enterContext(TestClient(create_app(
            self.config, "unused", home, "test-token", self.agent, desktop_agent_routing=True),
            headers={"X-Desktop-Token": "test-token"}))

    def seed(self, chat_id, *, direct=False, quote=None):
        message = IncomingMessage("feishu", "最初的问题", "text", chat_id, "ou_test",
                                  sender_name="测试用户", is_direct=direct, platform_msg_id="first")
        cid, key, _ = self.store.receive(message)
        if quote:
            rid = self.store.start_execution(cid, key)
            self.store.step(rid, "context", "search", "已读取引用", quote, "completed")
            self.store.finish_execution(rid, "completed")
        self.store.reply(cid, key, OutgoingMessage(text="原始答复"), "sent")
        return cid

    def submit(self, cid, key="next", text="请再解释一下"):
        return self.client.post(f"/conversations/{cid}/messages", json={
            "text": text, "client_message_id": key, "local_followup": True,
        })

    def rows(self, cid):
        response = self.client.get(f"/conversations/{cid}/messages")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def finished(self, cid, key="next"):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            rows = self.rows(cid)
            for item in rows:
                if item["message_key"] == f"{cid}:{key}" and item["execution"]["state"] != "running":
                    return rows, item["execution"]["state"]
            time.sleep(0.025)
        self.fail("本机续聊未达到终态")

    def test_loop_admits_history_followup_in_read_only_mode_and_keeps_reply_local(self):
        from im_bridge.deepseek_loop import AgentLoop
        from im_bridge.deepseek_provider import DeepSeekProvider
        self.config.agent.loop_enabled = True
        self.config.codex.cli_command = sys.executable
        self.client = self.enterContext(TestClient(create_app(
            self.config, "unused", self.config.codex.cli_working_dir, "test-token", self.agent,
            desktop_agent_routing=True), headers={"X-Desktop-Token": "test-token"}))
        cid = self.seed("comment:document:thread", quote="只属于此评论的选区")
        with patch.object(AgentLoop, "route", autospec=True, side_effect=AgentLoop.route) as route, \
             patch.object(DeepSeekProvider, "complete") as flash:
            self.assertEqual(self.submit(cid, text="解释 Transformer 的注意力").status_code, 202)
            rows, state = self.finished(cid)
            self.assertEqual(state, "completed")
            self.assertEqual(rows[-1]["text"], "评论续问答复")
            self.assertEqual(route.call_args.kwargs["read_scope"].surface, "本机历史续问")
            self.agent.execute_local_followup.assert_called_once()
            self.assertIn("只属于此评论的选区", self.agent.execute_local_followup.call_args.args[0])
            flash.assert_not_called()
            self.assertEqual(rows[-1]["status"], "generated")

    def test_group_and_direct_save_before_answer_and_keep_the_source_binding(self):
        for direct, chat_id in ((False, "oc_group"), (True, "ou_test")):
            with self.subTest(direct=direct):
                cid = self.seed(chat_id, direct=direct)
                session_id = self.client.post("/conversations").json()["session_id"]
                registry = SessionRegistry(self.config.session.db_path)
                try:
                    registry.set_native_session_id(session_id, "native-" + chat_id)
                finally:
                    registry.close()
                self.store.bind(cid, session_id)
                started, release = threading.Event(), threading.Event()

                def reply(*_args, **kwargs):
                    started.set()
                    if not release.wait(4):
                        raise RuntimeError("Backend fixture did not receive release")
                    return AgentResult(True, text="本机答复")

                self.agent.execute_local_followup.side_effect = reply
                try:
                    response = self.submit(cid)
                    self.assertEqual((response.status_code, response.json()), (202, {"saved": True}))
                    self.assertTrue(started.wait(1))
                    row = self.rows(cid)[-1]
                    self.assertEqual(row["execution"]["state"], "running")
                    self.assertEqual(row["sender_display_name"], "我（本机）")
                    self.assertEqual(self.submit(cid).status_code, 202)
                    self.assertEqual(self.submit(cid, text="换了内容").status_code, 409)
                    self.assertEqual(self.submit(cid, key="another").status_code, 409)
                finally:
                    release.set()
                rows, state = self.finished(cid)
                self.assertEqual(state, "completed")
                self.assertEqual(rows[-1]["text"], "本机答复")
                self.assertEqual(sum(row["sender_id"] == "local-owner" for row in rows), 1)
                call = self.agent.execute_local_followup.call_args
                self.assertIn("原始答复", call.args[0])
                self.assertEqual(call.kwargs["session_ctx"].native_session_id, "")
                self.assertEqual(self.store.conversation(cid)["session_id"], session_id)
                visible = next(item for item in self.client.get("/conversations").json() if item["id"] == cid)
                self.assertEqual(visible["platform"], "feishu")
                if direct:
                    self.assertEqual(visible["title"], "测试用户")

    def test_unbound_comment_uses_its_saved_question_and_quote(self):
        other = self.seed("comment:other:thread", quote="另一份文档的唯一内容")
        cid = self.seed("comment:example:thread", quote="E=mc^2")
        response = self.submit(cid)
        self.assertEqual(response.status_code, 202)
        rows, state = self.finished(cid)
        self.assertEqual(state, "completed")
        self.assertEqual(rows[-1]["status"], "generated")
        self.assertEqual(rows[-1]["text"], "评论续问答复")
        call = self.agent.execute_local_followup.call_args
        self.assertIn("E=mc^2", call.args[0])
        self.assertIn("最初的问题", call.args[0])
        self.assertIn("原始答复", call.args[0])
        self.assertNotIn("另一份文档", call.args[0])
        self.assertEqual(call.kwargs["authorization_text"], "请再解释一下")
        self.assertEqual(self.store.conversation(cid)["session_id"], "")
        self.assertEqual(len(self.rows(other)), 2)
        self.assertEqual(self.submit(cid, key="second", text="继续问").status_code, 202)
        self.assertEqual(self.finished(cid, "second")[1], "completed")
        self.assertIn("评论续问答复", self.agent.execute_local_followup.call_args.args[0])

    def test_running_im_job_does_not_block_local_question(self):
        cid = self.seed("comment:example:thread", quote="已保存引用")
        with self.store.path.with_suffix(".execution.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.submit(cid).status_code, 202)
            rows, state = self.finished(cid)
        self.assertEqual(state, "completed")
        self.assertEqual(rows[-1]["text"], "评论续问答复")

    def scripted_codex(self, *scripts):
        self.config.codex.cli_timeout = 1.6
        self.agent.execute_local_followup.side_effect = CodexClient(self.config.codex).execute_local_followup
        attempts = iter(scripts)

        def run(_command, **kwargs):
            return run_codex([sys.executable, "-u", "-c", next(attempts)], **kwargs)

        self.enterContext(patch("im_bridge.codex_client.FIRST_FOLLOWUP_OUTPUT_TIMEOUT", 0.4))
        return self.enterContext(patch("im_bridge.codex_client.run_codex", side_effect=run))

    def test_silent_turn_retries_within_one_deadline_and_saves_one_reply(self):
        cid = self.seed("comment:example:thread", quote="E=mc^2")
        codex = self.scripted_codex(
            """import time
print('{"type":"thread.started","thread_id":"first"}')
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"id":"warning","type":"error"}}')
time.sleep(20)
""",
            """print('{"type":"thread.started","thread_id":"second"}')
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"id":"answer","type":"agent_message","text":"本机答复"}}')
print('{"type":"turn.completed"}')
""",
        )
        self.assertEqual(self.submit(cid, text="哈哈哈哈").status_code, 202)
        rows, state = self.finished(cid)
        self.assertEqual(state, "completed")
        self.assertEqual([row["text"] for row in rows[-2:]], ["哈哈哈哈", "本机答复"])
        self.assertEqual(len(rows), 4)
        self.assertEqual(codex.call_count, 2)
        first, second = codex.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertLess(second.kwargs["timeout"], first.kwargs["timeout"] - 0.35)
        self.assertTrue(first.kwargs["reply_progress"].cleanup_confirmed)
        steps = {step["item_key"]: step for step in rows[-2]["execution"]["steps"]}
        self.assertEqual(steps["codex-retry"]["text"], "等待模型答复超时。")
        self.assertEqual(steps["codex"]["title"], "Codex 已返回答复")

    def test_timeout_after_output_keeps_one_attempt_and_discards_partial_answer(self):
        cid = self.seed("oc_group")
        codex = self.scripted_codex(
            """import time
print('{"type":"turn.started"}')
print('{"type":"item.completed","item":{"id":"partial","type":"agent_message","text":"暂时输出"}}')
time.sleep(20)
""",
        )
        self.assertEqual(self.submit(cid).status_code, 202)
        rows, state = self.finished(cid)
        self.assertEqual(state, "failed")
        self.assertEqual(codex.call_count, 1)
        self.assertIn("Codex 处理超时", rows[-1]["text"])
        self.assertNotIn("暂时输出", rows[-1]["text"])
        self.assertNotIn("codex-retry", [step["item_key"] for step in rows[-2]["execution"]["steps"]])

    def test_second_silent_attempt_ends_in_failed_state(self):
        cid = self.seed("ou_direct", direct=True)
        stalled = "import time; time.sleep(20)"
        codex = self.scripted_codex(stalled, stalled)
        self.assertEqual(self.submit(cid).status_code, 202)
        rows, state = self.finished(cid)
        self.assertEqual(state, "failed")
        self.assertEqual(codex.call_count, 2)
        self.assertIn("Codex 启动超时", rows[-1]["text"])
        steps = {step["item_key"]: step for step in rows[-2]["execution"]["steps"]}
        self.assertEqual(steps["codex"]["status"], "failed")

    def test_opt_in_is_authenticated_and_applies_only_to_feishu(self):
        cid = self.seed("comment:example:thread")
        path = f"/conversations/{cid}/messages"
        capabilities = self.client.get("/capabilities").json()["features"]
        self.assertIn("feishu_local_followups", capabilities)
        self.assertEqual(self.client.post(path, headers={"X-Desktop-Token": "invalid"}, json={
            "text": "问题", "local_followup": True, "client_message_id": "one",
        }).status_code, 401)
        self.assertEqual(self.client.post(path, json={"text": "问题", "local_followup": True}).status_code, 422)
        self.assertEqual(self.client.post(path, json={"text": "旧客户端请求"}).status_code, 409)
        desktop = self.client.post("/conversations").json()["id"]
        self.assertEqual(self.submit(desktop).status_code, 409)
