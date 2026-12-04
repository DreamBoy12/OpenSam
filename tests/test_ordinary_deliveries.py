import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

if importlib.util.find_spec("langgraph") is None:
    raise unittest.SkipTest("Optional Deep Agents environment required")

from im_bridge.agent_base import AgentResult
from im_bridge.agent_read_model import AgentReadModel, ReadModelNotFound
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.delivery_sender import DeliveryOutcome
from im_bridge.message_router import IncomingMessage, MessageRouter
from im_bridge.reception_dispatcher import dispatch_reply
from im_bridge.reply_runtime import ReplyRuntime
from im_bridge.reply_sender import ReplySender


class Agent:
    name = "synthetic"
    def __init__(self):
        self.calls = 0
        self.answer = "合成答复"
    def execute_reception(self, *args, **kwargs):
        self.calls += 1
        return AgentResult(True, text=self.answer, reception_status="answered")


class Sender:
    def __init__(self):
        self.writes = []
        self.reject = False
    def send(self, claim, source, before_invoke):
        if self.reject and claim["part_kind"] == "markdown":
            return DeliveryOutcome("failed", "file_upload_rejected", definitely_not_sent=True)
        before_invoke()
        self.writes.append((claim["part_kind"], claim["payload_text"]))
        return DeliveryOutcome("sent", receipt={"accepted":True, "kind":"synthetic"})
    def stop(self): pass


class OrdinaryReplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config(session=SessionConfig(enabled=True, db_path=str(Path(tmp.name)/"sessions.db")))
        self.cfg.agent.type = "deepagents"
        self.cfg.codex.cli_working_dir = tmp.name
        self.cfg.dingtalk.mode = "stream"
        self.cfg.dingtalk.robot_code = "synthetic-bot"
        self.agent = Agent()
        self.router = MessageRouter(self.cfg, self.agent)
        self.addCleanup(self.router.registry.close)
        self.addCleanup(self.router.dispatcher.stop)
        self.sender = Sender()
        self.runtime = ReplyRuntime(self.cfg, self.router, ["dingtalk"], sender=self.sender)
        self.router.reply_runtime = self.runtime
        self.message = IncomingMessage("dingtalk", "合成问题", "text", "group", "staff",
                                       bot_instance="synthetic-bot", platform_msg_id="message")
        self.cid = self.router.desktop_store.conversation_id(self.message)
        self.read = AgentReadModel(self.cfg)
        self.legacy = Mock()

    def generate(self):
        dispatch_reply(self.router, self.message, self.legacy).result(5)
        turn = self.runtime.reception.for_message(self.cid, self.cid+":message")
        self.assertEqual(turn["status"], "answered")
        self.legacy.assert_not_called()
        return turn["turn_id"]

    def test_commit_replay_and_local_receipt_write_retry(self):
        tid = self.generate()
        self.generate()
        self.assertEqual(self.agent.calls, 1)
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "pending")
        with self.assertRaises(ReadModelNotFound):
            self.read.reply_deliveries("foreign", tid)
        with patch.object(self.runtime.store, "finish", side_effect=sqlite3.OperationalError("synthetic")):
            with self.assertRaises(sqlite3.OperationalError):
                self.runtime.worker.run_once()
        self.runtime.worker.run_once()
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")
        self.assertEqual(len(self.sender.writes), 1)
        self.generate()
        self.assertFalse(self.runtime.worker.run_once())

    def test_crash_before_model_and_after_claim(self):
        script = """import os,sys
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import ReceptionStore
cfg=Config(session=SessionConfig(db_path=sys.argv[1]));cfg.agent.type='deepagents';cfg.dingtalk.mode='stream';cfg.dingtalk.robot_code='synthetic-bot'
ReceptionStore(cfg).accept(IncomingMessage('dingtalk','合成问题','text','group','staff',bot_instance='synthetic-bot',platform_msg_id='message',durable_reply=True))
os._exit(72)
"""
        self.assertEqual(subprocess.run([sys.executable,"-c",script,self.cfg.session.db_path], timeout=15).returncode,72)
        self.runtime.recover_inputs()
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            turn=self.runtime.reception.for_message(self.cid,self.cid+":message")
            if turn["status"]=="answered": break
            time.sleep(.02)
        self.assertEqual(turn["status"],"answered")
        self.assertEqual(self.agent.calls,1)
        claim_script="""import sys,os
from im_bridge.reply_outbox import ReplyOutbox
from im_bridge.config_loader import Config,SessionConfig
store=ReplyOutbox(Config(session=SessionConfig(db_path=sys.argv[1])))
claim=store.claim()
if sys.argv[2]=='invoked':store.mark_invoked(claim)
os._exit(73)
"""
        for step, status in [("claimed","pending"),("invoked","unknown")]:
            self.assertEqual(subprocess.run([sys.executable,"-c",claim_script,self.cfg.session.db_path,step],timeout=15).returncode,73)
            self.assertEqual(self.runtime.store.recover(),1)
            self.assertEqual(self.read.reply_deliveries(self.cid,turn["turn_id"])["status"],status)
        self.generate()
        self.assertFalse(self.runtime.worker.run_once())
        self.assertEqual(self.sender.writes,[])

    def test_only_proven_file_rejection_falls_back(self):
        self.cfg.server.long_reply_threshold = 2
        tid=self.generate()
        self.sender.reject=True
        while self.runtime.worker.run_once(): pass
        self.assertEqual(len(self.sender.writes),3)
        self.assertEqual(self.sender.writes[-1][1],self.agent.answer)
        self.assertEqual(self.read.reply_deliveries(self.cid,tid)["status"],"sent")

    def test_revoked_acl_and_tampered_steps_never_send(self):
        tid=self.generate()
        transport=Mock()
        self.runtime.worker.sender=ReplySender(self.cfg,allows=lambda *a:False,transport=transport)
        self.runtime.worker.run_once()
        self.assertEqual(self.read.reply_deliveries(self.cid,tid)["items"][0]["error_code"],"access_revoked")
        self.message.platform_msg_id="next"
        dispatch_reply(self.router,self.message,self.legacy).result(5)
        with self.runtime.store.connect() as db:
            db.execute("UPDATE reply_deliveries SET payload_text='forged' WHERE status='pending'")
        self.runtime.worker.run_once()
        self.assertFalse(transport.mock_calls)

    def test_legacy_final_rows_never_backfilled(self):
        self.router.reply_runtime=None
        dispatch_reply(self.router,self.message,self.legacy).result(5)
        self.router.reply_runtime=self.runtime
        self.runtime.recover_inputs()
        dispatch_reply(self.router,self.message,self.legacy).result(5)
        self.assertFalse(self.runtime.worker.run_once())
        self.assertEqual(self.agent.calls,1)

    def test_atomic_outbox_failure_does_not_publish_answer(self):
        with self.runtime.store.connect() as db:
            db.execute("CREATE TRIGGER inject BEFORE INSERT ON reply_deliveries BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        dispatch_reply(self.router, self.message, self.legacy).result(5)
        turn = self.runtime.reception.for_message(self.cid, self.cid+":message")
        self.assertEqual(turn["status"], "needs_reconciliation")
        with self.runtime.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_messages WHERE role='assistant'").fetchone()[0], 0)
        self.legacy.assert_not_called()

    def test_new_process_before_platform_invocation_reuses_saved_answer(self):
        tid = self.generate()
        replacement = ReplyRuntime(self.cfg, self.router, ["dingtalk"], sender=self.sender)
        replacement.worker.run_once()
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")
        self.assertEqual(self.sender.writes, [("text", self.agent.answer)])
        self.assertEqual(self.agent.calls, 1)

    def test_ambiguous_file_never_triggers_text_fallback(self):
        self.cfg.server.long_reply_threshold = 2
        tid = self.generate()
        self.runtime.worker.run_once()
        def timeout_after_write(claim, source, before_invoke):
            before_invoke()
            raise TimeoutError()
        self.runtime.worker.sender.send = timeout_after_write
        self.runtime.worker.run_once()
        self.assertFalse(self.runtime.worker.run_once())
        status = self.read.reply_deliveries(self.cid, tid)
        self.assertEqual([r["status"] for r in status["items"]], ["sent", "unknown"])

    def test_stream_group_still_quotes_original(self):
        tid = self.generate()
        transport = Mock()
        transport.cli.side_effect = [
            (0, '{"messages":[{"messageId":"message","conversationId":"group","senderId":"sender"}]}', ""),
            (0, '{"success":true,"result":{"processQueryKey":"ack"}}', "")]
        self.runtime.worker.sender = ReplySender(self.cfg, allows=lambda *args:True, transport=transport)
        self.runtime.worker.run_once()
        args = transport.cli.call_args.args[0]
        self.assertEqual(args[args.index("--reply")+1], "message")
        self.assertEqual(args[args.index("--ref-sender")+1], "sender")
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")

    def test_personal_account_requires_matching_owner_and_native_quote(self):
        from im_bridge.config_loader import PersonalReplyRule
        rule = PersonalReplyRule("group", "group", "corp:owner", "owner", "owner", "open-owner")
        self.cfg.dingtalk.personal_reply_rules = [rule]
        self.message.bot_instance = rule.bot_instance
        self.message.raw = {"type":"user_im_message_receive_at"}
        self.cid = self.router.desktop_store.conversation_id(self.message)
        tid = self.generate()
        transport = Mock()
        transport.cli.side_effect = [
            (0, '{"authenticated":true,"corp_id":"corp","user_id":"owner"}', ""),
            (0, '{"success":true,"result":{"openConversationId":"group","openMessageId":"mid"}}', "")]
        self.runtime.worker.sender = ReplySender(self.cfg, allows=lambda *args:False, transport=transport)
        self.runtime.worker.run_once()
        args = transport.cli.call_args.args[0]
        self.assertEqual(args[args.index("--profile")+1], rule.profile)
        self.assertEqual(args[args.index("--as")+1], "user")
        self.assertEqual(args[args.index("--message-id")+1], self.message.platform_msg_id)
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")

    def test_markdown_step_uploads_saved_text_and_verifies_receipt(self):
        self.cfg.server.long_reply_threshold = 2
        tid = self.generate()
        transport = Mock()
        transport.cli.side_effect = [
            (0, '{"messages":[{"messageId":"message","conversationId":"group","senderId":"sender"}]}', ""),
            (0, '{"success":true,"result":{"processQueryKey":"intro"}}', "")]
        transport.http.side_effect = [(200,{"accessToken":"synthetic"}), (200,{"media_id":"synthetic-media"}),
                                      (200,{"processQueryKey":"file-ack"})]
        self.runtime.worker.sender = ReplySender(self.cfg, allows=lambda *args:True, transport=transport)
        while self.runtime.worker.run_once(): pass
        self.assertEqual(transport.http.call_args_list[1].args[0]["markdown"]["text"], self.agent.answer)
        self.assertEqual(transport.http.call_args_list[-1].args[0]["json"]["openConversationId"],"group")
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")

    def test_feishu_markdown_uses_relative_path_in_its_private_directory(self):
        self.cfg.feishu.mode = "cli"
        self.cfg.feishu.profile = "synthetic-profile"
        self.cfg.server.long_reply_threshold = 2
        self.message.platform = "feishu"
        self.message.bot_instance = self.cfg.feishu.cli_path
        self.cid = self.router.desktop_store.conversation_id(self.message)
        self.runtime.store.channels = ("feishu",)
        tid = self.generate()
        transport = Mock()
        def cli(args, deadline, *, cwd=None):
            if "--file" in args:
                filename = Path(args[args.index("--file")+1])
                self.assertFalse(filename.is_absolute())
                self.assertEqual((Path(cwd)/filename).read_text(), self.agent.answer)
            return 0, '{"ok":true,"identity":"bot","data":{"chat_id":"group","message_id":"mid"}}', ""
        transport.cli.side_effect = cli
        self.runtime.worker.sender = ReplySender(self.cfg, allows=lambda *args:True, transport=transport)
        while self.runtime.worker.run_once(): pass
        self.assertEqual(self.read.reply_deliveries(self.cid, tid)["status"], "sent")

    def test_operator_review_requires_scope_state_and_evidence(self):
        from im_bridge.desktop_agent_api import RecoveryRequest
        from im_bridge.engineering_store import EngineeringStore, EngineeringStoreError
        from im_bridge.recovery import overview, reconcile
        self.generate()
        claim = self.runtime.store.claim()
        self.runtime.store.mark_invoked(claim)
        self.runtime.store.finish(claim, DeliveryOutcome("unknown","missing_receipt"))
        issue = overview(self.read, self.cid)["issues"][0]
        action = RecoveryRequest(kind="reply_delivery", reference=claim["delivery_id"], observed_at=issue["updated_at"],
            action="confirm_not_sent", evidence="已核实合成平台记录", request_id="audit-one")
        store = EngineeringStore(self.cfg)
        with self.assertRaises(EngineeringStoreError):
            reconcile(store,"other-chat",action)
        self.assertEqual(reconcile(store,self.cid,action), reconcile(store,self.cid,action))
        self.assertIsNone(self.runtime.store.claim())
        issue = overview(self.read, self.cid)["issues"][0]
        replay = action.model_copy(update={"action":"retry_not_sent","request_id":"audit-two","observed_at":issue["updated_at"]})
        reconcile(store,self.cid,replay)
        self.assertTrue(self.runtime.worker.run_once())
        self.assertEqual(len(self.sender.writes),1)
        self.assertEqual(len(overview(self.read,self.cid)["history"]),2)
