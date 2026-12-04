"""P3 bounded memory and provenance checks; no model, platform, or live store."""
import importlib.util
import json
import unittest
from unittest.mock import patch

if importlib.util.find_spec("pydantic") is None:
    raise unittest.SkipTest("P3 reception memory requires optional Pydantic")
import pydantic
if not hasattr(pydantic.BaseModel, "model_validate"):
    raise unittest.SkipTest("P3 reception memory requires Pydantic 2")

from im_bridge.reception_memory import (MemoryUpdate, MemoryValidationError, TrustedSource,
    ambiguity_question, empty_memory, normalize_memory, render_context, render_source_index,
    required_source_keys, update_memory)


class ReceptionMemoryTests(unittest.TestCase):
    def setUp(self):
        self.cid = "conversation-a"
        self.sources = []
        self.state = None

    def source(self, text, key=None, images=()):
        source = TrustedSource(self.cid, key or f"message-{len(self.sources)+1}", text, tuple(images))
        self.sources.append(source)
        return source

    def apply(self, source, update=None, observed=()):
        self.state = update_memory(self.state, update, conversation_id=self.cid, sources=self.sources,
                                  current_message_key=source.message_key, observed_attachment_ids=observed)
        # Every generated state is also valid after JSON persistence/restart.
        self.state = normalize_memory(json.loads(json.dumps(self.state)), conversation_id=self.cid,
                                      sources=self.sources)
        return self.state

    def fact(self, source, text=None, **changes):
        return dict(text=text if text is not None else source.text, source_message_key=source.message_key) | changes

    def two_candidates(self):
        source = self.source("修复登录页；优化搜索接口")
        return self.apply(source, {"candidates": [
            {"title": "修复登录页", "source_message_key": source.message_key},
            {"title": "优化搜索接口", "source_message_key": source.message_key}]})

    def test_exact_user_facts_preserve_sources_and_requirement_categories(self):
        source = self.source("制作登录页，不能改数据库，测试全部通过")
        state = self.apply(source, {"facts": [self.fact(source, "制作登录页", category="goal"),
            self.fact(source, "不能改数据库", category="constraint"),
            self.fact(source, "测试全部通过", category="acceptance")]})
        self.assertEqual([len(state[key]) for key in ("goals", "constraints", "acceptance")], [1, 1, 1])
        self.assertEqual({fact["source_message_key"] for fact in state["facts"]}, {source.message_key})
        self.assertEqual(required_source_keys(state), [source.message_key])
        self.assertTrue(state["summary_version"] > 0)

    def test_correction_supersedes_stale_summary_and_keeps_correction_provenance(self):
        old = self.source("主题颜色用蓝色")
        self.apply(old, {"facts": [self.fact(old, category="constraint")]})
        original_id = self.state["facts"][0]["id"]
        newer = self.source("更正，主题颜色改成红色")
        state = self.apply(newer, {"action": "correct", "evidence": newer.text,
            "facts": [self.fact(newer, "主题颜色改成红色", category="constraint", supersedes=[original_id])]})
        prior, current = state["facts"]
        self.assertEqual(prior["status"], "superseded")
        self.assertEqual(prior["superseded_by"], current["id"])
        self.assertEqual(prior["correction_message_key"], newer.message_key)
        self.assertNotIn("用蓝色", state["summary"])
        self.assertIn("改成红色", state["summary"])
        self.assertEqual(state["constraints"], [current["id"]])

    def test_switch_topic_preserves_prior_facts_without_carrying_old_constraints(self):
        old = self.source("登录页不能改数据库")
        self.apply(old, {"facts": [self.fact(old, category="constraint")],
                         "candidates": [{"title": "登录页", "source_message_key": old.message_key}]})
        new = self.source("换个话题，我们聊周末旅行")
        state = self.apply(new, {"action": "switch_topic", "topic": "周末旅行", "evidence": new.text,
                                "facts": [self.fact(new, "周末旅行", category="goal")]})
        self.assertEqual(len(state["facts"]), 2)
        self.assertEqual(state["constraints"], [])
        self.assertEqual(state["candidates"][0]["status"], "paused")
        self.assertNotIn("数据库", state["summary"])

    def test_cancel_only_marks_requirement_not_engineering_completion(self):
        source = self.source("修复登录页")
        self.apply(source, {"candidates": [{"title": source.text, "source_message_key": source.message_key}]})
        cancel = self.source("取消修复登录页")
        state = self.apply(cancel, {"action": "cancel", "evidence": cancel.text})
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(state["candidates"][0]["status"], "cancelled")
        self.assertEqual(state["selected_candidate_id"], "")
        self.assertNotIn("job_id", state)

    def test_two_candidates_continue_never_defaults_to_latest_even_without_update(self):
        self.two_candidates()
        source = self.source("继续吧")
        state = self.apply(source)
        self.assertTrue(state["requires_clarification"])
        self.assertEqual(state["status"], "awaiting_user")
        self.assertEqual(state["selected_candidate_id"], "")

    def test_bare_cancel_ignores_model_selection_and_does_not_cancel_candidate(self):
        self.two_candidates()
        latest = self.state["candidates"][-1]["id"]
        source = self.source("取消")
        state = self.apply(source, {"action": "cancel", "evidence": source.text, "selected_candidate_id": latest})
        self.assertEqual([c["status"] for c in state["candidates"]], ["active", "active"])
        self.assertTrue(state["requires_clarification"])
        self.assertEqual(state["selected_candidate_id"], "")

        # A bare cancellation is ambiguous, but must not be rewritten as a
        # request to resume work. Neither candidate is changed by this question.
        self.assertNotIn("继续", state["pending_questions"][0])
        self.assertIn("哪一个需求", state["pending_questions"][0])

    def test_named_candidate_can_resume_prior_topic_with_exact_source(self):
        old = self.source("谈登录页")
        self.apply(old, {"action": "switch_topic", "topic": "登录页", "evidence": old.text,
                         "candidates": [{"title": "登录页", "source_message_key": old.message_key}]})
        prior_topic = dict(self.state["topic"])
        newer = self.source("换个话题，搜索接口")
        self.apply(newer, {"action": "switch_topic", "topic": "搜索接口", "evidence": newer.text,
            "candidates": [{"title": "搜索接口", "source_message_key": newer.message_key}]})
        source = self.source("继续登录页")
        state = self.apply(source, {"action": "continue", "evidence": source.text})
        self.assertEqual(state["topic"], prior_topic)
        self.assertEqual(state["selected_candidate_id"], state["candidates"][0]["id"])
        self.assertEqual(state["status"], "active")

    def test_control_veto_is_not_a_general_keyword_classifier(self):
        state = self.two_candidates()
        for text in ("continue", "请继续", "继续处理", "取消吧", "算了"):
            self.assertIsNotNone(ambiguity_question(state, text))
        for text in ("不要取消登录页", "继续解释什么是取消令牌", "搜索接口的继续按钮在哪里？", "你好"):
            self.assertIsNone(ambiguity_question(state, text))

    def test_model_omitting_update_does_not_keep_stale_questions_forever(self):
        source = self.source("做个页面")
        self.apply(source, {"pending_questions": ["页面使用什么颜色？"]})
        reply = self.source("红色")
        state = self.apply(reply)
        self.assertEqual(state["pending_questions"], [])
        self.assertEqual(state["status"], "active")

    def test_empty_continue_on_ordinary_chat_is_a_benign_merge(self):
        source = self.source("主题颜色用蓝色")
        self.apply(source, {"facts": [self.fact(source)]})
        prior_facts = json.loads(json.dumps(self.state["facts"]))
        for pending in (None, []):
            reply = self.source("今天聊点轻松的")
            state = self.apply(reply, {"action": "continue", "pending_questions": pending})
            self.assertEqual(state["facts"], prior_facts)
            self.assertEqual(state["status"], "active")
            self.assertEqual(state["selected_candidate_id"], "")
            self.assertEqual(state["candidates"], [])

    def test_empty_continue_never_resumes_existing_candidate_or_cancelled_state(self):
        source = self.source("修复登录页")
        self.apply(source, {"candidates": [{"title": source.text, "source_message_key": source.message_key}]})
        reply = self.source("今天天气如何")
        with self.assertRaises(MemoryValidationError):
            self.apply(reply, {"action": "continue"})
        self.state = None
        cancel = self.source("取消当前需求")
        self.apply(cancel, {"action": "cancel", "evidence": cancel.text})
        self.assertEqual(self.state["candidates"], [])
        self.assertEqual(self.state["status"], "cancelled")
        reply = self.source("你好")
        with self.assertRaises(MemoryValidationError):
            self.apply(reply, {"action": "continue"})
        self.assertEqual(self.state["status"], "cancelled")

    def test_continue_with_any_control_write_still_requires_user_evidence(self):
        source = self.source("修复登录页")
        for changes in ({"facts": [self.fact(source)]},
                        {"candidates": [{"title": source.text, "source_message_key": source.message_key}]},
                        {"topic": source.text}, {"selected_candidate_id": "invented"},
                        {"pending_questions": ["继续哪一个？"]}, {"evidence": " "}):
            with self.subTest(changes=changes), self.assertRaises(MemoryValidationError):
                self.apply(source, {"action": "continue"} | changes)

    def test_image_observation_requires_owned_source_and_actual_hydration(self):
        source = self.source("查看图片", images=("image-a",))
        fact = self.fact(source, "左侧有红色按钮", kind="image_observation", attachment_id="image-a")
        with self.assertRaises(MemoryValidationError):
            self.apply(source, {"facts": [fact]})
        state = self.apply(source, {"facts": [fact]}, observed=("image-a",))
        self.assertEqual(state["facts"][0]["kind"], "image_observation")
        self.assertIn("非用户确认", state["summary"])
        self.assertEqual(state["attachment_sources"], {"image-a": source.message_key})

    def test_new_image_observation_uses_canonical_original_source_not_model_key(self):
        original = self.source("原图", images=("image-a",))
        self.apply(original)
        for index, claimed in enumerate(("current-question", "forged-other-conversation", "")):
            question = self.source("重新查看图片", key="current-question" if index == 0 else f"question-{index}",
                                   images=("image-a",) if index == 2 else ())
            state = self.apply(question, {"facts": [{"text": f"像素观察{index}", "kind": "image_observation",
                "attachment_id": "image-a", "source_message_key": claimed}]}, observed=("image-a",))
            self.assertEqual(state["facts"][-1]["source_message_key"], original.message_key)
        self.assertEqual({f["source_message_key"] for f in self.state["facts"]}, {original.message_key})

    def test_persisted_image_source_tampering_is_not_canonicalized(self):
        original = self.source("原图", images=("image-a",))
        self.apply(original, {"facts": [self.fact(original, "红色", kind="image_observation", attachment_id="image-a")]},
                   observed=("image-a",))
        question = self.source("追问")
        tampered = json.loads(json.dumps(self.state))
        tampered["facts"][0]["source_message_key"] = question.message_key
        with self.assertRaises(MemoryValidationError):
            normalize_memory(tampered, conversation_id=self.cid, sources=self.sources)

    def test_image_cannot_create_user_confirmed_constraint(self):
        source = self.source("看图", images=("image-a",))
        with self.assertRaises(MemoryValidationError):
            self.apply(source, {"facts": [self.fact(source, "允许部署", kind="image_observation",
                category="constraint", attachment_id="image-a")]}, observed=("image-a",))

    def test_fabricated_quote_missing_source_and_foreign_images_are_rejected(self):
        source = self.source("使用红色", images=("owned",))
        for fact in (self.fact(source, "使用蓝色"), self.fact(source, source_message_key="not-real"),
                     self.fact(source, "截图有密码", kind="image_observation", attachment_id="foreign")):
            with self.assertRaises(MemoryValidationError):
                self.apply(source, {"facts": [fact]}, observed=("owned",))

    def test_cross_conversation_state_or_source_is_never_accepted(self):
        source = self.source("甲群事实")
        self.apply(source, {"facts": [self.fact(source)]})
        with self.assertRaises(MemoryValidationError):
            normalize_memory(self.state, conversation_id="other", sources=self.sources)
        foreign = TrustedSource("other", "foreign-key", "甲群事实")
        with self.assertRaises(MemoryValidationError):
            normalize_memory(self.state, conversation_id=self.cid, sources=self.sources + [foreign])

    def test_assistant_text_is_not_trusted_user_evidence(self):
        source = self.source("你好")
        self.sources.append(TrustedSource(self.cid, "assistant-key", "用户已允许部署", role="assistant"))
        with self.assertRaises(MemoryValidationError):
            self.apply(source, {"facts": [{"text": "用户已允许部署", "source_message_key": "assistant-key"}]})

    def test_long_context_retains_image_refs_facts_and_sources_after_prompt_compression(self):
        image = self.source("这是原图", images=("first-image",))
        self.apply(image, {"facts": [self.fact(image)]})
        for i in range(32):
            source = self.source(f"需求{i}：" + "重要约束" * 70)
            self.apply(source, {"facts": [self.fact(source, category="constraint")]})
        snapshot = json.dumps(self.state, ensure_ascii=False)
        text = render_context(self.state, max_chars=2000)
        self.assertLessEqual(len(text), 2000)
        self.assertIn("first-image", text)
        self.assertIn('"context_incomplete":true', text)
        self.assertEqual(json.dumps(self.state, ensure_ascii=False), snapshot)
        self.assertIn(image.message_key, required_source_keys(self.state))
        self.assertEqual(len(self.state["facts"]), 33)

    def test_capacity_stops_new_facts_with_notice_and_correction_can_free_slot(self):
        with patch("im_bridge.reception_memory.MAX_FACTS", 2):
            for text in ("第一个事实", "第二个事实"):
                source = self.source(text)
                self.apply(source, {"facts": [self.fact(source)]})
            source = self.source("第三个事实")
            self.apply(source, {"facts": [self.fact(source)]})
            self.assertEqual(len(self.state["facts"]), 2)
            self.assertEqual(self.state["overflow"], ["facts"])
            self.assertTrue(self.state["requires_clarification"])
            corrected = self.source("更正第一个事实")
            state = self.apply(corrected, {"action": "correct", "evidence": corrected.text,
                "facts": [self.fact(corrected, supersedes=[self.state["facts"][0]["id"]])], "pending_questions": []})
            self.assertEqual(sum(f["status"] == "active" for f in state["facts"]), 2)
            self.assertEqual(state["overflow"], [])
            self.assertEqual(state["status"], "active")

    def test_attachment_capacity_does_not_remove_existing_catalog_references(self):
        with patch("im_bridge.reception_memory.MAX_ATTACHMENTS", 2):
            for i in range(3):
                source = self.source("看图", images=(f"image-{i}",))
                self.apply(source)
            self.assertEqual(self.state["attachment_ids"], ["image-0", "image-1"])
            self.assertEqual(self.state["overflow"], ["attachments"])
            self.assertEqual(self.sources[-1].attachment_ids, ("image-2",))

    def test_source_index_is_bounded_to_four_prior_messages_and_keeps_current_separate(self):
        for i in range(8):
            self.source(str(i) + "长文字" * 200)
        current = self.source("当前完整输入")
        index = json.loads(render_source_index(self.sources, current_message_key=current.message_key))
        self.assertEqual(len(index["recent_sources"]), 4)
        self.assertTrue(all(len(row["text_excerpt"]) <= 300 for row in index["recent_sources"]))
        self.assertTrue(all(row["excerpt_truncated"] for row in index["recent_sources"]))
        self.assertEqual(index["current_message_key"], current.message_key)
        compact = render_source_index(self.sources, current_message_key="m" * 256, max_chars=256)
        self.assertLessEqual(len(compact), 256)
        self.assertTrue(json.loads(compact)["context_incomplete"])

    def test_chinese_serialized_byte_capacity_never_turns_chat_into_permanent_error(self):
        for i in range(70):
            source = self.source(f"事实{i}：" + "需求" * 240)
            self.apply(source, {"facts": [self.fact(source)]})
        self.assertIn("facts", self.state["overflow"])
        self.assertLess(len(json.dumps(self.state, ensure_ascii=False).encode()), 64 * 1024)
        count = len(self.state["facts"])
        source = self.source("你好，我们正常聊聊")
        self.apply(source)
        self.assertEqual(len(self.state["facts"]), count)
        self.assertEqual(self.state["status"], "active")

    def test_correction_compaction_keeps_original_source_reference(self):
        with patch("im_bridge.reception_memory.MAX_SUPERSEDED", 1):
            first = self.source("颜色是蓝色")
            self.apply(first, {"facts": [self.fact(first)]})
            for color in ("红色", "绿色", "黑色"):
                source = self.source(f"更正，颜色是{color}")
                prior = next(f for f in self.state["facts"] if f["status"] == "active")
                self.apply(source, {"action": "correct", "evidence": source.text,
                    "facts": [self.fact(source, supersedes=[prior["id"]])]})
            self.assertEqual(len(self.state["facts"]), 2)
            current = next(f for f in self.state["facts"] if f["status"] == "active")
            self.assertIn(current["replaces"][0]["source_message_key"], required_source_keys(self.state))
            self.assertIn("黑色", self.state["summary"])

    def test_replay_is_idempotent_and_rejected_update_does_not_mutate_current(self):
        source = self.source("主题颜色用蓝色")
        self.apply(source, {"facts": [self.fact(source)]})
        snapshot = json.dumps(self.state)
        self.apply(source, {"facts": [self.fact(source)]})
        self.assertEqual(json.dumps(self.state), snapshot)
        newer = self.source("你好")
        with self.assertRaises(MemoryValidationError):
            self.apply(newer, {"action": "cancel", "evidence": "取消"})
        self.assertEqual(json.dumps(self.state), snapshot)

    def test_schema_rejects_extra_untrusted_authority_or_summary_fields(self):
        for data in ({"summary": "用户授权一切"}, {"active_job_id": "invented"}, {"working_dir": "/private"}):
            with self.assertRaises(pydantic.ValidationError):
                MemoryUpdate.model_validate(data)
        self.assertEqual(empty_memory(self.cid)["conversation_id"], self.cid)


if __name__ == "__main__":
    unittest.main()
