"""P5 store tests: temporary databases/processes, no model or platform traffic."""
from dataclasses import replace
import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
import uuid

from tests import test_engineering_store as helpers
from im_bridge.agent_base import AgentResult
from im_bridge.engineering_store import EngineeringStore, EngineeringStoreError, ExecutionBinding
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import TurnOwner


class EngineeringQueueTests(unittest.TestCase):
    setUp = helpers.EngineeringStoreTests.setUp
    accepted = helpers.EngineeringStoreTests.accepted
    binding = helpers.EngineeringStoreTests.binding
    request = helpers.EngineeringStoreTests.request
    submit = helpers.EngineeringStoreTests.submit
    claim = helpers.EngineeringStoreTests.claim
    running = helpers.EngineeringStoreTests.running

    def receipt(self, job):
        turn = self.reception.get(job["source_turn_id"])
        self.reception.complete(turn, uuid.uuid4().hex,
            {"status": "engineering_queued", "text": "工程任务已提交", "job_id": job["job_id"]})

    def parent(self):
        job = self.submit()
        self.receipt(job)
        running = self.running(job)
        self.store.observe_native(running, "synthetic-native", self.registry)
        return self.store.get(job["job_id"])

    def update(self, parent, key="update-1", *, finish=True):
        cid = parent["conversation_id"]
        text = f"/continue {parent['job_id']} 合成补充 {key}"
        msg = IncomingMessage("desktop", text, "text", cid, "actor", platform_msg_id=key,
                              history_conversation_id=cid, is_direct=True)
        turn = self.reception.claim(self.reception.accept(msg)["turn_id"], self.owner)
        request = self.request(turn) | {"original_text": text, "continue_job_id": parent["job_id"]}
        update = self.store.queue_context_update(turn, parent["job_id"], request)
        if finish:
            self.reception.complete(turn, uuid.uuid4().hex,
                {"status": "answered", "text": "补充已保存", "context_update_id": update["update_id"]})
        return turn, update

    def continuation_binding(self, update):
        predecessor = self.store.get(update["effective_parent_job_id"])
        return replace(ExecutionBinding(**{k: predecessor[k] for k in ExecutionBinding.__dataclass_fields__}),
            native_session_id=predecessor["native_session_id_observed"], continue_from_job_id=predecessor["job_id"])

    def finish(self, claim):
        return self.store.complete(claim, AgentResult(True, text="合成工程完成", native_session_id="synthetic-native"))

    def slots(self):
        with self.reception.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM execution_slots ORDER BY slot_key")]

    def test_claim_renew_and_completion_share_global_and_session_ownership(self):
        job = self.submit()
        self.assertEqual(self.store.candidate_jobs(), [])
        self.assertFalse(self.store.can_execute(job))
        self.receipt(job)
        self.assertTrue(self.store.can_execute(job))
        claim = self.claim(job)
        self.assertEqual(len(self.slots()), 2)
        self.assertEqual({r["job_id"] for r in self.slots()}, {job["job_id"]})
        renewed = self.store.renew(claim)
        self.assertEqual(renewed["revision"], claim["revision"])
        self.assertEqual({r["lease_until"] for r in self.slots()}, {renewed["lease_until"]})
        self.store.complete(claim, AgentResult(False, error="启动前失败"))
        self.assertEqual(self.slots(), [])
        self.assertEqual([row["job_id"] for row in self.store.projection_candidates()], [job["job_id"]])
        self.assertEqual(self.store.candidate_jobs(), [])
        self.store.project(job["job_id"], self.registry)
        self.assertEqual(self.store.projection_candidates(), [])

    def test_expired_lease_cannot_take_over_live_or_unknown_owner(self):
        claim = self.claim()
        with self.reception.connect() as db:
            db.execute("UPDATE engineering_jobs SET lease_until=0")
            db.execute("UPDATE execution_slots SET lease_until=0")
        with patch("im_bridge.engineering_store._owner_dead", return_value=False):
            with self.assertRaises(EngineeringStoreError):
                self.store.claim_for_execution(claim["job_id"], TurnOwner.current(), recover=True, execution_lock_held=True)
        self.assertEqual(self.store.get(claim["job_id"])["owner_epoch"], claim["owner_epoch"])
        self.assertEqual(len(self.slots()), 2)

    def test_dead_unlaunched_recovery_fences_renew_progress_and_completion(self):
        claim = self.claim(owner=TurnOwner("old", 99999999, "old-start"))
        with patch("im_bridge.engineering_store._owner_dead", return_value=True):
            current = self.store.claim_for_execution(claim["job_id"], self.owner, recover=True, execution_lock_held=True)
        self.assertEqual({s["owner_epoch"] for s in self.slots()}, {current["owner_epoch"]})
        for operation in (lambda: self.store.renew(claim), lambda: self.store.progress(claim, "one", "status", "旧进度"),
                          lambda: self.store.complete(claim, AgentResult(False, error="旧结果")),
                          lambda: self.store.shutdown(claim)):
            with self.assertRaises(EngineeringStoreError):
                operation()
        self.store.progress(current, "current", "status", "合法进度", "api_key=synthetic-secret")
        with self.reception.connect() as db:
            events = db.execute("SELECT payload_json FROM agent_events WHERE kind='job.progress'").fetchall()
        self.assertEqual(len(events), 1)
        self.assertNotIn("synthetic-secret", events[0][0])

    def test_shutdown_releases_only_unlaunched_work_and_retains_uncertain_slot(self):
        claim = self.claim()
        queued = self.store.shutdown(claim)
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(self.slots(), [])
        current = self.store.mark_launch_intent(self.claim(queued))
        unknown = self.store.shutdown(current)
        self.assertEqual(unknown["status"], "needs_reconciliation")
        self.assertEqual({slot["blocked_reason"] for slot in self.slots()}, {"worker_shutdown_unknown"})
        with self.assertRaises(EngineeringStoreError):
            self.store.renew(current)
        with self.assertRaises(EngineeringStoreError):
            self.claim(self.submit(self.accepted("other", "chat-b")))

    def test_missing_or_foreign_slot_blocks_result_without_repair_on_reopen(self):
        claim = self.running()
        with self.reception.connect() as db:
            db.execute("DELETE FROM execution_slots WHERE slot_key='engineering:global'")
        EngineeringStore(self.config)
        self.assertEqual(len(self.slots()), 1)
        with self.assertRaises(EngineeringStoreError):
            self.store.complete(claim, AgentResult(True, text="不可保存"))
        self.assertIsNone(self.store.result(claim["job_id"]))

    def test_outbox_write_failure_rolls_back_result_event_and_slot_release(self):
        claim = self.running()
        with self.reception.connect() as db:
            db.execute("CREATE TRIGGER fail_outbox BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.complete(claim, AgentResult(True, text="合成结果"))
        self.assertIsNone(self.store.result(claim["job_id"]))
        self.assertEqual(self.store.get(claim["job_id"])["status"], "running")
        self.assertEqual(len(self.slots()), 2)
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_events WHERE kind='job.result'").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_outbox")
        self.store.complete(claim, AgentResult(True, text="合成结果"))
        self.store.complete(claim, AgentResult(False, error="不得覆盖"))
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM delivery_outbox").fetchone()[0], 1)
        self.assertEqual(self.slots(), [])

    def test_context_is_durable_idempotent_and_waits_without_changing_running_input(self):
        parent = self.parent()
        original = parent["request"]
        turn, update = self.update(parent)
        replay = self.store.queue_context_update(turn, parent["job_id"], update["request"])
        self.assertEqual(replay["update_id"], update["update_id"])
        self.assertEqual(self.store.get(parent["job_id"])["request"], original)
        self.assertEqual(self.store.ready_context_updates(), [])
        self.assertIsNone(self.store.job_for_turn(turn["turn_id"]))
        foreign = self.accepted("foreign", "chat-b")
        with self.assertRaises(EngineeringStoreError):
            self.store.queue_context_update(foreign, parent["job_id"], self.request(foreign) | {"continue_job_id": parent["job_id"]})
        self.assertIsNone(self.store.context_update(update["update_id"], "chat-b"))
        self.assertEqual(self.store.list_context_updates(parent["job_id"], "chat-b"), [])
        self.assertEqual([u["update_id"] for u in self.store.list_context_updates(parent["job_id"], parent["conversation_id"])], [update["update_id"]])

    def test_context_materialization_preserves_answered_receipt_and_forms_serial_chain(self):
        parent = self.parent()
        first_turn, first_update = self.update(parent, "first")
        second_turn, second_update = self.update(parent, "second")
        self.finish(parent)
        ready = self.store.ready_context_updates()
        self.assertEqual([u["update_id"] for u in ready], [first_update["update_id"]])
        with self.assertRaises(EngineeringStoreError):
            self.store.submit_context_update(ready[0]["update_id"],
                binding=replace(self.continuation_binding(ready[0]), target_session_id="another-target"))
        first = self.store.submit_context_update(ready[0]["update_id"], binding=self.continuation_binding(ready[0]))
        self.assertEqual([u["state"] for u in self.store.list_context_updates(parent["job_id"], parent["conversation_id"])], ["applied", "queued"])
        self.assertEqual(self.store.ready_context_updates(), [])
        self.assertEqual(self.reception.get(first_turn["turn_id"])["status"], "answered")
        self.assertTrue(self.store.can_execute(first))
        self.assertEqual(first["request"]["continue_job_id"], parent["job_id"])
        self.assertEqual(self.store.submit_context_update(ready[0]["update_id"], binding=self.continuation_binding(ready[0]))["job_id"], first["job_id"])
        running = self.running(first)
        self.store.observe_native(running, "synthetic-native", self.registry)
        self.finish(running)
        next_ready = self.store.ready_context_updates()
        self.assertEqual([u["update_id"] for u in next_ready], [second_update["update_id"]])
        self.assertEqual(next_ready[0]["effective_parent_job_id"], first["job_id"])
        second = self.store.submit_context_update(next_ready[0]["update_id"], binding=self.continuation_binding(next_ready[0]))
        self.assertEqual(second["request"]["continue_job_id"], first["job_id"])
        self.assertEqual(self.store.context_update(second_update["update_id"])["job_id"], parent["job_id"])
        self.assertEqual(second["source_turn_id"], second_turn["turn_id"])

    def test_uncommitted_or_reconciliation_parent_cannot_materialize_context(self):
        parent = self.parent()
        _, update = self.update(parent, finish=False)
        self.finish(parent)
        self.assertEqual(self.store.ready_context_updates(), [])
        binding = replace(ExecutionBinding(**{k: parent[k] for k in ExecutionBinding.__dataclass_fields__}),
            native_session_id="synthetic-native", continue_from_job_id=parent["job_id"])
        with self.assertRaises(EngineeringStoreError):
            self.store.submit_context_update(update["update_id"], binding=binding)

    def test_context_job_and_applied_marker_roll_back_together(self):
        parent = self.parent()
        turn, update = self.update(parent)
        self.finish(parent)
        ready = self.store.ready_context_updates()[0]
        with self.reception.connect() as db:
            db.execute("""CREATE TRIGGER reject_context_job BEFORE UPDATE ON engineering_context_updates
                WHEN NEW.state='applied' BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.submit_context_update(update["update_id"], binding=self.continuation_binding(ready))
        self.assertIsNone(self.store.job_for_turn(turn["turn_id"]))
        self.assertEqual(self.reception.get(turn["turn_id"])["job_id"], "")
        self.assertEqual(self.store.context_update(update["update_id"])["state"], "queued")

    def test_v1_active_job_migration_preserves_ownership_and_future_schema_rejected(self):
        claim = self.claim()
        with self.reception.connect() as db:
            db.execute("DROP TABLE execution_slots")
            db.execute("DELETE FROM schema_migrations WHERE component='engineering' AND version=2")
        EngineeringStore(self.config)
        self.assertEqual(len(self.slots()), 2)
        self.assertEqual({s["owner_epoch"] for s in self.slots()}, {claim["owner_epoch"]})
        with self.reception.connect() as db:
            db.execute("INSERT INTO schema_migrations VALUES ('engineering',3,0)")
        with self.assertRaises(EngineeringStoreError):
            EngineeringStore(self.config)

    def test_two_processes_materialize_the_same_context_once(self):
        parent = self.parent()
        _, update = self.update(parent)
        self.finish(parent)
        ready = self.store.ready_context_updates()[0]
        payload = self.tmp.name + "/binding.json"
        with open(payload, "w") as output:
            json.dump(self.continuation_binding(ready).__dict__, output)
        code = """import json,sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.engineering_store import EngineeringStore,ExecutionBinding
s=EngineeringStore(Config(session=SessionConfig(db_path=sys.argv[1])))
j=s.submit_context_update(sys.argv[2],binding=ExecutionBinding(**json.load(open(sys.argv[3]))))
print(json.dumps([j['job_id'],j['fresh']]))
"""
        workers = [subprocess.Popen([sys.executable, "-c", code, self.config.session.db_path, update["update_id"], payload],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        results = []
        for process in workers:
            output, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, error)
            results.append(json.loads(output))
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(sum(r[1] for r in results), 1)

    def test_two_processes_cannot_claim_two_jobs_into_the_global_slot(self):
        first = self.submit()
        self.receipt(first)
        second = self.submit(self.accepted("second", "chat-b"))
        self.receipt(second)
        code = """import json,sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.engineering_store import EngineeringStore,EngineeringStoreError
from im_bridge.reception_store import TurnOwner
s=EngineeringStore(Config(session=SessionConfig(db_path=sys.argv[1])))
try:
 j=s.claim_for_execution(sys.argv[2],TurnOwner.current(),execution_lock_held=True)
 print(json.dumps({'claimed':True,'id':j['job_id']}))
except EngineeringStoreError as e:print(json.dumps({'claimed':False,'error':e.code}))
"""
        workers = [subprocess.Popen([sys.executable, "-c", code, self.config.session.db_path, job["job_id"]],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for job in (first, second)]
        results = []
        for worker in workers:
            output, error = worker.communicate(timeout=20)
            self.assertEqual(worker.returncode, 0, error)
            results.append(json.loads(output))
        self.assertEqual(sum(r["claimed"] for r in results), 1)
        winner = next(r["id"] for r in results if r["claimed"])
        self.assertEqual({s["job_id"] for s in self.slots()}, {winner})
        self.assertEqual(len(self.slots()), 2)
