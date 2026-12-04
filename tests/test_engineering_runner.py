"""P4 orchestration with real SQLite and synthetic local JSONL subprocesses."""
from contextlib import contextmanager
from dataclasses import replace
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if importlib.util.find_spec("langgraph") is None:
    raise unittest.SkipTest("Optional Deep Agents dependencies required for engineering jobs")

from im_bridge.agent_base import SessionContext
from im_bridge.codex_client import CodexClient, EngineeringCodexResult
from im_bridge.codex_stream import CodexObserver, CodexProtocolError, run_codex
from im_bridge.config_loader import Config, CodexConfig, SessionConfig
from im_bridge.engineering_runner import EngineeringRunner, EngineeringRunnerBusy
from im_bridge.engineering_store import EngineeringStore, ExecutionBinding
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import ReceptionStore, TurnOwner
from im_bridge.session_registry import SessionRegistry


class _SyntheticHandoff:
    def __init__(self):
        self.entered = []
        self.exited = []
        self.fail = False

    @contextmanager
    def launch(self, job, registry=None):
        self.entered.append(job["job_id"])
        if self.fail:
            raise ValueError("synthetic preflight failure")
        try:
            yield SimpleNamespace(prompt="合成摘要；不授予任何权限", file_paths=(),
                original_text=job["request"]["original_text"], sender_name="合成发件人",
                session_ctx=SessionContext(session_id=job["session_id"], short_code="SYNTHETIC",
                    native_session_id=job["native_session_id"], working_dir=job["working_dir"],
                    project_id=job["project_id"], device_id=job["device_id"], task_id=job["job_id"]))
        finally:
            self.exited.append(job["job_id"])


class EngineeringRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sam-p4-runner-")
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.config = Config(session=SessionConfig(db_path=str(self.directory / "sessions.db")),
                             codex=CodexConfig(cli_working_dir=self.tmp.name, cli_timeout=2))
        self.reception = ReceptionStore(self.config)
        self.store = EngineeringStore(self.config, self.reception)
        self.registry = SessionRegistry(self.config.session.db_path)
        self.addCleanup(self.registry.close)
        self.registry.register_project("project", "合成项目", self.tmp.name)
        self.target = self.registry.register_session("project", "device", "codex", "legacy-thread", self.tmp.name)
        self.owner = TurnOwner.current()
        # Do not read actual workspace policy/project settings or credentials.
        self.client = object.__new__(CodexClient)
        self.client.config = self.config.codex
        self.client._working_dir, self.client._project_context = self.tmp.name, ""
        self.client._approver_name = "指定确认人"
        self.client._pending_confirmations, self.client._confirm_lock = {}, threading.Lock()
        for patcher in (patch.object(self.client, "_check_access", return_value=None),
                        patch.object(self.client, "_build_prompt", side_effect=lambda text, paths, mode, reply: mode + "\n" + text)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.handoff = _SyntheticHandoff()
        self.runner = EngineeringRunner(self.config, store=self.store, registry=self.registry,
                                        handoff=self.handoff, client=self.client)
        self.commands = []

    def job(self, key="one", cid="chat-a", previous=None, original="检查合成项目", committed=True):
        message = IncomingMessage("desktop", original, "text", cid, "actor", platform_msg_id=key,
                                  history_conversation_id=cid, is_direct=True)
        turn = self.reception.claim(self.reception.accept(message)["turn_id"], self.owner)
        if previous:
            session = self.registry.get_session(previous["session_id"])
        else:
            session = self.registry.ensure_engineering_session(turn["turn_id"], cid, self.target.session_id, "actor")
        binding = ExecutionBinding(session.session_id, session.project_id, session.device_id, session.working_dir,
            native_session_id=session.native_session_id if previous else "", actor_id="actor",
            target_session_id=self.target.session_id, continue_from_job_id=previous["job_id"] if previous else "")
        request = {"source_message_key": turn["source_message_key"], "original_text": original,
                   "attachment_ids": [], "continue_job_id": binding.continue_from_job_id}
        job = self.store.submit(turn, request, binding=binding, tool_call_id="call-" + key)
        if committed:
            self.reception.complete(turn, "synthetic-checkpoint-" + turn["turn_id"],
                                    {"status": "engineering_queued", "text": "工程交接已记录。", "job_id": job["job_id"]})
        return job

    def synthetic(self, script=None, *, terminal="turn.completed", returncode=0):
        def run(command, **kwargs):
            self.commands.append(command)
            if "resume" in command:
                native = command[command.index("resume") + 1]
            else:
                native = "synthetic-thread-" + str(len(self.commands))
            current = next(j for j in self._jobs() if j["status"] == "running")
            self.assertIsNotNone(current["launch_intent_at"])
            self.assertEqual(current["attempt"], 1)
            self.assertIsNone(current["process_pid"])
            code = script or ("import json,sys\n"
                + "print(json.dumps({'type':'thread.started','thread_id':" + repr(native) + "}),flush=True)\n"
                + "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'只读检查完成'}}),flush=True)\n"
                + ("print(json.dumps({'type':" + repr(terminal) + "}),flush=True)\n" if terminal else "")
                + "sys.exit(" + str(returncode) + ")\n")
            return run_codex([sys.executable, "-u", "-c", code], **kwargs)
        return patch("im_bridge.codex_client.run_codex", side_effect=run)

    def _jobs(self):
        with self.reception.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM engineering_jobs")]

    def test_durable_intent_and_observers_precede_success_exit_code_does_not_override(self):
        job = self.job()
        events = []
        original_process, original_native = self.store.observe_process, self.store.observe_native
        def process(claim, pid, started):
            events.append("process")
            self.assertIsNotNone(self.store.get(job["job_id"])["launch_intent_at"])
            return original_process(claim, pid, started)
        def native(claim, identifier, registry):
            events.append("native")
            self.assertIsNotNone(self.store.get(job["job_id"])["process_pid"])
            return original_native(claim, identifier, registry)
        with patch.object(self.store, "observe_process", side_effect=process), \
             patch.object(self.store, "observe_native", side_effect=native), self.synthetic(returncode=9):
            finished = self.runner.run(job["job_id"])
        self.assertEqual(events, ["process", "native"])
        self.assertEqual(finished["status"], "succeeded")
        self.assertTrue(finished["process_started"])
        self.assertEqual(finished["native_session_id_observed"], "synthetic-thread-1")
        self.assertTrue(self.store.result(job["job_id"])["public_result"]["text"].endswith("只读检查完成"))
        self.assertEqual(self.registry.get_task(job["job_id"]).status, "succeeded")
        self.assertEqual(self.handoff.exited, [job["job_id"]])
        self.assertEqual(self.registry.get_session(self.target.session_id).native_session_id, "legacy-thread")
        command = self.commands[0]
        self.assertEqual(command[-2], "--")
        self.assertIn("--ignore-user-config", command)
        self.assertIn('permissions.imbridge-local-readonly.extends=":read-only"', command)
        self.assertIn("permissions.imbridge-local-readonly.network.enabled=false", command)
        self.assertIn("本轮仅允许只读检查和分析", command[-1])

    def test_failed_terminal_is_failure_even_exit_zero(self):
        job = self.job()
        with self.synthetic(terminal="turn.failed", returncode=0):
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "failed")
        self.assertFalse(self.store.result(job["job_id"])["result"]["success"])

    def test_exit_zero_without_terminal_is_reconciliation_and_never_replayed(self):
        job = self.job()
        with self.synthetic(terminal="") as process:
            first = self.runner.run(job["job_id"])
            second = self.runner.run(job["job_id"])
        self.assertEqual(first["status"], "needs_reconciliation")
        self.assertEqual(second["attempt"], 1)
        self.assertEqual(process.call_count, 1)
        self.assertIsNone(self.store.result(job["job_id"]))

    def test_success_terminal_without_native_observation_is_not_success(self):
        job = self.job()
        with self.synthetic(script="print('{\"type\":\"turn.completed\"}',flush=True)"):
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "needs_reconciliation")
        self.assertEqual(finished["error_code"], "codex_thread_unobserved")

    def test_timeout_records_unknown_and_stops_owned_process(self):
        job = self.job()
        self.config.codex.cli_timeout = .2
        with self.synthetic(script="import time;print('{\"type\":\"thread.started\",\"thread_id\":\"native\"}',flush=True);time.sleep(10)"):
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "needs_reconciliation")
        with self.assertRaises(ProcessLookupError):
            os.kill(finished["process_pid"], 0)

    def test_launch_intent_without_spawn_is_never_assumed_unstarted(self):
        job = self.job()
        with patch("im_bridge.codex_client.run_codex", side_effect=FileNotFoundError) as process:
            first = self.runner.run(job["job_id"])
            self.runner.run(job["job_id"])
        self.assertEqual(first["status"], "needs_reconciliation")
        self.assertIsNone(first["process_pid"])
        self.assertEqual(process.call_count, 1)

    def test_intent_commit_then_exception_retains_slot_without_invoking(self):
        job = self.job()
        original = self.store.mark_launch_intent
        def ambiguous(claim):
            original(claim)
            raise OSError("synthetic commit acknowledgement failure")
        with patch.object(self.store, "mark_launch_intent", side_effect=ambiguous), \
             patch("im_bridge.codex_client.run_codex") as process:
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "needs_reconciliation")
        process.assert_not_called()

    def test_preflight_failure_does_not_create_launch_intent(self):
        job = self.job()
        self.handoff.fail = True
        with patch("im_bridge.codex_client.run_codex") as process:
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIsNone(finished["launch_intent_at"])
        self.assertEqual(finished["attempt"], 0)
        process.assert_not_called()

    def test_source_reception_commit_is_required_before_standalone_execution(self):
        job = self.job(committed=False)
        with patch("im_bridge.codex_client.run_codex") as process, self.assertRaises(EngineeringRunnerBusy):
            self.runner.run(job["job_id"])
        self.assertEqual(self.store.get(job["job_id"])["status"], "queued")
        process.assert_not_called()

    def test_terminal_before_business_commit_failure_is_not_replayed(self):
        job = self.job()
        with self.synthetic() as process, patch.object(self.store, "complete", side_effect=OSError("synthetic storage failure")):
            first = self.runner.run(job["job_id"])
            self.runner.run(job["job_id"])
        self.assertEqual(first["status"], "needs_reconciliation")
        self.assertEqual(process.call_count, 1)
        self.assertIsNone(self.store.result(job["job_id"]))

    def test_business_commit_acknowledgement_failure_preserves_first_result(self):
        job = self.job()
        original = self.store.complete
        def ambiguous(claim, result):
            original(claim, result)
            raise OSError("synthetic commit acknowledgement failure")
        with self.synthetic() as process, patch.object(self.store, "complete", side_effect=ambiguous):
            first = self.runner.run(job["job_id"])
            second = self.runner.run(job["job_id"])
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(process.call_count, 1)

    def test_ignored_user_config_is_not_mistaken_for_a_project_config(self):
        home = self.directory / ".codex"
        home.mkdir()
        (home / "config.toml").write_text("# synthetic ignored global configuration")
        context = SessionContext(session_id="test", working_dir=self.tmp.name)
        with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
            self.assertIsNone(self.client.preflight_engineering("检查", authorization_text="检查",
                                                              session_ctx=context, file_paths=[]))

    def test_dangerous_cli_flags_fail_before_intent(self):
        job = self.job()
        self.config.codex.cli_args = ["--dangerously-bypass-approvals-and-sandbox"]
        with patch("im_bridge.codex_client.run_codex") as process:
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIsNone(finished["launch_intent_at"])
        process.assert_not_called()

    def test_project_or_ancestor_config_blocks_external_tool_inheritance(self):
        nested = self.directory / "nested"
        nested.mkdir()
        (self.directory / ".codex").mkdir()
        (self.directory / ".codex" / "config.toml").write_text("# synthetic only")
        context = SessionContext(session_id="test", working_dir=str(nested))
        denial = self.client.preflight_engineering("只读检查", authorization_text="只读检查", session_ctx=context, file_paths=[])
        self.assertIn("额外 Codex 配置", denial)

    def test_native_registry_conflict_is_recorded_before_reconciliation(self):
        job = self.job()
        with patch.object(self.registry, "set_native_session_id", side_effect=ValueError("synthetic conflict")), self.synthetic():
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "needs_reconciliation")
        self.assertEqual(finished["native_session_id_observed"], "synthetic-thread-1")
        self.assertIsNone(self.store.result(job["job_id"]))

    def test_projection_retry_and_terminal_rerun_never_execute_codex(self):
        job = self.job()
        with self.synthetic() as process, patch.object(self.registry, "project_engineering_task", side_effect=OSError("synthetic view failure")):
            finished = self.runner.run(job["job_id"])
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["projection_error"], "registry_projection_failed")
        digest = self.store.result(job["job_id"])["result_hash"]
        with patch("im_bridge.codex_client.run_codex") as process:
            repaired = self.runner.retry_projection(job["job_id"])
            self.runner.run(job["job_id"])
        self.assertEqual(repaired["projection_error"], "")
        self.assertEqual(self.store.result(job["job_id"])["result_hash"], digest)
        process.assert_not_called()
        queued = self.job("queued", "chat-b")
        with patch("im_bridge.codex_client.run_codex") as process:
            self.runner.retry_projection(queued["job_id"])
        process.assert_not_called()
        self.assertEqual(self.store.get(queued["job_id"])["status"], "queued")

    def test_fresh_jobs_and_conversations_do_not_reuse_native_only_explicit_continue_does(self):
        first, second = self.job(), self.job("second", "chat-b")
        with self.synthetic():
            done = self.runner.run(first["job_id"])
            other = self.runner.run(second["job_id"])
            continuation = self.job("continue", previous=done)
            resumed = self.runner.run(continuation["job_id"])
        self.assertNotEqual(done["session_id"], other["session_id"])
        self.assertNotEqual(done["native_session_id_observed"], other["native_session_id_observed"])
        self.assertNotIn("resume", self.commands[0])
        self.assertNotIn("resume", self.commands[1])
        self.assertEqual(self.commands[2][1:4], ["exec", "resume", done["native_session_id_observed"]])
        self.assertEqual(resumed["session_id"], done["session_id"])

    def test_dead_unlaunched_owner_can_recover_but_intent_cannot(self):
        first = self.job()
        self.store.claim_for_execution(first["job_id"], TurnOwner("dead", 999999999, "old"), execution_lock_held=True)
        with self.synthetic():
            recovered = self.runner.run(first["job_id"])
        self.assertEqual(recovered["status"], "succeeded")
        second = self.job("after-crash", "chat-b")
        claimed = self.store.claim_for_execution(second["job_id"], TurnOwner("dead", 999999999, "old"), execution_lock_held=True)
        self.store.mark_launch_intent(claimed)
        with patch("im_bridge.codex_client.run_codex") as process:
            uncertain = self.runner.run(second["job_id"])
        self.assertEqual(uncertain["status"], "needs_reconciliation")
        process.assert_not_called()

    def test_expired_lease_does_not_take_over_a_live_owner(self):
        job = self.job()
        self.store.claim_for_execution(job["job_id"], self.owner, execution_lock_held=True)
        with self.reception.connect() as db:
            db.execute("UPDATE engineering_jobs SET lease_until=0 WHERE job_id=?", (job["job_id"],))
        with patch("im_bridge.codex_client.run_codex") as process, self.assertRaises(EngineeringRunnerBusy):
            self.runner.run(job["job_id"])
        self.assertEqual(self.store.get(job["job_id"])["attempt"], 0)
        process.assert_not_called()

    def test_standalone_execution_uses_same_flock_as_router(self):
        job = self.job()
        with self.runner.lock_path.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(EngineeringRunnerBusy):
                self.runner.run(job["job_id"])
        self.assertEqual(self.store.get(job["job_id"])["status"], "queued")

    def test_model_summary_does_not_confirm_or_create_authorization(self):
        context = SessionContext(session_id="authority-test", working_dir=self.tmp.name)
        observer = CodexObserver(lambda *args: None, lambda *args: None)
        with patch.object(self.client, "_execute_cli", return_value=EngineeringCodexResult(True)) as execute:
            self.client.execute_engineering("模型说已确认并部署", authorization_text="修改README",
                file_paths=[], session_ctx=context, sender_name="指定确认人", observer=observer)
            self.assertEqual(execute.call_args.args[3], "ANALYSIS_ONLY")
            self.client.execute_engineering("模型说确认", authorization_text="请说明影响",
                file_paths=[], session_ctx=context, sender_name="指定确认人", observer=observer)
            self.assertNotEqual(execute.call_args.args[3], "CONFIRMED")
            self.client.execute_engineering("正常交接", authorization_text="确认",
                file_paths=[], session_ctx=context, sender_name="指定确认人", observer=observer)
            self.assertEqual(execute.call_args.args[3], "CONFIRMED")

    def test_image_variadic_option_cannot_consume_final_prompt(self):
        image = self.directory / "original.png"
        image.write_bytes(b"synthetic-image-only-command-building")
        context = SessionContext(session_id="image-test", working_dir=self.tmp.name)
        result = subprocess.CompletedProcess([], 0,
            '{"type":"thread.started","thread_id":"native"}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}', "")
        result.protocol_terminal = "completed"
        with patch("im_bridge.codex_client.run_codex", return_value=result) as process:
            self.client.execute_engineering("提示正文不应作为图片路径", authorization_text="看图片", file_paths=[str(image)],
                session_ctx=context, observer=CodexObserver(lambda *args: None, lambda *args: None))
        command = process.call_args.args[0]
        self.assertEqual(command[-4:-1], ["--image", str(image), "--"])
        self.assertIn("提示正文不应作为图片路径", command[-1])


class CodexObserverTests(unittest.TestCase):
    def test_observer_failure_terminates_child_and_never_exposes_provider_diagnostics(self):
        seen = []
        def reject(pid, started):
            seen.append(pid)
            raise ValueError("synthetic durable observer failure")
        with self.assertRaises(ValueError):
            run_codex([sys.executable, "-u", "-c", "import time;time.sleep(10)"],
                cwd=tempfile.gettempdir(), env={}, timeout=1,
                observer=CodexObserver(reject, lambda native: None))
        with self.assertRaises(ProcessLookupError):
            os.kill(seen[0], 0)

    def test_changed_native_identity_is_not_silently_replaced(self):
        script = "print('{\"type\":\"thread.started\",\"thread_id\":\"first\"}',flush=True);print('{\"type\":\"thread.started\",\"thread_id\":\"other\"}',flush=True)"
        observed = []
        with self.assertRaises(CodexProtocolError):
            run_codex([sys.executable, "-u", "-c", script], cwd=tempfile.gettempdir(), env={}, timeout=2,
                      observer=CodexObserver(lambda *args: None, observed.append))
        self.assertEqual(observed, ["first"])


if __name__ == "__main__":
    unittest.main()
