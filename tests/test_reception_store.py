import importlib.util
import io
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, OutgoingMessage
from im_bridge.reception_store import ReceptionStore, ReceptionStoreError, TurnOwner


class ReceptionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(db_path=str(Path(self.tmp.name) / "sessions.db")))
        self.store = ReceptionStore(self.config)
        self.owner = TurnOwner.current()

    @staticmethod
    def message(key="message-1", text="你好", chat="chat-a", **changes):
        return IncomingMessage("desktop", text, "text", chat, "owner", sender_name="本人",
                               is_direct=True, platform_msg_id=key, **changes)

    def accept(self, key="message-1", text="你好", chat="chat-a"):
        return self.store.accept(self.message(key, text, chat))

    def claim(self, turn=None, owner=None):
        return self.store.claim((turn or self.accept())["turn_id"], owner or self.owner)

    def complete(self, claim, checkpoint="checkpoint-1", text="你好，我来帮你。", **kwargs):
        return self.store.complete(claim, checkpoint, AgentResult(True, text=text, reception_status="answered"), **kwargs)

    def test_current_owner_identifier_binds_pid_and_start_identity(self):
        random_id, pid, fingerprint = self.owner.owner_id.split("-")
        self.assertEqual(len(random_id), 32)
        self.assertEqual(int(pid), os.getpid())
        self.assertEqual(fingerprint, hashlib.sha256(self.owner.started.encode()).hexdigest()[:16])
        claim = self.claim()
        self.assertEqual((claim["owner_id"], claim["owner_pid"], claim["owner_started"]),
                         (self.owner.owner_id, self.owner.pid, self.owner.started))

    def test_accept_is_idempotent_but_changed_input_conflicts(self):
        first = self.accept()
        second = self.accept()
        self.assertTrue(first["fresh"])
        self.assertFalse(second["fresh"])
        self.assertEqual(first["turn_id"], second["turn_id"])
        with self.assertRaises(ReceptionStoreError) as raised:
            self.accept(text="另一个问题")
        self.assertEqual(raised.exception.code, "message_conflict")
        other = self.accept(chat="chat-b")
        self.assertNotEqual(first["turn_id"], other["turn_id"])
        self.assertIsNone(self.store.get(first["turn_id"], other["conversation_id"]))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM chat_messages").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM agent_events WHERE kind='message.accepted'").fetchone()[0], 2)

    def test_prepare_is_a_shell_and_message_rebuild_excludes_raw_secrets_and_paths(self):
        msg = self.message(raw={"type": "user_im_message_receive_at", "download_url": "PRIVATE_DOWNLOAD_URL", "token": "PRIVATE_TOKEN"})
        msg.local_files = ["/private/unused.png"]
        prepared = self.store.prepare(msg)
        self.assertEqual(self.store.desktop.messages(prepared["conversation_id"]), [])
        turn = self.store.accept(msg, prepared=prepared)
        rebuilt = self.store.message(turn["turn_id"])
        self.assertEqual(rebuilt["text"], msg.text)
        self.assertEqual(rebuilt["raw"], {"type": "user_im_message_receive_at"})
        self.assertEqual(rebuilt["platform_msg_id"], msg.platform_msg_id)
        self.assertEqual(rebuilt["local_files"], [])
        self.assertNotIn("PRIVATE_", json.dumps(rebuilt))
        self.assertIsNone(self.store.message(turn["turn_id"], "other"))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT files FROM chat_messages").fetchone()[0], "[]")

    def test_prepare_sets_first_desktop_title_without_overwriting_custom_title(self):
        cid = self.store.prepare(self.message("empty", ""))["conversation_id"]
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT title FROM conversations WHERE id=?", (cid,)).fetchone()[0], "新对话")
        text = "第一条消息用作对话标题" * 4
        self.store.prepare(self.message("first", "  " + text + "  "))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT title FROM conversations WHERE id=?", (cid,)).fetchone()[0], text[:28])
            db.execute("UPDATE conversations SET title='用户命名' WHERE id=?", (cid,))
        self.store.prepare(self.message("later", "后续消息"))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT title FROM conversations WHERE id=?", (cid,)).fetchone()[0], "用户命名")
        self.assertEqual(self.store.desktop.messages(cid), [])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Optional Pillow required")
    def test_original_turn_attachment_bindings_and_event_rollback_together(self):
        from PIL import Image
        msg = self.message(text="看这张图")
        prepared = self.store.prepare(msg)
        output = io.BytesIO()
        Image.new("RGB", (20, 20), "red").save(output, format="PNG")
        image = self.store.attachments.upload(prepared["conversation_id"], output.getvalue(), "image.png", "upload")
        parts = [{"type": "text", "text": msg.text}, {"type": "image", "attachment_id": image["attachment_id"]}]
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_accept BEFORE INSERT ON agent_events
                WHEN NEW.kind='message.accepted' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.accept(msg, parts, prepared)
        with self.store.connect() as db:
            for table in ("chat_messages", "agent_turns", "message_attachment_sets", "message_attachments", "agent_conversation_state", "agent_events"):
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT last_referenced_at FROM attachments").fetchone()[0])
            db.execute("DROP TRIGGER fail_accept")
        turn = self.store.accept(msg, parts, prepared)
        self.assertEqual(self.store.attachments.parts_for_message(turn["conversation_id"], turn["source_message_key"]), parts)
        self.assertEqual(self.store.attachments.for_message(turn["conversation_id"], turn["source_message_key"])[0]["part_index"], 1)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Optional Pillow required")
    def test_completed_duplicate_uses_input_hash_even_if_image_was_lost(self):
        from PIL import Image
        msg = self.message(text="看图")
        prepared = self.store.prepare(msg)
        output = io.BytesIO()
        Image.new("RGB", (10, 10), "red").save(output, format="PNG")
        image = self.store.attachments.upload(prepared["conversation_id"], output.getvalue(), "image.png", "upload")
        parts = [{"type": "image", "attachment_id": image["attachment_id"], "label": ""}]
        turn = self.store.accept(msg, parts, prepared)
        self.complete(self.claim(turn))
        (self.store.attachments.root / (image["attachment_id"] + ".original")).unlink()
        repeated = self.store.accept(msg, parts, prepared)
        self.assertEqual(repeated["status"], "answered")
        self.assertFalse(repeated["fresh"])
        self.assertEqual(repeated["turn_id"], turn["turn_id"])
        with self.assertRaises(ReceptionStoreError) as raised:
            self.store.accept(replace(msg, text="不同问题"), parts, prepared)
        self.assertEqual(raised.exception.code, "message_conflict")

    def test_claim_serializes_pending_turns_without_serializing_other_conversations(self):
        first, second, other = self.accept(), self.accept("second"), self.accept(chat="chat-b")
        with self.assertRaises(ReceptionStoreError) as raised:
            self.claim(second)
        self.assertEqual(raised.exception.code, "conversation_busy")
        claimed = self.claim(first)
        self.assertEqual(self.claim(first)["owner_epoch"], claimed["owner_epoch"])
        self.assertEqual(self.claim(other)["status"], "interpreting")
        self.assertEqual([t["turn_id"] for t in self.store.pending(first["conversation_id"])], [first["turn_id"], second["turn_id"]])
        self.complete(claimed)
        later = self.claim(second)
        self.assertEqual(later["base_checkpoint_id"], "checkpoint-1")
        self.assertEqual(later["agent_thread_id"], claimed["agent_thread_id"])

    def test_lease_expiry_never_takes_over_live_or_unknown_owner(self):
        claim = self.claim()
        with self.store.connect() as db:
            db.execute("UPDATE agent_turns SET lease_until=0")
        new_owner = TurnOwner.current()
        with self.assertRaises(ReceptionStoreError):
            self.store.claim(claim["turn_id"], new_owner)
        with self.assertRaises(ReceptionStoreError) as raised:
            self.store.claim(claim["turn_id"], new_owner, recover=True, owner_dead_confirmed=True, conversation_lock_held=True)
        self.assertEqual(raised.exception.code, "turn_owner_unconfirmed")
        with patch("im_bridge.reception_store.process_started", side_effect=TimeoutError):
            with self.assertRaises(ReceptionStoreError):
                self.store.claim(claim["turn_id"], new_owner, recover=True, owner_dead_confirmed=True, conversation_lock_held=True)
        self.assertEqual(self.store.get(claim["turn_id"])["owner_epoch"], claim["owner_epoch"])

    def test_recovery_requires_dead_identity_and_lock_and_fences_old_owner(self):
        old = self.claim(owner=TurnOwner("old", 2 ** 30, "old process identity"))
        for proof in ({}, {"owner_dead_confirmed": True}, {"conversation_lock_held": True}):
            with self.assertRaises(ReceptionStoreError):
                self.store.claim(old["turn_id"], self.owner, recover=True, **proof)
        recovered = self.store.claim(old["turn_id"], self.owner, recover=True,
                                     owner_dead_confirmed=True, conversation_lock_held=True)
        self.assertEqual(recovered["owner_epoch"], old["owner_epoch"] + 1)
        self.assertNotEqual(recovered["agent_thread_id"], old["agent_thread_id"])
        for operation in (lambda: self.complete(old), lambda: self.store.renew(old), lambda: self.store.fail(old, "stale")):
            with self.assertRaises(ReceptionStoreError) as raised:
                operation()
            self.assertEqual(raised.exception.code, "stale_turn_owner")
        self.assertEqual(self.complete(recovered)["status"], "answered")

    def test_failed_first_thread_is_never_reused_without_committed_checkpoint(self):
        first = self.claim()
        self.store.fail(first, "provider_failed")
        second = self.claim(self.accept("second"))
        self.assertEqual(second["base_checkpoint_id"], "")
        self.assertNotEqual(first["agent_thread_id"], second["agent_thread_id"])
        self.assertEqual(self.store.state(first["conversation_id"])["last_committed_checkpoint_id"], "")

    def test_complete_commits_once_and_never_overwrites_visible_answer(self):
        claim = self.claim()
        first = self.complete(claim)
        again = self.complete(claim, "different-candidate", text="不得覆盖首次答案")
        self.assertEqual(first["result"], again["result"])
        self.assertEqual(again["applied_checkpoint_id"], "checkpoint-1")
        with self.store.connect() as db:
            final = db.execute("SELECT * FROM chat_messages WHERE role='assistant'").fetchall()
            events = db.execute("SELECT * FROM agent_events WHERE kind='turn.completed'").fetchall()
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["message_key"], "turn:" + claim["turn_id"] + ":final")
        self.assertEqual(len(events), 1)
        state = self.store.state(claim["conversation_id"])
        self.assertEqual(state["last_applied_event_seq"], events[0]["event_seq"])
        self.assertEqual(state["last_committed_checkpoint_id"], "checkpoint-1")

    def test_checkpoint_pointer_conflict_does_not_project_any_reply(self):
        claim = self.claim()
        with self.store.connect() as db:
            db.execute("UPDATE agent_conversation_state SET last_committed_checkpoint_id='changed'")
        with self.assertRaises(ReceptionStoreError) as raised:
            self.complete(claim)
        self.assertEqual(raised.exception.code, "checkpoint_conflict")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM chat_messages WHERE role='assistant'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM agent_events WHERE kind='turn.completed'").fetchone()[0], 0)
        self.assertEqual(self.store.get(claim["turn_id"])["status"], "interpreting")

    def test_incompatible_working_state_cannot_be_claimed_or_projected(self):
        turn = self.accept()
        with self.store.connect() as db:
            db.execute("UPDATE agent_conversation_state SET state_schema_version=2")
        with self.assertRaises(ReceptionStoreError):
            self.claim(turn)
        with self.store.connect() as db:
            db.execute("UPDATE agent_conversation_state SET state_schema_version=1")
        claim = self.claim(turn)
        with self.store.connect() as db:
            db.execute("UPDATE agent_conversation_state SET state_schema_version=2")
        with self.assertRaises(ReceptionStoreError):
            self.complete(claim)
        self.assertEqual(len(self.store.desktop.messages(turn["conversation_id"])), 1)

    def test_final_event_failure_rolls_back_reply_turn_memory_and_pointer(self):
        claim = self.claim()
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_complete BEFORE INSERT ON agent_events
                WHEN NEW.kind='turn.completed' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.complete(claim, memory_state={"summary": "must not commit", "summary_version": 1})
        self.assertEqual(self.store.get(claim["turn_id"])["status"], "interpreting")
        state = self.store.state(claim["conversation_id"])
        self.assertEqual(state["last_committed_checkpoint_id"], "")
        self.assertEqual(state["memory_state"], {})
        self.assertEqual(len(self.store.desktop.messages(claim["conversation_id"])), 1)
        with self.store.connect() as db:
            db.execute("DROP TRIGGER fail_complete")
        self.complete(claim)

    def test_memory_preserves_safe_fields_and_rejects_cross_conversation_sources(self):
        other = self.accept(chat="chat-b")
        claim = self.claim()
        for memory in ({"facts": [{"source_message_key": other["source_message_key"]}]},
                       {"attachment_ids": ["unknown-id"]}, {"source_turn_ids": [other["turn_id"]]},
                       {"conversation_id": other["conversation_id"]},
                       {"facts": [{"correction_message_key": other["source_message_key"]}]},
                       {"last_message_key": other["source_message_key"]},
                       {"summary": "data:image/png;base64,AAAA"}, {"secret": "api_key=synthetic-secret"},
                       {"unknown": b"bytes"}, {"summary": "x" * 65537}, {"number": float("nan")}):
            with self.subTest(keys=list(memory)):
                with self.assertRaises(ReceptionStoreError):
                    self.complete(claim, memory_state=memory)
        memory = {"facts": [{"text": "已确认目标", "source_message_key": claim["source_message_key"]}],
                  "pending_questions": ["预期是什么？"], "summary": "合成摘要", "summary_version": 1,
                  "goals": ["验证"], "constraints": [], "acceptance": [], "candidates": [],
                  "topic": {"text": "", "source_message_key": ""}, "last_message_key": "",
                  "status": "active", "future_safe_field": {"value": True}}
        self.complete(claim, memory_state=memory)
        self.assertEqual(self.store.state(claim["conversation_id"])["memory_state"], memory)

    def test_memory_preflight_is_read_only_and_rejects_foreign_sources(self):
        turn, other = self.accept(), self.accept(chat="chat-b")
        with self.store.connect() as db:
            before = list(db.iterdump())
        self.assertEqual(self.store.validate_memory(turn["conversation_id"], {}), {})
        memory = {"facts": [{"source_message_key": turn["source_message_key"], "text": "本会话事实"}]}
        checked = self.store.validate_memory(turn["conversation_id"], memory)
        self.assertEqual(checked, memory)
        self.assertIsNot(checked, memory)
        with self.assertRaises(ReceptionStoreError) as raised:
            self.store.validate_memory(turn["conversation_id"], {"last_message_key": other["source_message_key"]})
        self.assertEqual(raised.exception.code, "memory_source_mismatch")
        with self.store.connect() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_memory_module_defaults_and_user_facts_validate_and_project(self):
        if importlib.util.find_spec("pydantic") is None:
            self.skipTest("P3 memory requires Pydantic 2")
        import pydantic
        if not hasattr(pydantic.BaseModel, "model_validate"):
            self.skipTest("P3 memory requires Pydantic 2")
        from im_bridge.reception_memory import TrustedSource, empty_memory, update_memory

        empty_turn = self.accept("empty", chat="empty-memory")
        empty = empty_memory(empty_turn["conversation_id"])
        self.assertEqual(self.store.validate_memory(empty_turn["conversation_id"], empty), empty)
        self.complete(self.claim(empty_turn), memory_state=empty)

        turn = self.accept(text="修复登录页，使用蓝色")
        cid, key = turn["conversation_id"], turn["source_message_key"]
        source = TrustedSource(cid, key, "修复登录页，使用蓝色")
        memory = update_memory({}, {
            "facts": [{"text": "使用蓝色", "source_message_key": key}],
            "candidates": [{"title": "修复登录页", "source_message_key": key}],
        }, conversation_id=cid, sources=[source], current_message_key=key)
        self.assertEqual(memory["facts"][0]["attachment_id"], "")
        self.assertEqual(memory["facts"][0]["correction_message_key"], "")
        self.assertEqual(memory["candidates"][0]["topic"]["source_message_key"], "")
        self.assertEqual(self.store.validate_memory(cid, memory), memory)
        self.complete(self.claim(turn), memory_state=memory)
        self.assertEqual(self.store.state(cid)["memory_state"], memory)

        correction = self.accept("correction", "改成绿色")
        correction_key = correction["source_message_key"]
        corrected = update_memory(memory, {"action": "correct", "evidence": "改成绿色",
            "facts": [{"text": "改成绿色", "source_message_key": correction_key,
                       "supersedes": [memory["facts"][0]["id"]]}]},
            conversation_id=cid, sources=[source, TrustedSource(cid, correction_key, "改成绿色")],
            current_message_key=correction_key)
        self.assertEqual(self.store.validate_memory(cid, corrected), corrected)
        self.complete(self.claim(correction), checkpoint="checkpoint-2", memory_state=corrected)
        self.assertEqual(self.store.state(cid)["memory_state"], corrected)

        # An absent optional fact image is valid; an empty image collection
        # element or a nonempty unknown image reference is not.
        for bad in ({"attachment_ids": [""]}, {"facts": [{"attachment_id": "unknown"}]}):
            with self.subTest(bad=bad), self.assertRaises(ReceptionStoreError):
                self.store.validate_memory(cid, bad)

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Optional Pillow required")
    def test_memory_attachment_source_must_match_its_original_message_binding(self):
        from PIL import Image
        msg = self.message(text="图片")
        prepared = self.store.prepare(msg)
        output = io.BytesIO()
        Image.new("RGB", (10, 10), "red").save(output, format="PNG")
        meta = self.store.attachments.upload(prepared["conversation_id"], output.getvalue(), "image.png", "upload")
        turn = self.store.accept(msg, [{"type": "image", "attachment_id": meta["attachment_id"]}], prepared)
        claim = self.claim(turn)
        another = self.accept("another", "没有图片")
        with self.assertRaises(ReceptionStoreError):
            self.complete(claim, memory_state={"attachment_sources": {meta["attachment_id"]: another["source_message_key"]}})
        memory = {"attachment_ids": [meta["attachment_id"]],
                  "attachment_sources": {meta["attachment_id"]: turn["source_message_key"]}}
        self.complete(claim, memory_state=memory)
        self.assertEqual(self.store.state(turn["conversation_id"])["memory_state"], memory)

    def test_invalid_or_engineering_queued_output_cannot_be_projected(self):
        claim = self.claim()
        for result in (AgentResult(True, text="api_key=synthetic-secret", reception_status="answered"),
                       AgentResult(True, text="已排队", reception_status="engineering_queued"),
                       AgentResult(True, text="答复", reception_status="answered", native_session_id="not-reception"),
                       AgentResult(True, text="答复", reception_status="answered", files=["/private/file"])):
            with self.assertRaises(ReceptionStoreError):
                self.store.complete(claim, "checkpoint", result)
        self.assertEqual(self.store.get(claim["turn_id"])["status"], "interpreting")

    def test_reconciliation_does_not_occupy_final_key_or_advance_checkpoint(self):
        claim = self.claim()
        pending = self.store.fail(claim, "projection_unknown", status="needs_reconciliation")
        self.assertEqual(pending["status"], "needs_reconciliation")
        self.assertEqual(len(self.store.desktop.messages(claim["conversation_id"])), 1)
        self.assertEqual(self.store.state(claim["conversation_id"])["last_committed_checkpoint_id"], "")
        # The checkpoint adapter may project a verified old-owner terminal result
        # under its lock without changing the old provenance epoch first.
        self.complete(claim)
        self.assertEqual(len(self.store.desktop.messages(claim["conversation_id"])), 2)

    def test_history_reads_legacy_and_new_final_keys_with_boundaries(self):
        legacy = self.message("legacy", "旧问题")
        cid, key, _ = self.store.desktop.receive(legacy)
        self.store.desktop.reply(cid, key, OutgoingMessage(text="旧回答"))
        claim = self.claim(self.accept("new", "新问题"))
        self.complete(claim, text="新回答")
        current = self.accept("current", "当前问题")
        history = self.store.history(cid, current["source_message_key"], 10)
        self.assertEqual([item["text"] for item in history], ["旧问题", "新问题"])
        self.assertEqual([item["assistant"] for item in history], ["旧回答", "新回答"])
        self.assertEqual(history[0]["parts"], [{"type": "text", "text": "旧问题"}])
        self.assertEqual(self.store.history(cid, current["source_message_key"], 1)[0]["text"], "新问题")
        with self.assertRaises(ReceptionStoreError):
            self.store.history("wrong-conversation", current["source_message_key"], 10)
        with self.assertRaises(ReceptionStoreError):
            self.store.accept(legacy)

    def test_two_process_accepts_create_one_source_turn_and_event(self):
        script = """import json,sys
from im_bridge.config_loader import Config,SessionConfig
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_store import ReceptionStore
s=ReceptionStore(Config(session=SessionConfig(db_path=sys.argv[1])))
t=s.accept(IncomingMessage('desktop','synthetic','text','process-chat','owner',is_direct=True,platform_msg_id='same'))
print(json.dumps({'turn_id':t['turn_id'],'fresh':t['fresh']}))
"""
        processes = [subprocess.Popen([sys.executable, "-c", script, self.config.session.db_path],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            results.append(json.loads(stdout))
        self.assertEqual(results[0]["turn_id"], results[1]["turn_id"])
        self.assertEqual(sorted(result["fresh"] for result in results), [False, True])

    def test_schema_is_additive_idempotent_and_rejects_future_version(self):
        first = self.accept()
        ReceptionStore(self.config)
        with self.store.connect() as db:
            versions = db.execute("SELECT version FROM schema_migrations WHERE component='reception'").fetchall()
            self.assertEqual([row[0] for row in versions], [1, 2])
            for table in ("engineering_jobs", "delivery_outbox"):
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone())
            db.execute("INSERT INTO schema_migrations VALUES ('reception',4,1)")
        with self.assertRaises(ReceptionStoreError) as raised:
            ReceptionStore(self.config)
        self.assertEqual(raised.exception.code, "unsupported_reception_schema")
        self.assertEqual(self.store.get(first["turn_id"])["input_hash"], first["input_hash"])

    def test_p3_check_constraint_migration_preserves_rows_references_and_extra_columns(self):
        claim = self.claim()
        self.complete(claim)
        with self.store.connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            original = db.execute("SELECT sql FROM sqlite_master WHERE name='agent_turns'").fetchone()[0]
            old = original.replace("CREATE TABLE agent_turns", "CREATE TABLE old_turns", 1)
            old = old.replace("'engineering_simulated','engineering_queued'", "'engineering_simulated'")
            db.execute(old)
            db.execute("INSERT INTO old_turns SELECT * FROM agent_turns")
            db.execute("DROP TABLE agent_turns")
            db.execute("ALTER TABLE old_turns RENAME TO agent_turns")
            db.execute("ALTER TABLE agent_turns ADD COLUMN retained_column TEXT NOT NULL DEFAULT 'keep'")
            db.execute("DELETE FROM schema_migrations WHERE component='reception' AND version=2")
            before = [tuple(r) for r in db.execute("SELECT * FROM agent_turns")]
            messages = [tuple(r) for r in db.execute("SELECT * FROM chat_messages")]
            events = [tuple(r) for r in db.execute("SELECT * FROM agent_events")]
        ReceptionStore(self.config)
        ReceptionStore(self.config)
        with self.store.connect() as db:
            self.assertEqual(before, [tuple(r) for r in db.execute("SELECT * FROM agent_turns")])
            self.assertEqual(messages, [tuple(r) for r in db.execute("SELECT * FROM chat_messages")])
            self.assertEqual(events, [tuple(r) for r in db.execute("SELECT * FROM agent_events")])
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_mislabeled_v1_schema_is_not_silently_registered_as_v2(self):
        self.accept()
        with self.store.connect() as db:
            db.execute("DELETE FROM schema_migrations WHERE component='reception' AND version=2")
        with self.assertRaises(ReceptionStoreError):
            ReceptionStore(self.config)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT MAX(version) FROM schema_migrations WHERE component='reception'").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
