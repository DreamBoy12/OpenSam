"""Temporary databases, deterministic platform fakes, and crash-window checks."""
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.delivery_outbox import DeliveryError, OutboxStore
from im_bridge.delivery_sender import DeliveryOutcome
from im_bridge.delivery_worker import DeliveryWorker
from im_bridge.engineering_store import EngineeringStore, ExecutionBinding
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import ReceptionStore, TurnOwner
from im_bridge.session_registry import SessionRegistry


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.config=Config(session=SessionConfig(db_path=str(Path(self.tmp.name)/"sessions.db")))
        self.config.dingtalk.profile="test-corp:test-user"
        self.reception=ReceptionStore(self.config)
        self.engineering=EngineeringStore(self.config,self.reception)
        self.registry=SessionRegistry(self.config.session.db_path); self.addCleanup(self.registry.close)
        self.registry.register_project("project","合成项目",self.tmp.name)
        self.target=self.registry.register_session("project","device","codex","",self.tmp.name)
        self.outbox=OutboxStore(self.config)
        self.counter=0

    def running(self, platform="dingtalk"):
        self.counter+=1
        bot="dws" if platform=="dingtalk" else "desktop"
        msg=IncomingMessage(platform,"检查项目","text","chat","actor",platform_msg_id=str(self.counter),bot_instance=bot,
                            history_conversation_id="chat",is_direct=False)
        turn=self.reception.claim(self.reception.accept(msg)["turn_id"],TurnOwner.current())
        session=self.registry.ensure_engineering_session(turn["turn_id"],"chat",self.target.session_id,"actor")
        binding=ExecutionBinding(session.session_id,session.project_id,session.device_id,session.working_dir,
                                 actor_id="actor",target_session_id=self.target.session_id)
        request={"schema_version":1,"conversation_id":"chat","source_message_key":turn["source_message_key"],
                 "source_message_keys":[turn["source_message_key"]],"original_text":"检查项目","facts":[],"constraints":[],
                 "acceptance":[],"attachment_refs":[],"attachment_ids":[],"model_summary":{"goal":"检查","context":"只读"}}
        job=self.engineering.submit(turn,request,binding=binding,tool_call_id="call")
        claim=self.engineering.claim_for_execution(job["job_id"],TurnOwner.current(),execution_lock_held=True)
        return self.engineering.mark_launch_intent(claim)

    def completed(self,text="已检查项目。",platform="dingtalk"):
        return self.engineering.complete(self.running(platform),AgentResult(True,text=text))

    def test_result_outbox_atomic_rollback_and_replay(self):
        running=self.running()
        with self.reception.connect() as db:
            db.execute("CREATE TRIGGER block_delivery BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(Exception):self.engineering.complete(running,AgentResult(True,text="结果"))
        self.assertIsNone(self.engineering.result(running["job_id"]))
        self.assertEqual(self.engineering.get(running["job_id"])["status"],"running")
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_events WHERE kind='job.result'").fetchone()[0],0)
            db.execute("DROP TRIGGER block_delivery")
        self.engineering.complete(running,AgentResult(True,text="结果"))
        self.engineering.complete(running,AgentResult(True,text="重放不能改正文"))
        self.assertEqual(len(self.outbox.for_job(running["job_id"])),1)

    def test_desktop_locally_delivered_with_no_pending_send(self):
        job=self.completed(platform="desktop")
        rows=self.outbox.for_job(job["job_id"],"chat")
        self.assertEqual(rows[0]["status"],"sent")
        self.assertEqual(rows[0]["receipt"],{"kind":"local_history","accepted":True})
        self.assertIsNone(self.outbox.claim())
        self.assertEqual(self.outbox.for_job(job["job_id"],"other"),[])

    def test_missing_identity_fails_delivery_without_undoing_job(self):
        self.config.dingtalk.profile=""
        job=self.completed()
        self.assertEqual(job["status"],"succeeded")
        row=self.outbox.for_job(job["job_id"])[0]
        self.assertEqual((row["status"],row["error_code"]),("failed","identity_unverified"))

    def test_ordered_stable_parts_only_release_after_prior_sent(self):
        job=self.completed("连续正文"*1600)
        rows=self.outbox.for_job(job["job_id"])
        self.assertGreater(len(rows),2)
        self.assertEqual("".join(r["payload_text"] for r in rows),self.engineering.result(job["job_id"])["public_result"]["text"])
        self.assertEqual(len({r["idempotency_key"] for r in rows}),len(rows))
        first=self.outbox.claim(); self.assertEqual(first["part_index"],0)
        self.assertIsNone(self.outbox.claim())
        self.outbox.mark_invoked(first)
        self.outbox.finish(first,DeliveryOutcome("sent",receipt={"kind":"message","accepted":True,"message_id":"sent"}))
        self.assertEqual(self.outbox.claim()["part_index"],1)

    def test_two_process_like_stores_cannot_claim_same_part(self):
        self.completed()
        other=OutboxStore(self.config); claims=[]; barrier=threading.Barrier(2)
        def claim(store):barrier.wait(); claims.append(store.claim())
        threads=[threading.Thread(target=claim,args=(store,)) for store in (self.outbox,other)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(2)
        self.assertEqual(sum(value is not None for value in claims),1)

    def test_real_processes_claim_once_without_platform_calls(self):
        self.completed()
        script="""import json,sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.delivery_outbox import OutboxStore
store=OutboxStore(Config(session=SessionConfig(db_path=sys.argv[1])))
claim=store.claim()
print(json.dumps(claim['delivery_id'] if claim else None))
"""
        children=[subprocess.Popen([sys.executable,"-c",script,self.config.session.db_path],
                                   stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]
        values=[]
        for child in children:
            out,err=child.communicate(timeout=10)
            self.assertEqual(child.returncode,0,err); values.append(json.loads(out))
        self.assertEqual(sum(value is not None for value in values),1)

    def test_real_sender_exit_after_invoke_recovers_unknown(self):
        job=self.completed()
        script="""import sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.delivery_outbox import OutboxStore
store=OutboxStore(Config(session=SessionConfig(db_path=sys.argv[1])))
claim=store.claim()
store.mark_invoked(claim)
"""
        result=subprocess.run([sys.executable,"-c",script,self.config.session.db_path],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(self.outbox.recover(),1)
        self.assertEqual(self.outbox.for_job(job["job_id"])[0]["status"],"unknown")
        self.assertIsNone(self.outbox.claim())

    def test_dead_owner_before_invoke_reclaim_but_after_invoke_unknown(self):
        self.completed()
        old=self.outbox.claim(TurnOwner("old",99999999,"gone"))
        with patch("im_bridge.delivery_outbox._owner_dead",return_value=False):self.assertEqual(self.outbox.recover(),0)
        with patch("im_bridge.delivery_outbox._owner_dead",return_value=True):self.assertEqual(self.outbox.recover(),1)
        new=self.outbox.claim(TurnOwner("new",99999998,"gone"))
        self.assertEqual(new["owner_epoch"],old["owner_epoch"]+1)
        with self.assertRaises(DeliveryError):self.outbox.mark_invoked(old)
        self.outbox.mark_invoked(new)
        with patch("im_bridge.delivery_outbox._owner_dead",return_value=True):self.assertEqual(self.outbox.recover(),1)
        self.assertEqual(self.outbox.get(new["delivery_id"])["status"],"unknown")
        self.assertIsNone(self.outbox.claim())

    def test_unknown_blocks_later_parts_and_no_retry(self):
        self.completed("多段"*1600)
        claim=self.outbox.claim(); self.outbox.mark_invoked(claim)
        self.outbox.finish(claim,DeliveryOutcome("unknown","transport_after_invoke"))
        self.assertIsNone(self.outbox.claim())
        self.assertEqual(self.outbox.recover(),0)

    def test_retry_requires_affirmative_non_send_evidence(self):
        self.completed()
        claim=self.outbox.claim(); self.outbox.mark_invoked(claim)
        self.outbox.finish(claim,DeliveryOutcome("retry","timeout"))
        self.assertEqual(self.outbox.get(claim["delivery_id"])["status"],"unknown")

    def test_definite_retries_are_bounded(self):
        self.completed()
        for index in range(3):
            claim=self.outbox.claim()
            self.outbox.finish(claim,DeliveryOutcome("retry","authentication_unavailable",definitely_not_sent=True))
            row=self.outbox.get(claim["delivery_id"])
            self.assertEqual(row["status"],"pending" if index<2 else "failed")
            with self.outbox.connect() as db:db.execute("UPDATE delivery_outbox SET next_attempt_at=0")
        self.assertEqual(row["error_code"],"retry_exhausted")
        self.assertIsNone(self.outbox.claim())

    def test_receipts_reject_tokens_and_arbitrary_diagnostics(self):
        self.completed(); claim=self.outbox.claim(); self.outbox.mark_invoked(claim)
        for receipt in ({"accessToken":"synthetic"},{"kind":"message","accepted":True,"message_id":"api_key=synthetic-secret"}):
            with self.assertRaises(DeliveryError):self.outbox.finish(claim,DeliveryOutcome("sent",receipt=receipt))
        with self.assertRaises(DeliveryError):self.outbox.finish(claim,DeliveryOutcome("sent"))

    def test_persisted_route_and_payload_tampering_blocked(self):
        self.completed(); claim=self.outbox.claim()
        self.assertEqual(self.outbox.source(claim)["text"],"检查项目")
        bad=claim|{"route":claim["route"]|{"chat_id":"other"}}
        with self.assertRaises(DeliveryError):self.outbox.source(bad)
        bad=claim|{"payload_text":"改变","payload_hash":hashlib.sha256("改变".encode()).hexdigest()}
        with self.assertRaises(DeliveryError):self.outbox.source(bad)

    def test_worker_persists_invoke_before_sender_and_ack_after(self):
        self.completed(); sender=Mock()
        def send(claim,source,*,before_invoke):
            self.assertEqual(self.outbox.get(claim["delivery_id"])["status"],"sending")
            before_invoke()
            self.assertIsNotNone(self.outbox.get(claim["delivery_id"])["invoked_at"])
            return DeliveryOutcome("sent",receipt={"kind":"message","accepted":True,"message_id":"sent"})
        sender.send.side_effect=send
        worker=DeliveryWorker(self.config,store=self.outbox,sender=sender)
        self.assertTrue(worker.run_once()); self.assertFalse(worker.run_once())
        sender.send.assert_called_once()

    def test_worker_unexpected_failure_after_invoke_is_unknown(self):
        job=self.completed(); sender=Mock()
        def send(claim,source,*,before_invoke):before_invoke(); raise RuntimeError("private diagnostic")
        sender.send.side_effect=send
        worker=DeliveryWorker(self.config,store=self.outbox,sender=sender)
        worker.run_once()
        self.assertEqual(self.outbox.for_job(job["job_id"])[0]["status"],"unknown")
        self.assertFalse(worker.run_once()); sender.send.assert_called_once()

    def test_worker_stop_prevents_claim(self):
        self.completed(); sender=Mock()
        worker=DeliveryWorker(self.config,store=self.outbox,sender=sender)
        worker.stop(); self.assertFalse(worker.run_once())
        sender.stop.assert_called_once(); sender.send.assert_not_called()

    def test_worker_invalid_receipt_does_not_leave_live_owner_stuck(self):
        job=self.completed(); sender=Mock()
        def send(claim,source,*,before_invoke):
            before_invoke()
            return DeliveryOutcome("sent",receipt={"accepted":True,"accessToken":"synthetic"})
        sender.send.side_effect=send
        worker=DeliveryWorker(self.config,store=self.outbox,sender=sender)
        self.assertTrue(worker.run_once())
        self.assertEqual(self.outbox.for_job(job["job_id"])[0]["status"],"unknown")
        self.assertFalse(worker.run_once())

    def test_result_commit_retry_does_not_send_again(self):
        job=self.completed(); sender=Mock()
        def send(claim,source,*,before_invoke):
            before_invoke()
            return DeliveryOutcome("sent",receipt={"accepted":True,"message_id":"sent"})
        sender.send.side_effect=send
        worker=DeliveryWorker(self.config,store=self.outbox,sender=sender)
        with patch.object(self.outbox,"finish",side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):worker.run_once()
        self.assertTrue(worker.run_once())
        sender.send.assert_called_once()
        self.assertEqual(self.outbox.for_job(job["job_id"])[0]["status"],"sent")


if __name__=="__main__":unittest.main()
