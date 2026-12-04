import base64
import io
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.deepseek_provider import FLASH, PRO, DeepSeekProvider, LoopError
from im_bridge.desktop_server import create_app
from im_bridge.loop_store import encode
from im_bridge.loop_vision import MAX_REVIEW_IMAGES, inspect_images
from im_bridge.message_router import IncomingMessage, MessageRouter


def tool(name, **args):
    return {"content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def final(text):
    return {"content": text}


class LoopTests(unittest.TestCase):
    def setUp(self):
        isolate_keychain(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(self.directory / "sessions.db")))
        self.config.agent.loop_enabled = True
        self.router = MessageRouter(self.config)
        self.addCleanup(self.router.registry.close)
        self.client = TestClient(create_app(self.config, "unused", self.directory, "owner", desktop_agent_routing=True),
                                 headers={"x-desktop-token": "owner"})
        self.cid = self.client.post("/conversations").json()["id"]
        self.messages = f"/conversations/{self.cid}/messages"
        self.key = "synthetic-unit-test-key"

    def install_key(self):
        response = self.client.put("/desktop-agents/deepseek-key", json={"key": self.key})
        self.assertEqual(response.json(), {"saved": True})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual((self.directory / ".deepseek-api-key").stat().st_mode & 0o777, 0o600)

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
    def test_settings_rotate_key_and_reopen_without_returning_secret(self):
        path = "/desktop-agents/deepseek-key"
        self.install_key()
        replacement = "synthetic-replacement-key"
        denied = self.client.put(path, json={"key": replacement}, headers={"x-desktop-token": "wrong"})
        self.assertIn(denied.status_code, (401, 403))
        invalid = self.client.put(path, json={"key": "not a valid key"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("not a valid key", invalid.text)
        self.assertEqual(DeepSeekProvider(self.router.desktop_store).credential(), self.key)
        self.assertEqual(self.client.put(path, json={"key": replacement}).json(), {"saved": True})
        reopened = create_app(self.config, "unused", self.directory, "new-owner", desktop_agent_routing=True)
        with TestClient(reopened, headers={"x-desktop-token": "new-owner"}) as client:
            settings = client.get("/desktop-agents")
            self.assertNotIn("sam-loop", settings.json()["issues"])
            self.assertNotIn(self.key, settings.text)
            self.assertNotIn(replacement, settings.text)
        self.assertEqual(DeepSeekProvider(self.router.desktop_store).credential(), replacement)
        self.assertNotIn(replacement.encode(), (self.directory / ".deepseek-api-key").read_bytes())
        self.assertEqual(self.client.get(path).status_code, 405)
        self.assertEqual((self.directory / ".deepseek-api-key").stat().st_mode & 0o777, 0o600)

    def post(self, text, key, **kwargs):
        return self.client.post(self.messages, json={"text": text, "client_message_id": key, **kwargs})

    def items(self):
        with self.router.desktop_store.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM sam_loop_items")]

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""})
    @patch("im_bridge.desktop_agents.CodexClient.execute")
    def test_settings_missing_key_and_explicit_agent(self, codex):
        settings = self.client.get("/desktop-agents").json()
        self.assertEqual(settings["default_id"], "sam-loop")
        self.assertIn("DeepSeek API Key", settings["issues"]["sam-loop"])
        self.assertEqual(self.post("你好", "ask").status_code, 409)
        codex.assert_not_called()
        self.install_key()
        self.assertNotIn(self.key, self.client.get("/desktop-agents").text)
        self.assertNotIn("sam-loop", self.client.get("/desktop-agents").json()["issues"])
        codex.return_value = AgentResult(success=True, text="显式回复")
        self.assertEqual(self.post("@codex 工程问题", "ask").status_code, 200)
        self.assertEqual(codex.call_count, 1)
        settings.pop("issues")
        settings["default_id"] = "codex"
        result = self.client.put("/desktop-agents", json=settings)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["default_id"], "codex")
        self.assertEqual(self.router.agent_routing.settings().default_id, "codex")

    @patch.object(DeepSeekProvider, "complete")
    @patch("im_bridge.codex_client.CodexClient.execute", side_effect=AssertionError("Unexpected Codex"))
    def test_todos_rollback_history_isolation_and_replay(self, codex, complete):
        self.install_key()
        def send(text, key, sender="one", chat="demo"):
            return self.router.process(IncomingMessage("feishu", text, "text", chat, sender, platform_msg_id=key))
        self.config.feishu.allow_group_only = False
        complete.side_effect = [tool("save_todo", text="买菜"), final("已添加买菜")]
        self.assertEqual(send("添加待办买菜", "first").text, "已添加买菜")
        self.assertFalse(send("添加待办买菜", "first").text)
        self.assertEqual(len(self.items()), 1)
        ident = self.items()[0]["id"]
        complete.side_effect = [tool("list_records", kind="todo"), tool("complete_todo", id=ident), final("买菜已完成")]
        self.assertEqual(send("把买菜标为完成", "done").text, "买菜已完成")
        self.assertEqual(self.items()[0]["done"], 1)
        complete.side_effect = [tool("complete_todo", id=ident)]
        self.assertEqual(send("把这个待办标为完成", "wrong", sender="two").status, "failed")
        self.assertNotIn("买菜", str(complete.call_args.args[1]))
        complete.side_effect = [tool("save_todo", text="失败测试"), LoopError("服务暂时不可用")]
        self.assertEqual(send("添加待办失败测试", "failed").status, "failed")
        self.assertEqual(len(self.items()), 1)
        self.assertTrue(all(call.args[0] == FLASH for call in complete.call_args_list))

    @patch.object(DeepSeekProvider, "complete")
    def test_pro_text_only_preserves_independent_facts(self, complete):
        self.install_key()
        complete.side_effect = [tool("save_memory", text="偏好中文"), final("已记住")]
        self.post("记住我偏好中文", "m1").raise_for_status()
        complete.side_effect = [tool("save_memory", text="喜欢短答"), final('{"updates":[{"id":"","text":"喜欢短答"}]}'), final("记忆已整理")]
        self.post("整理之前的聊天，更新长期记忆。我还喜欢短答。", "m2").raise_for_status()
        self.assertEqual([c.args[0] for c in complete.call_args_list], [FLASH, FLASH, FLASH, PRO, FLASH])
        self.assertIn("偏好中文", complete.call_args_list[3].args[1][-1]["content"])
        self.assertEqual({r["text"] for r in self.items()}, {"喜欢短答", "偏好中文"})
        complete.side_effect = [tool("consolidate_memory", focus="偏好"), final('{"updates":[{"id":"unknown","text":"错误覆盖"}]}')]
        self.post("整理长期记忆", "bad").raise_for_status()
        self.assertEqual(len(self.items()), 2)
        self.assertEqual(self.client.get(self.messages).json()[-1]["status"], "failed")

    @patch.object(DeepSeekProvider, "complete")
    def test_image_from_desktop_and_scoped_im_loader(self, complete):
        self.install_key()
        buf = io.BytesIO()
        Image.new("RGB", (8, 6), (25, 85, 200)).save(buf, format="PNG")
        data = buf.getvalue()
        attachment = self.client.post(f"/conversations/{self.cid}/attachments",
            files={"file": ("image.png", data, "image/png")}, data={"upload_key": "test-image"}).json()
        part = {"type": "image", "attachment_id": attachment["attachment_id"]}
        parts = [{"type": "text", "text": "图里是什么颜色？"}, part]
        complete.return_value = final("蓝色。")
        for _ in range(2):
            self.post("图里是什么颜色？", "img", parts=parts).raise_for_status()
        self.assertEqual(complete.call_count, 1)
        url = complete.call_args.args[1][-1]["content"][1]["image_url"]["url"]
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).size, (8, 6))
        self.assertNotIn("base64", self.client.get(self.messages).text)
        self.assertEqual(self.post("图里是什么颜色？", "img").status_code, 409)
        second = self.client.post("/conversations").json()["id"]
        self.assertIn(self.client.post(f"/conversations/{second}/messages", json={"parts":[part]}).status_code, (404, 422))
        self.config.dingtalk.allow_group_only = False
        self.config.dingtalk.mode = "dws"
        def loader(cid):
            a = self.router.attachment_store.upload(cid, data, "im.png", "im-photo", "image/png")
            return [{"type": "image", "attachment_id": a["attachment_id"]}]
        msg = IncomingMessage("dingtalk", "", "picture", "dm", "member", is_direct=True,
                              platform_msg_id="pic", attachment_loader=loader)
        complete.side_effect = [final(encode({"domain": "other"})), final("蓝色。")]
        self.assertEqual(self.router.process(msg).text, "蓝色。")
        self.assertEqual(complete.call_args.args[0], FLASH)

    @patch.object(DeepSeekProvider, "complete")
    def test_no_write_and_recovered_reply(self, complete):
        self.install_key()
        complete.side_effect = [tool("save_memory", text="禁止写入")]
        self.post("只讨论，不要保存这项记忆", "readonly").raise_for_status()
        self.assertEqual(self.items(), [])
        complete.side_effect = [tool("save_todo", text="买菜"), final("已创建买菜待办")]
        self.post("添加待办买菜", "once").raise_for_status()
        with self.router.desktop_store.connect() as db:
            db.execute("DELETE FROM chat_messages WHERE message_key=?", (self.cid + ":once:reply",))
            db.execute("UPDATE executions SET state='interrupted' WHERE message_key=?", (self.cid + ":once",))
        self.post("添加待办买菜", "once").raise_for_status()
        self.assertEqual(self.client.get(self.messages).json()[-1]["text"], "已创建买菜待办")
        self.assertEqual(len(self.items()), 1)
        self.assertEqual(complete.call_count, 3)

    @patch("im_bridge.deepseek_provider.httpx.post")
    def test_provider_errors_official_destination_and_no_redirects(self, post):
        self.install_key()
        provider = self.router.agent_routing.loop.provider
        post.return_value.status_code = 401
        with self.assertRaisesRegex(LoopError, "401") as failed:
            provider.complete(FLASH, [], float("inf"))
        self.assertNotIn(self.key, str(failed.exception))
        self.assertEqual(post.call_args.args, ("https://api.deepseek.com/chat/completions",))
        self.assertFalse(post.call_args.kwargs["follow_redirects"])

    @staticmethod
    def png(color):
        buffer = io.BytesIO()
        Image.new("RGB", (12, 8), color).save(buffer, format="PNG")
        return buffer.getvalue()

    def upload_schedule(self):
        upload = self.client.post(f"/conversations/{self.cid}/attachments",
            files={"file": ("schedule.png", self.png("lime"), "image/png")}, data={"upload_key": "schedule"})
        upload.raise_for_status()
        return {"type": "image", "attachment_id": upload.json()["attachment_id"]}

    @patch("im_bridge.deepseek_provider.httpx.post")
    def test_long_update_reads_current_image_with_flash_before_pro_commits(self, post):
        self.install_key()
        image = self.upload_schedule()
        question = "结合之前的聊天和这张图，更新长期记忆里的截止日"
        observation = {"ref": "current.1", "visible": "截止日 12/18", "uncertain": "签名模糊"}
        requests = []
        def respond(url, **kwargs):
            requests.append(deepcopy(kwargs["json"]))
            replies = [
                tool("consolidate_memory", focus="从排期图核对截止日"),
                final('{"inspect_images":["current.1"],"question":"截止日是哪天？"}'),
                final(encode({"observations": [observation]})),
                final('{"updates":[{"id":"","text":"排期截止日为 12/18"}]}'),
                final("已记住，排期截止日为 12/18。")]
            message = replies[len(requests) - 1]
            return httpx.Response(200, json={"choices": [{"message": message,
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]})
        post.side_effect = respond
        for _ in range(2):
            self.post(question, "current-review", parts=[{"type": "text", "text": question}, image]).raise_for_status()
        self.assertEqual([p["model"] for p in requests], [FLASH, PRO, FLASH, PRO, FLASH])
        first, vision, last = requests[1:4]
        for payload in (first, last):
            self.assertEqual(payload["thinking"], {"type": "enabled"})
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertNotIn("base64,", encode(payload))
            self.assertNotIn(image["attachment_id"], encode(payload))
        material = json.loads(first["messages"][-1]["content"])
        self.assertEqual(material["current_images"], ["current.1"])
        self.assertNotIn("visual_observations", material)
        visual_content = vision["messages"][-1]["content"]
        self.assertEqual(visual_content[0]["text"], "截止日是哪天？")
        preview = base64.b64decode(visual_content[2]["image_url"]["url"].split(",")[1])
        self.assertEqual(Image.open(io.BytesIO(preview)).getpixel((0, 0)), (0, 255, 0))
        self.assertNotIn("tools", vision)
        self.assertEqual(json.loads(last["messages"][-1]["content"])["visual_observations"], [observation])
        self.assertEqual([item["text"] for item in self.items()], ["排期截止日为 12/18"])
        self.assertNotIn("base64,", self.client.get(self.messages).text)

    @patch.object(DeepSeekProvider, "complete")
    def test_read_only_im_reopens_only_the_senders_historical_photo(self, complete):
        self.install_key()
        self.config.feishu.allow_group_only = False
        def send(text, key, *, sender="a", chat="group", color=None):
            def load(cid):
                photo = self.router.attachment_store.upload(cid, self.png(color), "photo.png", key, "image/png")
                return [{"type": "image", "attachment_id": photo["attachment_id"]}]
            return self.router.process(IncomingMessage("feishu", text, "image" if color else "text", chat, sender,
                platform_msg_id=key, attachment_loader=load if color else None))
        complete.return_value = final("收到")
        send("我的计划表", "own-photo", color="blue")
        send("同群其他人的截图", "foreign-photo", sender="b", color="red")
        send("我在另外一个会话的截图", "different-chat", chat="other-group", color="green")
        with self.router.desktop_store.connect() as db:
            turn = db.execute("SELECT seq FROM sam_loop_turns WHERE question=?", ("我的计划表",)).fetchone()[0]
            other = db.execute("SELECT seq FROM sam_loop_turns WHERE question=?", ("同群其他人的截图",)).fetchone()[0]
        ref = f"t{turn}.1"
        # New process-local state, same on-disk history and immutable message bindings.
        self.router = MessageRouter(self.config)
        self.addCleanup(self.router.registry.close)
        complete.reset_mock()
        complete.side_effect = [
            tool("review_history", focus="上次排期截图的颜色"),
            final(encode({"inspect_images":[ref], "question":"排期表是什么颜色？"})),
            final(encode({"observations":[{"ref":ref, "visible":"蓝色", "uncertain":""}]})),
            final('{"answer":"上次发的排期表是蓝色。"}'), final("是蓝色。")]
        self.assertEqual(send("查看历史排期截图的颜色，不要保存", "recall").text, "是蓝色。")
        self.assertEqual([c.args[0] for c in complete.call_args_list], [FLASH, PRO, FLASH, PRO, FLASH])
        for call in (complete.call_args_list[1], complete.call_args_list[3]):
            material = json.loads(call.args[1][-1]["content"])
            self.assertEqual([h.get("images") for h in material["history"] if h["role"] == "user"], [[ref]])
            self.assertNotIn("其他人", encode(material))
            self.assertNotIn("另外一个会话", encode(material))
        pixels = complete.call_args_list[2].args[1][-1]["content"][2]["image_url"]["url"]
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(pixels.split(",")[1]))).getpixel((0, 0)), (0, 0, 255))
        self.assertEqual(self.items(), [])

        complete.reset_mock()
        complete.side_effect = [tool("review_history", focus="读图"),
                                final(encode({"inspect_images":[f"t{other}.1"], "question":"什么颜色？"}))]
        failure = send("核对之前的截图", "invalid-ref")
        self.assertEqual(failure.status, "failed")
        self.assertIn("图片引用无效", failure.text)
        self.assertEqual(complete.call_count, 2)

    @patch.object(DeepSeekProvider, "complete")
    def test_failed_visual_review_rolls_back_pending_todo_and_memory(self, complete):
        self.install_key()
        image = self.upload_schedule()
        complete.return_value = final("收到截图")
        self.post("旧截图", "saved-photo", parts=[{"type": "text", "text": "旧截图"}, image]).raise_for_status()
        with self.router.desktop_store.connect() as db:
            seq = db.execute("SELECT seq FROM sam_loop_turns").fetchone()[0]
        ref = f"t{seq}.1"
        request = final(encode({"inspect_images":[ref], "question":"核对截止日"}))
        cases = [
            ("missing", [final('{"need_image":true}')], "请补发原图"),
            ("empty", [request, final(encode({"observations":[{"ref":ref,"visible":"","uncertain":"太模糊"}]}))], "清晰原图"),
            ("broken", [request, final('{"observations":[]}')], "未覆盖"),
            ("duplicate", [final(encode({"inspect_images":[ref, ref],"question":"核对"}))], "引用无效"),
            ("unknown", [final('{"inspect_images":["current.9"],"question":"核对"}')], "引用无效"),
            ("unavailable", [request, LoopError("DeepSeek 读图请求超时")], "超时")]
        for key, intermediate, diagnostic in cases:
            with self.subTest(failure=key):
                complete.side_effect = [tool("save_todo", text="核对日期"),
                                        tool("consolidate_memory", focus="复核图片"), *intermediate]
                self.post("添加待办，同时核对历史图片并更新记忆", key).raise_for_status()
                reply = self.client.get(self.messages).json()[-1]
                self.assertEqual(reply["status"], "failed")
                self.assertIn(diagnostic, reply["text"])
                self.assertEqual(self.items(), [])
        with patch("im_bridge.attachment_store.AttachmentStore.read_for_model", side_effect=OSError("unavailable")):
            complete.side_effect = [tool("consolidate_memory", focus="复核图片"), request]
            self.post("结合旧图更新记忆", "missing-file").raise_for_status()
        self.assertIn("重新发送原图", self.client.get(self.messages).json()[-1]["text"])
        self.assertEqual(self.items(), [])

    @patch.object(DeepSeekProvider, "complete")
    def test_textual_review_skips_unrelated_historical_image(self, complete):
        self.install_key()
        complete.return_value = final("已收到")
        self.post("之前的照片", "irrelevant", parts=[{"type": "text", "text": "之前的照片"}, self.upload_schedule()]).raise_for_status()
        complete.reset_mock()
        complete.side_effect = [tool("review_history", focus="只查最近的文字"), final('{"answer":"没有写到地点。"}'), final("没有写到地点。")]
        with patch("im_bridge.attachment_store.AttachmentStore.read_for_model", side_effect=AssertionError("unused")):
            self.post("只查文字历史，有写地点吗？", "text-review").raise_for_status()
        self.assertEqual([c.args[0] for c in complete.call_args_list], [FLASH, PRO, FLASH])
        self.assertEqual(self.client.get(self.messages).json()[-1]["text"], "没有写到地点。")

    def test_vision_batches_only_selected_images_and_restores_requested_order(self):
        catalog = {f"t{i}.1": f"image-{i}" for i in range(6)}
        chosen = ["t3.1", "t2.1", "t0.1", "t1.1", "t5.1"]
        batches = []
        def observe(model, messages, deadline):
            self.assertEqual(model, FLASH)
            content = messages[-1]["content"]
            refs = [block["text"].split()[-1] for block in content[1::2]]
            batches.append(refs)
            return {"observations": [{"ref": ref, "visible": "可见", "uncertain": ""} for ref in reversed(refs)]}
        storage, provider = Mock(), Mock()
        storage.read_for_model.return_value = (self.png("blue"), "image/png")
        provider.json_reply.side_effect = observe
        observations = inspect_images(provider, None, storage, self.cid, catalog,
                                      {"inspect_images": chosen, "question": "哪些格子有文字？"}, float("inf"))
        self.assertEqual(batches, [chosen[:4], chosen[4:]])
        self.assertEqual([n["ref"] for n in observations], chosen)
        self.assertEqual([c.args for c in storage.read_for_model.call_args_list], [(self.cid, catalog[k]) for k in chosen])
        with self.assertRaisesRegex(LoopError, "分批"):
            inspect_images(provider, None, storage, self.cid, catalog,
                           {"inspect_images": ["x"] * (MAX_REVIEW_IMAGES + 1), "question": "找字"}, float("inf"))
        self.assertEqual(len(batches), 2)
