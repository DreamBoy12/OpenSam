"""IM P2 fixtures: real router/store, fake platform I/O, no real messages."""
import io
import importlib.util
import json
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import threading
import unittest
from unittest.mock import Mock, patch

import httpx
if importlib.util.find_spec("PIL") is None:
    raise unittest.SkipTest("P2 image tests require optional Pillow dependency")
from PIL import Image

from im_bridge.agent_base import AgentResult
from im_bridge.attachment_store import AttachmentError
from im_bridge.config_loader import Config, PersonalReplyRule, SessionConfig
from im_bridge.dingtalk_bot import DingTalkBot
from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
from im_bridge.feishu_bot import FeishuBot
from im_bridge.im_attachments import bounded_cli_file, bounded_cli_read, dingtalk_image, image_loader, text_part
from im_bridge.im_attachment_http import fetch_image
from im_bridge.message_router import MessageRouter, OutgoingMessage
from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot
from im_bridge.sender import SendResult


def png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(buffer, "PNG")
    return buffer.getvalue()


class ReceptionAgent:
    name = "fake-reception"

    def __init__(self):
        self.contexts = []

    def execute_reception(self, prompt, *, context, file_paths=None):
        assert not file_paths
        self.contexts.append(context)
        return AgentResult(True, text="已查看图片", reception_status="answered")

    def execute(self, *args, **kwargs):
        raise AssertionError("Images must not enter an engineering executor")


def finish(value):
    if hasattr(value, "result"):
        return value.result(timeout=10)
    return value


class IMAttachmentTests(unittest.TestCase):
    def test_dws_failed_admission_does_not_suppress_same_message_retry(self):
        bot = DingTalkBot(self.config.dingtalk, self.router, self.temp.name)
        bot._react_status = Mock()
        bot._send_reply = Mock()
        event = self.personal_event(conversation_id="group", content="你好")
        bot._dws_run_bounded = Mock(return_value=(0, self.detail(event, []), ""))
        with patch("im_bridge.reception_dispatcher.admit_message", side_effect=RuntimeError("synthetic storage failure")):
            with self.assertRaises(RuntimeError):
                bot._handle_event(event)
        self.assertNotIn(event["message_id"], bot._seen_msg_ids)
        self.assertEqual(self.router.desktop_store.conversations(), [])
        finish(bot._handle_event(event))
        self.assertIn(event["message_id"], bot._seen_msg_ids)
        self.assertEqual(len(self.agent.contexts), 1)
        bot._send_reply.assert_called_once()

    def test_personal_failed_admission_releases_seen_key_for_retry(self):
        bot, event = self.personal(), self.personal_event(content="你好")
        bot._dws_run = Mock(side_effect=lambda args, **kw: (0, self.detail(event, []), "")
                             if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
        with patch("im_bridge.reception_dispatcher.admit_message", side_effect=RuntimeError("synthetic storage failure")):
            with self.assertRaises(RuntimeError):
                bot._handle_event(event)
        self.assertNotIn((event["conversation_id"], event["message_id"]), bot._seen_msg_ids)
        bot._acknowledge.assert_not_called()
        finish(bot._handle_event(event))
        self.assertEqual(len(self.agent.contexts), 1)
        bot._acknowledge.assert_called_once()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Config(session=SessionConfig(enabled=True,
            db_path=str(Path(self.temp.name) / "sessions.db")))
        self.config.agent.type = "deepagents"
        self.config.codex.cli_working_dir = self.temp.name
        self.agent = ReceptionAgent()
        self.router = self.new_router()
        self.bot = DingTalkStreamBot(self.config.dingtalk, self.router, self.temp.name)
        self.addCleanup(self.bot._feedback.shutdown, wait=True)
        self.bot.sender = Mock(robot_code="bot")
        self.bot.sender.reply_to_group_message.return_value = SendResult(True)
        self.bot.sender.reply_to_direct_message.return_value = SendResult(True)
        self.bot.sender._headers.return_value = {"x-acs-dingtalk-access-token": "test-only"}

    def new_router(self):
        router = MessageRouter(self.config, self.agent)
        self.addCleanup(router.registry.close)
        self.addCleanup(router.dispatcher.stop)
        return router

    def event(self, **values):
        return dict(robotCode="bot", conversationId="group", msgId="message",
                    conversationType="2", senderStaffId="friend", isInAtList=True,
                    msgtype="picture", content={"downloadCode": "first"}) | values

    def download(self, sender, spec, deadline):
        return png("red" if spec["download_code"] == "first" else "blue"), "attachment", "image/png"

    def colors(self, context):
        colors = []
        for part in context.parts:
            if part.type == "image":
                data, _ = context.attachment_resolver(part.attachment_id)
                with Image.open(io.BytesIO(data)) as image:
                    colors.append(image.convert("RGB").getpixel((0, 0)))
        return colors

    def test_stream_file_preserves_original_and_exposes_text(self):
        with patch("im_bridge.dingtalk_stream_bot.dingtalk_image", return_value=(b"IM document 729", "notes.txt", "text/plain")):
            finish(self.bot._process(self.event(msgtype="file", content={"downloadCode":"first", "fileName":"notes.txt"})))
        self.assertEqual(len(self.agent.contexts), 1)
        context = self.agent.contexts[0]
        part = next(p for p in context.parts if p.type == "file")
        self.assertEqual(context.document_resolver(part.attachment_id)["text"], "IM document 729")
        self.assertEqual(self.router.attachment_store.read(context.conversation_id, part.attachment_id, "original")[0], b"IM document 729")

    def test_stream_ack_follows_durable_media_and_cancelled_queue_replays_original(self):
        from im_bridge.reception_store import ReceptionStore
        self.config.dingtalk.robot_code = "bot"
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def block():
            entered.set(); release.wait(5)
        pending = self.router.dispatcher.submit("dingtalk\0bot\0group", block)
        self.assertTrue(entered.wait(2))
        with patch("im_bridge.dingtalk_stream_bot.dingtalk_image", side_effect=self.download) as download:
            self.assertTrue(self.bot.accept(self.event()))
            store = ReceptionStore(self.config, self.router.attachment_store)
            with store.connect() as db:
                turn_id = db.execute("SELECT turn_id FROM agent_turns").fetchone()[0]
            turn = store.get(turn_id)
            self.assertEqual(turn["status"], "accepted")
            self.assertEqual(turn["input_parts"][0]["type"], "image")
            self.assertEqual(download.call_count, 1)
            self.assertEqual(len(self.agent.contexts), 0)
            self.assertFalse(self.router.dispatcher.stop(timeout=.01))
            release.set(); pending.result(2)
            self.bot.router = self.new_router()
            finish(self.bot._process(self.event()))
            self.assertEqual(download.call_count, 1)
            self.assertEqual(store.get(turn_id)["status"], "answered")
            self.assertEqual(len(self.agent.contexts), 1)

    def test_stream_preserves_mixed_parts_order_original_identity_and_bytes(self):
        event = self.event(msgtype="richText", content={"richText": [
            {"type": "text", "text": "比较左图"}, {"type": "picture", "downloadCode": "first"},
            {"type": "text", "text": "与右图"}, {"type": "picture", "downloadCode": "second"}]})
        with patch("im_bridge.dingtalk_stream_bot.dingtalk_image", side_effect=self.download) as download:
            finish(self.bot._process(event))
        self.assertEqual(download.call_count, 2)
        ctx = self.agent.contexts[0]
        self.assertEqual(ctx.original_text, "比较左图与右图")
        self.assertEqual([p.type for p in ctx.parts], ["text", "image", "text", "image"])
        self.assertEqual(self.colors(ctx), [(255, 0, 0), (0, 0, 255)])
        self.assertEqual(ctx.sender_id, "friend")
        self.assertEqual(ctx.bot_instance, "bot")
        self.assertNotIn("downloadCode", str(ctx.parts))
        self.bot.sender.reply_to_group_message.assert_called_once_with("group", "message", "已查看图片")

    def test_stream_denied_duplicate_and_restart_do_not_download(self):
        policy = self.router.desktop_store.policy("dingtalk")
        policy["group_mode"] = "deny"
        self.router.desktop_store.save_policy("dingtalk", policy)
        with patch("im_bridge.dingtalk_stream_bot.dingtalk_image", side_effect=self.download) as download:
            finish(self.bot._process(self.event()))
            download.assert_not_called()
            self.assertEqual(self.router.desktop_store.conversations(), [])
            policy["group_mode"] = "all"
            self.router.desktop_store.save_policy("dingtalk", policy)
            finish(self.bot._process(self.event()))
            finish(self.bot._process(self.event()))
            self.bot.router = self.new_router()
            finish(self.bot._process(self.event()))
            self.assertEqual(download.call_count, 1)
            self.assertEqual(len(self.agent.contexts), 1)

    def test_stream_missing_code_and_failed_download_do_not_silently_drop_image(self):
        for index, content in enumerate(({"richText": [{"type": "text", "text": "看看"},
                                                      {"type": "picture"}]},
                                         {"richText": [{"type": "text", "text": "看看"},
                                                       {"type": "picture", "downloadCode": "bad"}]})):
            with patch("im_bridge.dingtalk_stream_bot.dingtalk_image", side_effect=ValueError("private URL omitted")):
                finish(self.bot._process(self.event(msgId=str(index), msgtype="richText", content=content)))
        self.assertEqual(self.agent.contexts, [])
        self.assertEqual(self.bot.sender.reply_to_group_message.call_count, 2)
        self.assertNotIn("private URL", str(self.bot.sender.reply_to_group_message.call_args))
        self.assertIn("没有调用模型", self.bot.sender.reply_to_group_message.call_args.args[2])

    def test_stream_fifth_image_rejects_before_any_download(self):
        content = {"richText": [{"type": "picture", "downloadCode": str(i)} for i in range(5)]}
        with patch("im_bridge.dingtalk_stream_bot.dingtalk_image") as download:
            finish(self.bot._process(self.event(msgtype="richText", content=content)))
        download.assert_not_called()
        self.assertEqual(self.agent.contexts, [])

    def personal(self):
        rule = PersonalReplyRule("personal", "测试群", "corp:owner", "owner", "账号本人", "owner-open")
        self.config.dingtalk.personal_reply_rules = [rule]
        bot = PersonalReplyBot(self.config.dingtalk, self.router, self.temp.name, [rule])
        bot._verify_owner = Mock()
        bot._acknowledge = Mock()
        bot._dws_run_bounded = lambda args, deadline: bot._dws_run(args, timeout=15)
        return bot

    def personal_event(self, **values):
        return dict(type=AT_EVENT, conversation_id="personal", sender_open_dingtalk_id="friend",
                    message_id="personal-msg", content="比较 ![图一](mediaId=@z) 与 ![图二](mediaId=@a)") | values

    def ref(self, rid, **values):
        return dict(type="mediaId", resourceId=rid, download={"shortcut": "+messages-resource-download",
            "ready": True, "arguments": {"type": "mediaId", "resource-id": rid,
                "message-id": "personal-msg", "open-conversation-id": "personal"}}) | values

    def detail(self, event, refs=None, **values):
        row = dict(messageId=event["message_id"], conversationId=event["conversation_id"],
                   text=event.get("content", ""), resourceRefs=refs if refs is not None else [self.ref("@a"), self.ref("@z")])
        return json.dumps(dict(messages=[row], messagesComplete=True, failedCount=0, notFoundCount=0) | values)

    def dws_download(self, argv, folder, deadline):
        rid = argv[argv.index("--resource-id") + 1]
        self.assertEqual(argv[argv.index("--message-id") + 1], "personal-msg")
        self.assertEqual(argv[argv.index("--open-conversation-id") + 1], "personal")
        self.assertEqual(argv[argv.index("--profile") + 1], "corp:owner")
        return png("red" if rid == "@z" else "blue"), "attachment", {
            "messageId": "personal-msg", "resourceId": rid, "messageVerified": True}

    def test_personal_images_use_verified_message_profile_and_original_order(self):
        bot, event = self.personal(), self.personal_event()
        bot._dws_run = Mock(side_effect=lambda args, **kw: (0, self.detail(event), "")
                             if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
        with patch("im_bridge.im_attachments.bounded_cli_file", side_effect=self.dws_download) as download:
            finish(bot._handle_event(event))
        self.assertEqual(download.call_count, 2)
        ctx = self.agent.contexts[0]
        self.assertEqual(ctx.reply_as, "账号本人")
        self.assertEqual(ctx.target_session_id, "")
        self.assertEqual(ctx.original_text, event["content"])
        self.assertEqual(self.colors(ctx), [(255, 0, 0), (0, 0, 255)])
        self.assertEqual([p.text for p in ctx.parts if p.type == "text"], ["比较 ", " 与 "])
        replies = [c.args[0] for c in bot._dws_run.call_args_list if c.args[0][1] == "+messages-reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][replies[0].index("--message-id") + 1], event["message_id"])

    def test_personal_file_id_keeps_type_and_parses_document(self):
        bot, event = self.personal(), self.personal_event(content="读取附件")
        ref = self.ref("file-729", type="fileId", name="notes.txt")
        ref["download"]["arguments"]["type"] = "fileId"
        bot._dws_run = Mock(side_effect=lambda args, **kw: (0, self.detail(event, refs=[ref]), "")
            if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
        def download(argv, folder, deadline):
            self.assertEqual(argv[argv.index("--type")+1], "fileId")
            return b"DWS file 729", "attachment", {"messageId":"personal-msg", "resourceId":"file-729", "messageVerified":True}
        with patch("im_bridge.im_attachments.bounded_cli_file", side_effect=download):
            finish(bot._handle_event(event))
        ctx = self.agent.contexts[0]
        part = next(p for p in ctx.parts if p.type == "file")
        self.assertEqual(ctx.document_resolver(part.attachment_id)["text"], "DWS file 729")

    def test_personal_plain_text_is_verified_and_durable_duplicate_skips_query(self):
        bot, event = self.personal(), self.personal_event(content="你好")
        bot._dws_run = Mock(side_effect=lambda args, **kw: (0, self.detail(event, []), "")
                             if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
        with patch("im_bridge.im_attachments.bounded_cli_file") as download:
            finish(bot._handle_event(event))
            bot._seen_msg_ids.clear()
            bot.router = self.new_router()
            finish(bot._handle_event(event))
        download.assert_not_called()
        queries = [c for c in bot._dws_run.call_args_list if c.args[0][1] == "+messages-mget"]
        self.assertEqual(len(queries), 1)
        self.assertEqual(len(self.agent.contexts), 1)

    def test_personal_invalid_scope_does_not_query_or_download(self):
        bot = self.personal()
        bot._dws_run = Mock()
        for values in ({"conversation_id": "wrong"}, {"sender_open_dingtalk_id": "owner-open"},
                       {"message_id": ""}, {"type": "user_im_message_receive_o2o_all"}):
            finish(bot._handle_event(self.personal_event(**values)))
        bot._dws_run.assert_not_called()
        self.assertEqual(self.agent.contexts, [])

    def test_personal_order_unavailable_missing_images_and_cross_message_fail_closed(self):
        for index, (text, refs) in enumerate((
            ("[图片]", [self.ref("@a"), self.ref("@z")]),
            ("[图片]", []),
            ("[图片]", [self.ref("@a", download={"ready": True, "arguments": {}})]),
        )):
            bot, event = self.personal(), self.personal_event(content=text, message_id=f"bad-{index}")
            for ref in refs:
                args = ref.get("download", {}).get("arguments", {})
                if "message-id" in args:
                    args["message-id"] = event["message_id"]
            bot._dws_run = Mock(side_effect=lambda args, **kw: (0, self.detail(event, refs), "")
                                 if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
            with patch("im_bridge.im_attachments.bounded_cli_file") as download:
                finish(bot._handle_event(event))
            download.assert_not_called()
        self.assertEqual(self.agent.contexts, [])

    def test_personal_image_only_event_resolves_original(self):
        bot, event = self.personal(), self.personal_event(content=None)
        row = dict(messageId="personal-msg", conversationId="personal", text="", resourceRefs=[self.ref("@z")])
        bot._dws_run = Mock(side_effect=lambda args, **kw: (0, json.dumps({"messages": [row], "messagesComplete": True}), "")
                             if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
        with patch("im_bridge.im_attachments.bounded_cli_file", side_effect=self.dws_download):
            finish(bot._handle_event(event))
        self.assertEqual(self.colors(self.agent.contexts[0]), [(255, 0, 0)])

    def test_personal_explicit_media_without_refs_never_becomes_plain_text(self):
        for kind in ("image", "file", "media", "picture", "video", "audio"):
            bot, event = self.personal(), self.personal_event(content="平台自定义占位内容", message_id=kind)
            detail = json.loads(self.detail(event, []))
            detail["messages"][0]["messageType"] = kind
            bot._dws_run = Mock(side_effect=lambda args, **kw: (0, json.dumps(detail), "")
                                 if args[1] == "+messages-mget" else (0, '{"success":true}', ""))
            with patch("im_bridge.im_attachments.bounded_cli_file") as download:
                finish(bot._handle_event(event))
            download.assert_not_called()
        self.assertEqual(self.agent.contexts, [])

    def test_personal_static_attachment_error_visible_but_arbitrary_failure_is_not(self):
        bot = self.personal()
        bot._dws_run = Mock(return_value=(0, '{"success":true}', ""))
        reply = OutgoingMessage("图片无法读取，请重新发送原图。", status="failed")
        reply.user_visible_error = True
        with patch.object(self.router, "process", return_value=reply):
            finish(bot._handle_event(self.personal_event()))
        replies = [c for c in bot._dws_run.call_args_list if c.args[0][1] == "+messages-reply"]
        self.assertEqual(len(replies), 1)
        for index, text in enumerate(("internal raw diagnostics", "api_key=private-value")):
            failed = OutgoingMessage(text, status="failed")
            failed.user_visible_error = index == 1
            with patch.object(self.router, "process", return_value=failed):
                finish(bot._handle_event(self.personal_event(message_id=f"failure-{index}")))
        replies = [c for c in bot._dws_run.call_args_list if c.args[0][1] == "+messages-reply"]
        self.assertEqual(len(replies), 1)

    def test_old_dws_deep_path_defers_download_until_router_acl(self):
        bot = DingTalkBot(self.config.dingtalk, self.router, self.temp.name)
        bot._react_status = Mock()
        bot._send_reply = Mock()
        bot._dws_run = Mock()
        policy = self.router.desktop_store.policy("dingtalk")
        policy["group_mode"] = "deny"
        self.router.desktop_store.save_policy("dingtalk", policy)
        with patch.object(bot, "_download_media") as legacy:
            finish(bot._handle_event(self.personal_event(conversation_id="group")))
        legacy.assert_not_called()
        bot._dws_run.assert_not_called()

    def test_feishu_nested_post_images_preserve_order_without_user_url_download(self):
        bot = FeishuBot(self.config.feishu, self.router, self.temp.name)
        bot._send_reply = Mock()
        event = {"type": "im.message.receive_v1", "data": {"message": {
            "message_type": "post", "message_id": "feishu-msg", "chat_id": "feishu-group", "chat_type": "group",
            "mentions": [{"id": "bot"}], "content": json.dumps({"zh_cn": {"title": "看图", "content": [
                [{"tag": "text", "text": "第一张"}, {"tag": "img", "image_key": "first"}],
                [{"tag": "a", "text": "链接", "href": "http://127.0.0.1/secret"},
                 {"tag": "img", "image_key": "second"}]]}})}, "sender": {"sender_id": {"open_id": "friend"}}}}
        def download(argv, folder, deadline):
            key = argv[argv.index("--file-key") + 1]
            self.assertEqual(argv[argv.index("--message-id") + 1], "feishu-msg")
            self.assertNotIn("http://127.0.0.1/secret", argv)
            return png("red" if key == "first" else "blue"), "attachment.png", {}
        with patch("im_bridge.feishu_bot.bounded_cli_file", side_effect=download) as fetch:
            finish(bot._handle_event(event))
            finish(bot._handle_event(event))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.colors(self.agent.contexts[0]), [(255, 0, 0), (0, 0, 255)])
        self.assertEqual(len(self.agent.contexts), 1)


class BoundedDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_cli_file_limit_timeout_and_cleanup(self):
        argv = [sys.executable, "-c", "from pathlib import Path; Path('attachment').write_bytes(b'abc'); print('{}')"]
        data, name, result = bounded_cli_file(argv, self.temp.name, time.monotonic() + 2)
        self.assertEqual((data, name, result), (b"abc", "attachment", {}))
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        with patch("im_bridge.im_attachments.MAX_BYTES", 16):
            with self.assertRaises(AttachmentError):
                bounded_cli_file([sys.executable, "-c", "with open('attachment','wb') as f: f.write(b'x'*64)\nprint('{}')"],
                                 self.temp.name, time.monotonic() + 2)
        with self.assertRaises(AttachmentError):
            bounded_cli_file([sys.executable, "-c", "import time; time.sleep(5)"],
                             self.temp.name, time.monotonic() + .05)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_cli_does_not_read_symlink_or_multiple_outputs(self):
        for script in ("from pathlib import Path; Path('attachment').symlink_to('/etc/passwd'); print('{}')",
                       "from pathlib import Path; Path('a').write_text('a'); Path('b').write_text('b'); print('{}')"):
            with self.assertRaises(AttachmentError):
                bounded_cli_file([sys.executable, "-c", script], self.temp.name, time.monotonic() + 2)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_http_worker_deadline_kills_process_and_keeps_credentials_out_of_argv(self):
        sender = Mock(robot_code="bot", _access_token="test-key-private", _token_expires=time.time() + 600)
        actual_popen, processes = subprocess.Popen, []
        def spawn(argv, **kwargs):
            self.assertNotIn("test-key-private", str(argv))
            child = actual_popen([sys.executable, "-c", "import time; time.sleep(5)"], **kwargs)
            processes.append(child)
            return child
        with patch("im_bridge.im_attachments.subprocess.Popen", side_effect=spawn):
            with self.assertRaises(AttachmentError):
                dingtalk_image(sender, {"download_code": "test-code"}, time.monotonic() + .05)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdout.closed)

    def test_metadata_cli_is_bounded_in_time_and_output(self):
        rc, out, _ = bounded_cli_read([sys.executable, "-c", "print('{}')"], time.monotonic() + 2)
        self.assertEqual((rc, out.strip()), (0, "{}"))
        for script, timeout in (("import time; time.sleep(5)", .05),
                                ("import sys; sys.stdout.write('x'*(2*1024*1024))", 2)):
            with self.assertRaises(AttachmentError):
                bounded_cli_read([sys.executable, "-c", script], time.monotonic() + timeout)

    def test_loader_shares_deadline_stable_keys_and_total_byte_limit(self):
        router = Mock()
        router.attachment_store.upload.return_value = {"attachment_id": "opaque"}
        deadlines = []
        def fetch(spec, deadline):
            deadlines.append(deadline)
            return b"12345", "attachment", None
        load = image_loader(router, "message-identity", [text_part("看看"),
            {"type": "image"}, {"type": "image"}, {"type": "image"}], fetch)
        with patch("im_bridge.im_attachments.MAX_TOTAL_BYTES", 10):
            with self.assertRaises(AttachmentError):
                load("cid")
        self.assertEqual(len(set(deadlines)), 1)
        self.assertEqual(router.attachment_store.upload.call_count, 2)
        keys = [call.args[3] for call in router.attachment_store.upload.call_args_list]
        router.attachment_store.upload.reset_mock()
        with patch("im_bridge.im_attachments.MAX_TOTAL_BYTES", 10):
            with self.assertRaises(AttachmentError):
                load("cid")
        self.assertEqual(keys, [call.args[3] for call in router.attachment_store.upload.call_args_list])

    def test_loader_respects_configured_and_router_absolute_deadlines(self):
        router = Mock()
        router.config.agent.deepagents.turn_timeout_seconds = 2
        router.attachment_store.upload.return_value = {"attachment_id": "opaque"}
        download = Mock(return_value=(b"x", "attachment", None))
        load = image_loader(router, "message", [{"type": "image"}], download)
        with patch("im_bridge.im_attachments.time.monotonic", return_value=100):
            load("cid")
            self.assertEqual(download.call_args.args[1], 102)
            load("cid", deadline=101)
            self.assertEqual(download.call_args.args[1], 101)
            with self.assertRaises(AttachmentError):
                load("cid", deadline=99)
        self.assertEqual(download.call_count, 2)

    def test_dingtalk_only_platform_signed_https_url_and_no_redirects(self):
        params = dict(access_token="test-only", robot_code="bot", download_code="code", timeout=2)
        for url, valid in [("https://img.dingtalk.com/a?signed=private", True),
                           ("http://img.dingtalk.com/a", False), ("https://127.0.0.1/a", False),
                           ("https://dingtalk.com.attacker.test/a", False),
                           ("https://user:pass@img.dingtalk.com/a", False),
                           ("https://img.dingtalk.com:8000/a", False)]:
            gets = []
            def handle(request):
                if request.method == "POST":
                    return httpx.Response(200, json={"downloadUrl": url})
                gets.append(request)
                self.assertEqual(request.url.host, "8.8.8.8")
                self.assertEqual(request.headers["host"], "img.dingtalk.com")
                self.assertEqual(request.extensions["sni_hostname"], "img.dingtalk.com")
                self.assertNotIn("x-acs-dingtalk-access-token", request.headers)
                return httpx.Response(200, content=png("red"), headers={"content-type": "image/png"})
            client = httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=False)
            with patch("im_bridge.im_attachment_http.httpx.Client", return_value=client), patch(
                    "im_bridge.im_attachment_http.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
                if valid:
                    self.assertEqual(fetch_image(params), (png("red"), "image/png"))
                else:
                    with self.assertRaises(ValueError):
                        fetch_image(params)
            self.assertEqual(len(gets), int(valid))

    def test_dingtalk_stream_size_limit_and_missing_code(self):
        sender = Mock(robot_code="bot")
        def handle(request):
            if request.method == "POST":
                return httpx.Response(200, json={"downloadUrl": "https://img.dingtalk.com/a"})
            return httpx.Response(200, content=b"123456789")
        client = httpx.Client(transport=httpx.MockTransport(handle))
        with patch("im_bridge.im_attachment_http.httpx.Client", return_value=client) as constructor, patch(
                "im_bridge.im_attachment_http.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]), patch(
                "im_bridge.im_attachment_http.MAX_BYTES", 8):
            with self.assertRaises(AttachmentError):
                dingtalk_image(sender, {}, time.monotonic() + 2)
            constructor.assert_not_called()
            with self.assertRaises(ValueError):
                fetch_image(dict(access_token="test-only", robot_code="bot", download_code="code", timeout=2))

    def test_http_worker_rejects_private_dns_redirects_and_large_metadata(self):
        params = dict(access_token="test-only", robot_code="bot", download_code="code", timeout=2)
        for mode in ("private", "redirect", "metadata"):
            calls = []
            def handle(request):
                calls.append(request)
                if request.method == "POST":
                    return httpx.Response(200, json={"downloadUrl": "https://img.dingtalk.com/a", "padding": "x" * (70000 if mode == "metadata" else 0)})
                return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
            client = httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=False)
            ip = "127.0.0.1" if mode == "private" else "8.8.8.8"
            with patch("im_bridge.im_attachment_http.httpx.Client", return_value=client), patch(
                    "im_bridge.im_attachment_http.socket.getaddrinfo", return_value=[(2, 1, 6, "", (ip, 443))]):
                with self.assertRaises((ValueError, httpx.HTTPStatusError)):
                    fetch_image(params)
            self.assertEqual(len(calls), 2 if mode == "redirect" else 1)


if __name__ == "__main__":
    unittest.main()
