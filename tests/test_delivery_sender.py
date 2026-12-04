"""Platform fixtures only: no live credentials, chat reads, or message writes."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from im_bridge.config_loader import Config, load_config
from im_bridge.delivery_sender import BoundedTransport, EngineeringResultSender, TransportFailure, identity_ref


class DeliverySenderTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.cfg.dingtalk.profile = "test-corp:test-user"
        self.cfg.feishu.profile = "test-app"
        self.transport = Mock()
        self.allows = Mock(return_value=True)
        self.sender = EngineeringResultSender(self.cfg, allows=self.allows, transport=self.transport)
        self.invoke = Mock()

    def source(self, platform="dingtalk", direct=False):
        bot = self.cfg.dingtalk.dws_path if platform=="dingtalk" else self.cfg.feishu.cli_path
        if platform=="dingtalk" and self.cfg.dingtalk.mode=="stream":
            bot = self.cfg.dingtalk.robot_code or self.cfg.dingtalk.app_key
        return dict(platform=platform, bot_instance=bot, chat_id="original-chat", sender_id="original-user",
                    sender_corp_id="test-corp", is_direct=direct, platform_msg_id="original-message", text="检查项目")

    def send(self, source=None, claim=None):
        source = source or self.source()
        claim = claim or dict(identity_ref=identity_ref(self.cfg, source), payload_text="合成工程结果", idempotency_key="a"*48)
        return self.sender.send(claim, source, before_invoke=self.invoke)

    def test_dws_receipt_requires_message_not_exit_code(self):
        self.transport.cli.return_value = (0, "{}", "")
        self.assertEqual(self.send().status, "unknown")
        self.invoke.assert_called_once()
        self.transport.cli.assert_called_once()

    def test_dws_fixed_target_and_idempotent_key(self):
        self.transport.cli.return_value = (0, json.dumps({"success":True,"openMessageId":"sent-id","openConversationId":"original-chat"}), "")
        outcome = self.send()
        self.assertEqual(outcome.status, "sent")
        self.assertEqual(outcome.receipt["message_id"], "sent-id")
        argv = self.transport.cli.call_args.args[0]
        self.assertIn("original-chat", argv)
        self.assertIn("a"*48, argv)
        self.assertEqual(argv[:3], ["dws","--profile","test-corp:test-user"])

    def test_pending_task_retained_as_unknown_not_sent(self):
        self.transport.cli.return_value = (0, json.dumps({"success":True,"result":{"openTaskId":"task-id"}}), "")
        outcome = self.send()
        self.assertEqual(outcome.status, "unknown")
        self.assertEqual(outcome.receipt["open_task_id"], "task-id")
        self.transport.cli.assert_called_once()

    def test_profile_change_disabled_personal_and_acl_fail_without_send(self):
        source = self.source()
        claim = dict(identity_ref=identity_ref(self.cfg, source), payload_text="结果", idempotency_key="a"*48)
        self.cfg.dingtalk.profile = "another-profile"
        self.assertEqual(self.send(source, claim).error_code, "identity_changed")
        self.cfg.dingtalk.profile = "test-corp:test-user"
        self.allows.return_value = False
        self.assertEqual(self.send(source, claim).error_code, "access_revoked")
        self.cfg.dingtalk.enabled = False
        self.assertEqual(self.send(source, claim).error_code, "identity_changed")
        source["bot_instance"] = "dws-personal:owner"
        self.assertEqual(self.send(source, claim).status, "failed")
        self.transport.cli.assert_not_called()
        self.invoke.assert_not_called()

    def test_no_ambient_cli_profile(self):
        self.cfg.dingtalk.profile = ""
        self.cfg.feishu.profile = ""
        self.assertEqual(identity_ref(self.cfg, self.source()), "")
        self.assertEqual(identity_ref(self.cfg, self.source("feishu")), "")

    def test_stream_group_resolves_same_original_before_quote(self):
        self.cfg.dingtalk.mode="stream"; self.cfg.dingtalk.robot_code="robot"
        self.transport.cli.side_effect = [(0,json.dumps({"messages":[{"messageId":"original-message","conversationId":"original-chat","senderId":"author"}]}),""),
                                         (0,json.dumps({"success":True,"result":{"processQueryKey":"process-key"}}),"")]
        outcome = self.send()
        self.assertEqual(outcome.status,"sent")
        argv = self.transport.cli.call_args_list[1].args[0]
        self.assertIn("send-by-bot",argv); self.assertIn("--reply",argv); self.assertIn("author",argv)
        self.assertEqual(self.transport.cli.call_args_list[0].args[1], self.transport.cli.call_args_list[1].args[1])
        self.invoke.assert_called_once()

    def test_stream_group_wrong_source_never_invokes(self):
        self.cfg.dingtalk.mode="stream"; self.cfg.dingtalk.robot_code="robot"
        self.transport.cli.return_value = (0,json.dumps({"messages":[{"messageId":"other","conversationId":"original-chat","senderId":"author"}]}),"")
        self.assertEqual(self.send().status,"failed")
        self.invoke.assert_not_called()
        self.transport.cli.assert_called_once()

    def test_stream_dm_token_request_local_no_invented_ttl(self):
        self.cfg.dingtalk.mode="stream"; self.cfg.dingtalk.robot_code="robot"
        self.cfg.dingtalk.app_key="synthetic-app"; self.cfg.dingtalk.app_secret="synthetic-only"
        self.transport.http.side_effect=[(200,{"accessToken":"synthetic-bearer"}),(200,{"processQueryKey":"accepted"}),
                                        (200,{"accessToken":"synthetic-bearer-two"}),(200,{"processQueryKey":"accepted-two"})]
        self.assertEqual(self.send(self.source(direct=True)).status,"sent")
        self.assertEqual(self.send(self.source(direct=True)).status,"sent")
        self.assertEqual(self.transport.http.call_count,4)
        request = self.transport.http.call_args_list[1].args[0]
        self.assertEqual(request["json"]["userIds"],["original-user"])
        self.assertIn("检查项目",request["json"]["msgParam"])

    def test_http_after_invoke_timeout_is_unknown_no_fallback(self):
        self.cfg.dingtalk.mode="stream"; self.cfg.dingtalk.robot_code="robot"
        self.transport.http.side_effect=[(200,{"accessToken":"synthetic"}),TransportFailure()]
        self.assertEqual(self.send(self.source(direct=True)).status,"unknown")
        self.transport.cli.assert_not_called()
        self.assertEqual(self.transport.http.call_count,2)

    def test_stream_dm_filtered_recipient_not_marked_sent(self):
        self.cfg.dingtalk.mode="stream"; self.cfg.dingtalk.robot_code="robot"
        self.transport.http.side_effect=[(200,{"accessToken":"synthetic"}),
                                        (200,{"processQueryKey":"key","filteredStaffIdList":["original-user"]})]
        self.assertEqual(self.send(self.source(direct=True)).status,"unknown")

    def test_safe_before_send_error_retries_but_nonzero_after_send_unknown(self):
        self.transport.cli.side_effect=TransportFailure(before_spawn=True)
        result=self.send(); self.assertEqual(result.status,"retry"); self.assertTrue(result.definitely_not_sent)
        self.transport.cli.side_effect=None; self.transport.cli.return_value=(1,"","arbitrary secret diagnostics")
        result=self.send(); self.assertEqual(result.status,"unknown"); self.assertNotIn("diagnostics",str(result))

    def test_webhook_requires_binding_and_snapshot_rejects_token_rotation(self):
        self.cfg.dingtalk.webhook_token="synthetic-token"
        source=self.source()
        self.assertEqual(identity_ref(self.cfg,source),"")
        self.cfg.dingtalk.webhook_conversation_id="other"
        self.assertEqual(identity_ref(self.cfg,source),"")
        self.cfg.dingtalk.webhook_conversation_id="original-chat"
        ref=identity_ref(self.cfg,source)
        self.assertTrue(ref); self.assertNotIn("synthetic",ref)
        self.transport.http.return_value=(200,{"errcode":0})
        self.assertEqual(self.send().status,"sent")
        self.cfg.dingtalk.webhook_token="rotated"
        self.assertEqual(self.send(source,dict(identity_ref=ref,payload_text="结果",idempotency_key="a"*48)).status,"failed")
        self.transport.http.assert_called_once()

    def test_feishu_native_reply_ack_and_no_fallback_on_timeout(self):
        self.transport.cli.return_value=(0,json.dumps({"ok":True,"identity":"bot","data":{"message_id":"sent","chat_id":"original-chat"}}),"")
        self.assertEqual(self.send(self.source("feishu")).status,"sent")
        argv=self.transport.cli.call_args.args[0]
        self.assertIn("+messages-reply",argv); self.assertIn("original-message",argv); self.assertIn("bot",argv)
        self.transport.cli.side_effect=TransportFailure()
        self.assertEqual(self.send(self.source("feishu")).status,"unknown")
        self.assertEqual(self.transport.cli.call_count,2)

    def test_feishu_wrong_identity_or_chat_is_not_sent(self):
        for identity,chat in (("user","original-chat"),("bot","other-chat")):
            self.transport.cli.return_value=(0,json.dumps({"ok":True,"identity":identity,"data":{"message_id":"sent","chat_id":chat}}),"")
            self.assertEqual(self.send(self.source("feishu")).status,"unknown")

    def test_feishu_http_uses_original_reply_and_structured_content(self):
        self.cfg.feishu.mode="sdk"; self.cfg.feishu.app_id="synthetic-app"
        self.transport.http.side_effect=[(200,{"code":0,"tenant_access_token":"synthetic"}),
                                        (200,{"code":0,"data":{"message_id":"sent","chat_id":"original-chat"}})]
        self.assertEqual(self.send(self.source("feishu")).status,"sent")
        request=self.transport.http.call_args.args[0]
        self.assertTrue(request["url"].endswith("/original-message/reply"))
        self.assertEqual(json.loads(request["json"]["content"]),{"text":"合成工程结果"})

    def test_output_guard_before_invoke(self):
        source=self.source()
        result=self.send(source,dict(identity_ref=identity_ref(self.cfg,source),payload_text="api_key=synthetic-secret",idempotency_key="a"*48))
        self.assertEqual(result.error_code,"unsafe_output")
        self.invoke.assert_not_called()

    def test_webhook_binding_loads_only_from_explicit_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"config.yaml"
            path.write_text("dingtalk:\n  webhook_conversation_id: original-chat\n",encoding="utf-8")
            config=load_config(str(path))
            self.assertEqual(config.dingtalk.webhook_conversation_id,"original-chat")


class BoundedTransportTests(unittest.TestCase):
    def test_deadline_kills_local_child_without_network(self):
        transport=BoundedTransport()
        start=time.monotonic()
        with self.assertRaises(TransportFailure):
            transport.cli([sys.executable,"-c","import time; time.sleep(10)"],time.monotonic()+0.15)
        self.assertLess(time.monotonic()-start,2)
        self.assertIsNone(transport.process)

    def test_stop_interrupts_owned_child_and_does_not_block(self):
        transport=BoundedTransport(); outcomes=[]
        def run():
            try:transport.cli([sys.executable,"-c","import time; time.sleep(10)"],time.monotonic()+30)
            except TransportFailure:outcomes.append("stopped")
        thread=threading.Thread(target=run); thread.start()
        deadline=time.monotonic()+2
        while transport.process is None and time.monotonic()<deadline:time.sleep(.01)
        start=time.monotonic(); transport.stop(); thread.join(2)
        self.assertLess(time.monotonic()-start,2)
        self.assertFalse(thread.is_alive()); self.assertEqual(outcomes,["stopped"])

    def test_large_child_output_is_bounded(self):
        transport=BoundedTransport()
        with self.assertRaises(TransportFailure):
            transport.cli([sys.executable,"-c","print('x'*200000)"],time.monotonic()+2)


if __name__=="__main__":unittest.main()
