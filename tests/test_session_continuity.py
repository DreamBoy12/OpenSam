import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from im_bridge.config_loader import Config, CodexConfig, SessionConfig
from im_bridge.codex_client import CodexClient
from im_bridge.message_router import IncomingMessage, MessageRouter


class SessionContinuityTests(unittest.TestCase):
    def test_direct_context_is_separate_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(codex=CodexConfig(cli_working_dir=directory),
                            session=SessionConfig(enabled=True, db_path=str(Path(directory) / "sessions.db")))
            from unittest.mock import Mock
            from im_bridge.agent_base import AgentResult
            agent = Mock(name="agent")
            agent.name = "codex"
            agent.working_dir = directory
            agent.execute.side_effect = [AgentResult(True, text="group", native_session_id="group-thread"),
                                         AgentResult(True, text="private", native_session_id="private-thread"),
                                         AgentResult(True, text="followup", native_session_id="private-thread")]
            router = MessageRouter(config, agent)
            for index, direct in enumerate([False, True, True]):
                if index == 2:
                    router = MessageRouter(config, agent)
                router.process(IncomingMessage(platform="dingtalk", text="hello", msg_type="text",
                    chat_id="dm" if direct else "group", sender_id="owner", bot_instance="bot",
                    platform_msg_id=str(index), is_direct=direct))
            contexts = [call.kwargs["session_ctx"] for call in agent.execute.call_args_list]
            self.assertNotEqual(contexts[0].session_id, contexts[1].session_id)
            self.assertEqual(contexts[1].native_session_id, "")
            self.assertEqual(contexts[2].native_session_id, "private-thread")
            self.assertEqual(contexts[1].session_id, contexts[2].session_id)

    def test_followup_and_restart_resume_same_codex_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                codex=CodexConfig(cli_working_dir=directory),
                session=SessionConfig(enabled=True, db_path=str(Path(directory) / "sessions.db")),
            )
            router = MessageRouter(config, CodexClient(config.codex))
            original = router.registry.list_sessions()[0]
            result = SimpleNamespace(returncode=0, stdout='\n'.join([
                json.dumps({"type": "thread.started", "thread_id": "same-thread"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}}),
            ]), stderr="")
            with patch("im_bridge.codex_client.run_codex", return_value=result) as run:
                for index in range(3):
                    if index == 2:
                        router = MessageRouter(config, CodexClient(config.codex))
                    router.process(IncomingMessage(
                        platform="dingtalk", text=["统计今天推荐请求人数", "集群日志里有没有", "继续查这个问题"][index],
                        msg_type="text", chat_id="group", sender_id="user", bot_instance="bot",
                        platform_msg_id=str(index),
                    ))
            self.assertNotIn("resume", run.call_args_list[0].args[0])
            for call in run.call_args_list[1:]:
                self.assertEqual(call.args[0][1:4], ["exec", "resume", "same-thread"])
            for call in run.call_args_list:
                self.assertIn('permissions.imbridge-query.extends=":read-only"', call.args[0])
                self.assertIn('permissions.imbridge-query.network.enabled=true', call.args[0])
            sessions = router.registry.list_sessions()
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].session_id, original.session_id)
            self.assertEqual(sessions[0].short_code, "S01")
            self.assertEqual(sessions[0].native_session_id, "same-thread")
            self.assertEqual(router.registry.get_user_binding("dingtalk", "bot", "group", "user"), original.session_id)

    def test_native_binding_rejects_overwriting_another_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(session=SessionConfig(enabled=True, db_path=str(Path(directory) / "sessions.db")),
                            codex=CodexConfig(cli_working_dir=directory))
            router = MessageRouter(config, CodexClient(config.codex))
            sid = router.registry.list_sessions()[0].session_id
            router.registry.set_native_session_id(sid, "first")
            with self.assertRaises(ValueError):
                router.registry.set_native_session_id(sid, "second")
            self.assertEqual(router.registry.get_session(sid).native_session_id, "first")


if __name__ == "__main__":
    unittest.main()
