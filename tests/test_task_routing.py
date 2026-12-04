import tempfile
import json
import os
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from im_bridge.config_loader import Config, load_config
from im_bridge.deepseek_provider import LoopError
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage
from im_bridge.project_memory import ProjectMemory, service_ports
from im_bridge.task_routing import TaskRouter


class RoutingSamples(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = Config()
        config.session.db_path = str(Path(folder.name) / "sessions.db")
        self.store = DesktopStore(config)
        self.tasks = TaskRouter(self.store)

    def select(self, room, event, text, actor="alice"):
        msg = IncomingMessage("feishu", text, "text", room, actor, platform_msg_id=event)
        return self.tasks.select(msg, room, f"{room}:{event}", text)

    def test_120_deterministic_events_in_interleaved_rooms(self):
        for i in range(10):
            room = f"group{i}"
            a = self.select(room, "a", "@codex A 项目登录，白桦")
            b = self.select(room, "b", "@writer 项目 B 的对账，石松")
            c = self.select(room, "c", "@writer A 项目回归，云杉")
            self.assertEqual(len({a.task, b.task, c.task}), 3)
            for event, text, expected in (
                ("d", "A 项目登录，复核", a),
                ("e", "A 项目回归，复核", c),
                ("f", "B 项目对账，复核", b),
            ):
                self.assertEqual(self.select(room, event, text).task, expected.task)
            for event, text in (("g", "继续修一下"), ("h", "继续"), ("i", "执行验收")):
                result = self.select(room, event, text)
                self.assertTrue(result.question)
                self.assertFalse(result.task)
            self.assertFalse(self.select(room, "j", "2", actor="bob").task)
            self.assertEqual(self.select(room, "a", "@codex A 项目登录，白桦").task, a.task)
            with self.assertRaises(LoopError):
                self.select(room, "a", "@codex B 项目登录，编辑后的内容")

    def test_independent_receiver_inherits_only_local_ports_and_authentication_name(self):
        path = self.store.path.parent / "receiver.yaml"
        path.write_text("desktop: {}\n")
        profile = {"ports": [["cybersam", 18990], ["dsh", 18991]], "token_env": "SYNTHETIC_MEMORY_TOKEN"}
        with patch.dict(os.environ, {"CYBERSAM_RECEIVER_MEMORY": json.dumps(profile)}):
            config = load_config(path, resolve_credentials=False)
        self.assertEqual(service_ports(config), profile["ports"])
        self.assertEqual(config.service_token_env, profile["token_env"])
        self.assertEqual(config.local_services, [])

    def test_legacy_trae_bridge_is_refused_before_submitting_or_claiming_a_turn(self):
        config = self.store.config
        config.service_token_env = "SAM_TEST_TOKEN"
        config.local_services = [
            {
                "command": [
                    "python",
                    "-m",
                    "knowledge_hub.task_memory",
                    "serve",
                    "--source",
                    "trae",
                    "--port",
                    "12999",
                ]
            }
        ]
        item = SimpleNamespace(
            url="http://127.0.0.1:12999/v1/chat/completions",
            model="archatlas-memory",
            key_env="SAM_TEST_TOKEN",
        )
        with self.assertRaisesRegex(LoopError, "固定任务 Hook"):
            ProjectMemory(config, self.store).managed(item)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sam_task_executions").fetchone()[0], 0)

    def test_migration_preserves_old_rows_without_auto_adopting_their_history(self):
        msg = IncomingMessage("feishu", "迁移前混合材料", "text", "oldroom", "alice", platform_msg_id="old")
        cid, _, _ = self.store.receive(msg)
        with self.store.connect() as db:
            db.execute("DELETE FROM sam_task_migration")
        self.tasks = TaskRouter(self.store)
        self.assertTrue(self.tasks.inherited_history(cid))
        self.assertFalse(self.tasks.inherited_history("new-conversation"))
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT text FROM chat_messages WHERE conversation_id=?", (cid,)).fetchone()[0],
                "迁移前混合材料",
            )
