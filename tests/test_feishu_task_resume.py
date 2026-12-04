import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.deepseek_provider import DeepSeekProvider
from im_bridge.desktop_server import create_app
from im_bridge.feishu_task_resume import resume_request
from im_bridge.message_router import IncomingMessage, MessageRouter
from im_bridge.project_memory import ProjectMemory


class FeishuTaskResumeTests(unittest.TestCase):
    def setUp(self):
        isolate_keychain(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(self.folder / "sam.db")))
        self.config.agent.loop_enabled = True
        self.config.feishu.owner_open_id = "owner"
        self.config.feishu.allow_group_only = False
        self.router = MessageRouter(self.config)
        self.addCleanup(self.router.registry.close)
        self.router.agent_routing.loop.provider.save_key("synthetic")
        self.client = TestClient(create_app(self.config, "unused", self.folder, "token", desktop_agent_routing=True),
                                 headers={"x-desktop-token": "token"})
        self.addCleanup(self.client.close)
        self.cid = self.client.post("/conversations").json()["id"]
        self.counter = 0
        self.provider = self.enterContext(patch.object(DeepSeekProvider, "complete",
                                                       return_value={"content": "收到"}))

    def key(self):
        self.counter += 1
        return str(self.counter)

    def feishu(self, text, *, actor="owner", direct=True):
        msg = IncomingMessage("feishu", text, "text", "inbox" if direct else "group",
                              actor, is_direct=direct, platform_msg_id=self.key())
        return self.router.process(msg).text

    def desktop(self, text, key=None):
        url = f"/conversations/{self.cid}/messages"
        self.client.post(url, json={"text": text, "client_message_id": key or self.key()}).raise_for_status()
        return self.client.get(url).json()[-1]["text"]

    def test_named_owner_task_switch_and_followup_use_only_shared_records(self):
        self.feishu("/task new 周会 / 排期")
        self.feishu("这是私信独有的草稿机密")
        self.feishu("/task new 其他 / 无关事项")
        self.feishu("/task new 群组 / 排期", direct=False)
        self.feishu("/task new 旁人 / 排期", actor="other")
        self.desktop("/task new 本地 / 排期")
        self.assertIn("已选择 周会 / 排期", self.desktop("接着飞书里刚才那个排期任务", "same"))
        self.assertIn("已选择 周会 / 排期", self.desktop("接着飞书里刚才那个排期任务", "same"))
        shared = {"facts": [{"scope": "task", "text": "已授权的日期"}], "versions": [0, 1], "epochs": [0, 1]}
        with patch.object(ProjectMemory, "read", return_value=shared):
            self.desktop("进度怎样")
        prompt = json.dumps(self.provider.call_args.args[1], ensure_ascii=False)
        self.assertIn("已授权的日期", prompt)
        self.assertNotIn("私信独有的草稿机密", prompt)
        self.assertNotIn("无关事项", prompt)
        self.assertNotIn("旁人", self.desktop("接着飞书里那个旁人任务"))
        self.assertIsNone(resume_request("继续飞书应用的开发"))

    def test_this_task_prefers_the_last_named_task_then_switching_topic_clears_focus(self):
        self.desktop("/task new 早会 / 纪要")
        self.desktop("A 项目排期，记录时间")
        self.desktop("这个任务接下来都交给 SAM")
        selected = self.desktop("/task memory")
        self.assertIn("A / 排期", selected)
        self.assertNotIn("早会", selected)
        self.desktop("换个话题，今天想聊喝茶")
        self.assertNotIn("A / 排期", self.desktop("/task memory"))
        followup = self.desktop("这项任务接下来都交给 SAM")
        self.assertIn("哪个任务", followup)
        self.assertIn("交给 SAM", self.desktop("早会"))
        self.assertIn("早会 / 纪要", self.desktop("/task memory"))

    def test_empty_ordinary_conversation_cannot_delegate_future_unrelated_turns(self):
        self.desktop("你好")
        self.assertIn("任务", self.desktop("这个任务接下来都交给 Codex"))
        with self.router.desktop_store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sam_private_task_delegations").fetchone()[0], 0)
        self.desktop("鱼会睡觉吗")
        self.assertIn("鱼会睡觉吗", json.dumps(self.provider.call_args.args[1], ensure_ascii=False))

    def test_only_chosen_task_is_granted_after_ambiguous_spoken_request(self):
        self.feishu("/task new 甲组 / 排期")
        self.feishu("/task new 乙组 / 排期")
        self.feishu("/task new 借用 / 排期", actor="other")
        self.feishu("/task new 发布群 / 排期", direct=False)
        result = self.desktop("接着飞书私信里的排期任务，最后一项是什么？")
        self.assertIn("要接着哪一个", result)
        self.assertNotIn("借用", result)
        self.assertNotIn("发布群", result)
        self.assertIn("还没有任务", self.desktop("/task list"))
        self.provider.reset_mock()
        response = self.desktop("第二个")
        self.assertEqual(response, "收到")
        prompt = json.dumps(self.provider.call_args.args[1], ensure_ascii=False)
        self.assertIn("最后一项是什么", prompt)
        listed = self.desktop("/task list")
        self.assertNotIn("乙组", listed)
        self.assertIn("甲组", listed)

    def test_retry_after_unavailable_agent_restores_the_selected_question(self):
        self.feishu("/task new 甲组 / 排期")
        self.feishu("/task new 乙组 / 排期")
        self.desktop("继续飞书私信的排期任务，最后一项是什么？")
        with patch("im_bridge.desktop_agents.DesktopAgents.unavailable", return_value="fixture offline"):
            result = self.client.post(f"/conversations/{self.cid}/messages",
                                      json={"text": "第二个", "client_message_id": "retry"})
            self.assertEqual(result.status_code, 409)
        self.desktop("第二个", "retry")
        prompt = self.provider.call_args.args[1][-1]["content"]
        self.assertEqual(prompt, "最后一项是什么？")
        self.assertIn("甲组 / 排期", self.desktop("/task memory"))

    def test_owner_change_between_prompt_and_selection_denies_names_and_full_id(self):
        first = self.feishu("/task new 甲 / 排期").split("任务编号 ")[1].removesuffix("。")
        self.feishu("/task new 乙 / 排期")
        self.desktop("继续飞书私信的排期任务")
        self.config.feishu.owner_open_id = "someone-else"
        self.assertNotIn("已选择", self.desktop("第一个"))
        self.assertNotIn("已选择", self.desktop("/task use " + first))
        self.assertIn("还没有任务", self.desktop("/task list"))
        self.assertNotIn("甲", self.desktop("继续飞书私信的排期任务"))

    def test_independent_receiver_identity_is_the_authority_for_cross_entry_name_and_id(self):
        first = self.feishu("/task new 甲 / 排期").split("任务编号 ")[1].removesuffix("。")
        self.config.source_path = self.folder / "desktop.yaml"
        self.config.independent_feishu_config = "receiver.yaml"
        receiver = self.folder / "receiver.yaml"
        receiver.write_text('feishu:\n  owner_open_id: "unrelated"\n')
        self.assertNotIn("已选择", self.desktop("/task use " + first))
        self.assertNotIn("甲", self.desktop("继续飞书私信的排期任务"))
        receiver.write_text('feishu:\n  owner_open_id: "owner"\n')
        self.assertIn("已选择 甲 / 排期", self.desktop("/task use " + first))
        self.assertIn("已选择 甲 / 排期", self.desktop("继续飞书私信的排期任务"))
