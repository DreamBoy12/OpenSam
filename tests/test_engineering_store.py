"""Engineering authority/projection tests use isolated SQLite and no Codex calls."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.engineering_store import EngineeringStore, EngineeringStoreError, ExecutionBinding
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import ReceptionStore, TurnOwner
from im_bridge.session_registry import SessionRegistry


class EngineeringStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(db_path=str(Path(self.tmp.name) / "sessions.db")))
        self.reception = ReceptionStore(self.config)
        self.store = EngineeringStore(self.config, self.reception)
        self.registry = SessionRegistry(self.config.session.db_path)
        self.addCleanup(self.registry.close)
        self.registry.register_project("project", "合成项目", self.tmp.name)
        self.target = self.registry.register_session("project", "device", "codex", "old-target-thread", self.tmp.name)
        self.owner = TurnOwner.current()

    def accepted(self, key="one", cid="chat-a"):
        msg = IncomingMessage("desktop", "检查合成项目", "text", cid, "actor", platform_msg_id=key,
                              history_conversation_id=cid, is_direct=True)
        return self.reception.claim(self.reception.accept(msg)["turn_id"], self.owner)

    def binding(self, turn):
        session = self.registry.ensure_engineering_session(turn["turn_id"], turn["conversation_id"], self.target.session_id, "actor")
        return ExecutionBinding(session.session_id, session.project_id, session.device_id, session.working_dir,
                                actor_id="actor", target_session_id=self.target.session_id)

    def request(self, turn):
        return {"schema_version": 1, "conversation_id": turn["conversation_id"], "source_message_key": turn["source_message_key"],
                "source_message_keys": [turn["source_message_key"]], "original_text": "检查合成项目",
                "facts": [], "constraints": [], "acceptance": [], "attachment_refs": [], "attachment_ids": [],
                "model_summary": {"goal": "检查项目", "context": "只读验证"}}

    def submit(self, turn=None, binding=None):
        turn = turn or self.accepted()
        return self.store.submit(turn, self.request(turn), binding=binding or self.binding(turn), tool_call_id="call-one")

    def claim(self, job=None, owner=None):
        return self.store.claim_for_execution((job or self.submit())["job_id"], owner or self.owner, execution_lock_held=True)

    def running(self, job=None):
        return self.store.mark_launch_intent(self.claim(job))

    def test_manual_closure_preserves_unknown_result_and_checks_owner(self):
        from im_bridge.recovery import reconcile
        from im_bridge.desktop_agent_api import RecoveryRequest
        job = self.claim()
        job = self.store.needs_reconciliation(job)
        action = RecoveryRequest(kind="engineering", reference=job["job_id"], action="close_interrupted",
            evidence="合成进程已退出", observed_at=job["updated_at"], request_id="close-one")
        with self.assertRaises(EngineeringStoreError):
            reconcile(self.store, job["conversation_id"], action)
        with patch("im_bridge.recovery.owner_is_dead", return_value=True):
            reconcile(self.store, job["conversation_id"], action)
            reconcile(self.store, job["conversation_id"], action)
        self.assertEqual(self.store.get(job["job_id"])["status"], "failed")
        self.assertIn("缺少执行终态", self.store.result(job["job_id"])["public_result"]["text"])
        with self.reception.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM execution_slots WHERE job_id=?", (job["job_id"],)).fetchone())

    def test_submit_event_turn_link_and_new_tool_call_replay_are_atomic(self):
        turn, binding = self.accepted(), None
        binding = self.binding(turn)
        with self.reception.connect() as db:
            db.execute("CREATE TRIGGER fail_queued BEFORE INSERT ON agent_events WHEN NEW.kind='job.queued' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(Exception):
            self.submit(turn, binding)
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM engineering_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT job_id FROM agent_turns").fetchone()[0], "")
            db.execute("DROP TRIGGER fail_queued")
        first = self.submit(turn, binding)
        changed = self.request(turn)
        changed["model_summary"]["goal"] = "模型重放改写摘要"
        replay = self.store.submit(turn, changed, binding=binding, tool_call_id="new-call-id")
        self.assertTrue(first["fresh"])
        self.assertFalse(replay["fresh"])
        self.assertEqual(replay["job_id"], first["job_id"])
        self.assertEqual(replay["request"], first["request"])
        self.assertEqual(self.reception.get(turn["turn_id"])["job_id"], first["job_id"])
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_events WHERE kind='job.queued'").fetchone()[0], 1)

    def test_submission_rejects_model_identity_and_cross_conversation_sources(self):
        turn = self.accepted()
        other = self.accepted("other", "chat-b")
        binding = self.binding(turn)
        for additions in ({"working_dir": "/tmp"}, {"model_summary": {"owner_id": "forged"}},
                          {"conversation_id": "chat-b"}, {"source_message_keys": [other["source_message_key"]]},
                          {"attachment_ids": ["foreign"]}, {"summary": "api_key=synthetic-secret"},
                          {"summary": "data:image/png;base64,AAAA"}):
            with self.subTest(keys=list(additions)), self.assertRaises(EngineeringStoreError):
                self.store.submit(turn, self.request(turn) | additions, binding=binding)
        for invalid in (replace(binding, actor_id="another"), replace(binding, native_session_id="old-thread"),
                        replace(binding, working_dir="relative"), replace(binding, device_id="personal-test")):
            with self.subTest(binding=invalid), self.assertRaises(EngineeringStoreError):
                self.store.submit(turn, self.request(turn), binding=invalid)
        self.assertIsNone(self.store.job_for_turn(turn["turn_id"]))

    def test_claim_requires_lock_and_enforces_global_slot(self):
        job = self.submit()
        with self.assertRaises(EngineeringStoreError):
            self.store.claim_for_execution(job["job_id"], self.owner)
        claim = self.claim(job)
        other = self.submit(self.accepted("two", "chat-b"))
        with self.assertRaises(EngineeringStoreError) as raised:
            self.claim(other)
        self.assertEqual(raised.exception.code, "engineering_busy")
        self.store.complete(claim, AgentResult(False, error="启动前验证失败"))
        self.assertEqual(self.claim(other)["status"], "dispatching")

    def test_dead_owner_before_launch_can_be_reclaimed_but_old_epoch_cannot_write(self):
        old = TurnOwner("old-owner", 99999999, "old-start")
        claim = self.claim(owner=old)
        with patch("im_bridge.engineering_store._owner_dead", return_value=False):
            with self.assertRaises(EngineeringStoreError):
                self.store.claim_for_execution(claim["job_id"], self.owner, execution_lock_held=True, recover=True)
        with patch("im_bridge.engineering_store._owner_dead", return_value=True):
            recovered = self.store.claim_for_execution(claim["job_id"], self.owner, execution_lock_held=True, recover=True)
        self.assertEqual(recovered["owner_epoch"], claim["owner_epoch"] + 1)
        self.assertEqual(recovered["attempt"], 0)
        for change in (lambda: self.store.mark_launch_intent(claim),
                       lambda: self.store.complete(claim, AgentResult(False, error="旧状态")),
                       lambda: self.store.needs_reconciliation(claim)):
            with self.assertRaises(EngineeringStoreError):
                change()

    def test_launch_intent_without_pid_is_reconciliation_and_blocks_other_jobs(self):
        claim = self.claim(owner=TurnOwner("old-owner", 99999999, "old-start"))
        running = self.store.mark_launch_intent(claim)
        self.assertEqual(running["attempt"], 1)
        self.assertIsNone(running["process_pid"])
        with self.assertRaises(EngineeringStoreError):
            self.store.mark_launch_intent(claim)
        with patch("im_bridge.engineering_store._owner_dead", return_value=True):
            with self.assertRaises(EngineeringStoreError) as raised:
                self.store.claim_for_execution(claim["job_id"], self.owner, execution_lock_held=True, recover=True)
        self.assertEqual(raised.exception.code, "needs_reconciliation")
        self.assertEqual(self.store.get(claim["job_id"])["status"], "needs_reconciliation")
        other = self.submit(self.accepted("two", "chat-b"))
        with self.assertRaises(EngineeringStoreError):
            self.claim(other)

    def test_native_observation_is_saved_before_registry_conflict_and_blocks_execution(self):
        running = self.running()
        self.registry.set_native_session_id(running["session_id"], "different-thread")
        with self.assertRaises(EngineeringStoreError):
            self.store.observe_native(running, "observed-thread", self.registry)
        stored = self.store.get(running["job_id"])
        self.assertEqual(stored["native_session_id_observed"], "observed-thread")
        self.assertEqual(stored["status"], "needs_reconciliation")
        self.assertEqual(self.registry.get_session(running["session_id"]).native_session_id, "different-thread")
        self.assertEqual(self.store.project(running["job_id"], self.registry).status, "waiting_input")
        with self.assertRaises(EngineeringStoreError):
            self.store.complete(running, AgentResult(True, text="不能冒充已完成"))

    def test_process_observation_identity_conflict_is_not_overwritten(self):
        running = self.running()
        self.store.observe_process(running, 12345, "process-start")
        with self.assertRaises(EngineeringStoreError):
            self.store.observe_process(running, 12346, "other-start")
        job = self.store.get(running["job_id"])
        self.assertEqual(job["process_pid"], 12345)
        self.assertEqual(job["status"], "needs_reconciliation")

    def test_protocol_result_message_event_are_atomic_and_immutable(self):
        running = self.running()
        self.store.observe_native(running, "new-native", self.registry)
        result = AgentResult(True, text="测试通过，未部署。", native_session_id="new-native")
        with self.reception.connect() as db:
            db.execute("CREATE TRIGGER fail_result BEFORE INSERT ON agent_events WHEN NEW.kind='job.result' BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(Exception):
            self.store.complete(running, result)
        self.assertIsNone(self.store.result(running["job_id"]))
        self.assertEqual(self.store.get(running["job_id"])["status"], "running")
        self.assertEqual(len(self.reception.desktop.messages(running["conversation_id"])), 1)
        with self.reception.connect() as db:
            db.execute("DROP TRIGGER fail_result")
        finished = self.store.complete(running, result)
        self.store.complete(running, AgentResult(False, error="重放不能改写协议结果"))
        self.assertEqual(self.store.result(running["job_id"])["result"]["text"], result.text)
        self.assertIn(result.text, self.store.result(running["job_id"])["public_result"]["text"])
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(len(self.reception.desktop.messages(running["conversation_id"])), 2)
        with self.reception.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_events WHERE kind='job.result'").fetchone()[0], 1)

    def test_projection_failure_preserves_authority_and_retry_only_updates_task_view(self):
        running = self.running()
        self.store.complete(running, AgentResult(False, error="工程测试失败"))
        with patch.object(self.registry, "project_engineering_task", side_effect=OSError("injected")):
            with self.assertRaises(EngineeringStoreError):
                self.store.project(running["job_id"], self.registry)
        self.assertEqual(self.store.get(running["job_id"])["status"], "failed")
        self.assertIn("工程测试失败", self.store.result(running["job_id"])["public_result"]["text"])
        first = self.store.project(running["job_id"], self.registry)
        second = self.store.project(running["job_id"], self.registry)
        self.assertEqual(first, second)
        self.assertEqual(first.task_id, running["job_id"])
        self.assertEqual(first.status, "failed")
        self.assertEqual(self.store.get(running["job_id"])["attempt"], 1)
        self.assertEqual(self.store.get(running["job_id"])["projection_error"], "")

    def test_public_result_is_bounded_but_safe_original_and_protocol_status_remain(self):
        running = self.running()
        original = "合成工程输出" * 5000
        self.store.complete(running, AgentResult(True, text=original))
        saved = self.store.result(running["job_id"])
        self.assertEqual(saved["result"]["text"], original)
        self.assertEqual(saved["public_result"]["status"], "succeeded")
        self.assertLess(len(saved["public_result"]["text"]), 12000)
        self.assertIn(running["job_id"], saved["public_result"]["text"])
        self.assertIn("已截断", saved["public_result"]["text"])
        self.assertIsNone(self.store.result(running["job_id"], "another-conversation"))

    def test_real_memory_user_fact_default_attachment_does_not_block_submission(self):
        try:
            import pydantic
        except ImportError:
            self.skipTest("P3 memory requires Pydantic 2")
        if not hasattr(pydantic.BaseModel, "model_validate"):
            self.skipTest("P3 memory requires Pydantic 2")
        from im_bridge.reception_memory import TrustedSource, update_memory
        turn = self.accepted()
        memory = update_memory({}, {"facts": [{"text": "检查合成项目", "source_message_key": turn["source_message_key"]}]},
            conversation_id=turn["conversation_id"], current_message_key=turn["source_message_key"],
            sources=[TrustedSource(turn["conversation_id"], turn["source_message_key"], "检查合成项目")])
        request = self.request(turn)
        request["facts"] = memory["facts"]
        self.assertEqual(request["facts"][0]["attachment_id"], "")
        submitted = self.store.submit(turn, request, binding=self.binding(turn))
        self.assertEqual(submitted["request"]["facts"], memory["facts"])

    def test_fresh_session_is_idempotent_and_never_inherits_target_native_thread(self):
        turn = self.accepted()
        first = self.binding(turn)
        second = self.binding(turn)
        self.assertEqual(first, second)
        self.assertNotEqual(first.session_id, self.target.session_id)
        self.assertEqual(self.registry.get_session(first.session_id).native_session_id, "")
        with self.assertRaises(ValueError):
            self.registry.ensure_engineering_session(turn["turn_id"], "other-cid", self.target.session_id, "actor")
        self.registry.archive_session(self.target.session_id)
        with self.assertRaises(ValueError):
            self.binding(self.accepted("other", "chat-b"))

    def test_explicit_continue_requires_same_conversation_completed_job_and_native(self):
        running = self.running()
        self.store.observe_native(running, "thread-a", self.registry)
        self.store.complete(running, AgentResult(True, text="完成", native_session_id="thread-a"))
        # Finish the reception turn so a later same-conversation turn can claim.
        prior = self.reception.get(running["source_turn_id"])
        self.reception.complete(prior, "checkpoint-a", {"text": "已提交", "status": "engineering_queued", "job_id": running["job_id"]})
        next_turn = self.accepted("next")
        original = ExecutionBinding(**{k: running[k] for k in ExecutionBinding.__dataclass_fields__})
        binding = replace(original, native_session_id="thread-a", continue_from_job_id=running["job_id"])
        request = self.request(next_turn) | {"continue_job_id": running["job_id"]}
        resumed = self.store.submit(next_turn, request, binding=binding)
        self.assertEqual(resumed["session_id"], running["session_id"])
        foreign = self.accepted("foreign", "chat-b")
        with self.assertRaises(EngineeringStoreError):
            self.store.submit(foreign, self.request(foreign) | {"continue_job_id": running["job_id"]}, binding=binding)

    def test_registry_projection_cannot_regress_or_take_over_legacy_tasks(self):
        turn = self.accepted()
        binding = self.binding(turn)
        task_id = "job_synthetic"
        projected = self.registry.project_engineering_task(task_id, binding.session_id, status="succeeded", revision=3)
        self.assertEqual(self.registry.project_engineering_task(task_id, binding.session_id, status="running", revision=2), projected)
        with self.assertRaises(ValueError):
            self.registry.project_engineering_task(task_id, binding.session_id, status="failed", revision=3)
        with self.assertRaises(ValueError):
            self.registry.project_engineering_task(task_id, binding.session_id, status="running", revision=4)
        legacy = self.registry.create_task(binding.session_id, "job_legacy")
        with self.assertRaises(ValueError):
            self.registry.project_engineering_task(legacy.task_id, binding.session_id, status="running", revision=1)
        self.assertEqual(self.registry.get_task(legacy.task_id).status, "queued")

    def test_schema_is_additive_versioned_and_future_version_refused(self):
        self.submit()
        EngineeringStore(self.config)
        with self.reception.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT version FROM schema_migrations WHERE component='engineering' ORDER BY version")], [1, 2])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0], 1)
            self.assertIsNotNone(db.execute("SELECT name FROM sqlite_master WHERE name='delivery_outbox'").fetchone())
            db.execute("INSERT INTO schema_migrations VALUES ('engineering',3,0)")
        with self.assertRaises(EngineeringStoreError):
            EngineeringStore(self.config)

    def test_engineering_projection_does_not_break_old_connection_short_code_allocation(self):
        other = SessionRegistry(self.config.session.db_path)
        self.addCleanup(other.close)
        turn = self.accepted()
        dedicated = other.ensure_engineering_session(turn["turn_id"], turn["conversation_id"], self.target.session_id, "actor")
        legacy = self.registry.register_session("project", "other-device", "codex", "legacy-thread", self.tmp.name)
        self.assertNotEqual(legacy.short_code, dedicated.short_code)
        self.assertEqual(self.registry.get_session(self.target.session_id).native_session_id, "old-target-thread")

    def test_two_processes_submit_the_same_turn_once(self):
        turn = self.accepted()
        binding = self.binding(turn)
        payload = Path(self.tmp.name) / "synthetic.json"
        payload.write_text(json.dumps({"claim": turn, "request": self.request(turn), "binding": binding.__dict__}))
        code = """import json,sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.engineering_store import EngineeringStore,ExecutionBinding
p=json.load(open(sys.argv[2]));s=EngineeringStore(Config(session=SessionConfig(db_path=sys.argv[1])))
j=s.submit(p['claim'],p['request'],binding=ExecutionBinding(**p['binding']),tool_call_id=sys.argv[3])
print(json.dumps([j['job_id'],j['fresh']]))
"""
        workers = [subprocess.Popen([sys.executable, "-c", code, self.config.session.db_path, str(payload), str(i)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(2)]
        outputs = []
        for worker in workers:
            stdout, stderr = worker.communicate(timeout=20)
            self.assertEqual(worker.returncode, 0, stderr)
            outputs.append(json.loads(stdout))
        self.assertEqual(outputs[0][0], outputs[1][0])
        self.assertEqual(sum(row[1] for row in outputs), 1)


if __name__ == "__main__":
    unittest.main()
