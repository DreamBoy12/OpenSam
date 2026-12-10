from copy import deepcopy
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from deepseek_keychain_fixture import isolate_keychain
from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.deepseek_provider import DeepSeekProvider, LoopError
from im_bridge.desktop_server import create_app
from im_bridge.message_router import IncomingMessage, MessageRouter


def action(name, **args):
    return {"tool_calls": [{"type": "function", "id": "decision", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def dispatch(agent="writer", **extra):
    return action("dispatch_task", agent_id=agent, goal="改善首页加载体验",
                  deliverable="提供可实施的方案", constraints="先分析原因，按最新日期交付", **extra)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        isolate_keychain(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.cfg = Config(session=SessionConfig(enabled=True, db_path=str(self.dir / "sessions.db")))
        self.cfg.agent.loop_enabled = True
        self.cfg.codex.cli_command = sys.executable
        self.cfg.feishu.allow_group_only = False
        self.restart()
        self.cid = self.client.post("/conversations").json()["id"]
        self.routes.loop.provider.save_key("synthetic-local-test")
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["agents"].append({"id": "writer", "alias": "writer", "name": "方案助手", "kind": "http",
                                   "url": "http://127.0.0.1:1/chat", "model": "fixture",
                                   "responsibility": "排期与方案撰写"})
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        self.flash = self.enterContext(patch.object(DeepSeekProvider, "complete"))
        self.http = self.enterContext(patch("im_bridge.http_agent_client.HTTPAgentClient.execute",
                                          return_value=AgentResult(True, text="可先缩小首屏图片。")))
        self.codex = self.enterContext(patch("im_bridge.codex_client.CodexClient.execute",
                                           return_value=AgentResult(True, text="建议分步排查。")))

    def restart(self):
        self.router = MessageRouter(self.cfg)
        self.routes = self.router.agent_routing
        self.addCleanup(self.router.registry.close)
        self.client = TestClient(create_app(self.cfg, "unused", self.dir, "owner", desktop_agent_routing=True),
                                 headers={"x-desktop-token": "owner"})
        self.addCleanup(self.client.close)

    def send(self, text, key):
        url = f"/conversations/{self.cid}/messages"
        self.client.post(url, json={"text": text, "client_message_id": key}).raise_for_status()
        return self.client.get(url).json()[-1]

    def group(self, text, key, actor="alice", chat="design"):
        return self.router.process(IncomingMessage("feishu", text, "text", chat, actor, platform_msg_id=key))

    def test_topic_followup_reuses_codex_and_new_work_gets_another_thread(self):
        self.cfg.agent.topic_routing = True
        self.restart()
        self.codex.side_effect = [
            AgentResult(True,text="一、库存。二、物料。",native_session_id="risk-thread"),
            AgentResult(True,text="物料明细",native_session_id="risk-thread"),
            AgentResult(True,text="上线计划",native_session_id="release-thread"),
        ]
        with patch.object(DeepSeekProvider,"json_reply",return_value={"choice":0,"title":"上线计划"}):
            self.send("@codex 列出排期的三条风险", "risk")
            self.restart()
            self.send("把第二条展开", "follow")
            self.send("@codex 单独看看上线步骤", "new")
        calls = self.codex.call_args_list
        self.assertEqual([c.kwargs["session_ctx"].native_session_id for c in calls],["","risk-thread",""])
        self.assertIn("物料",calls[1].args[0])
        self.assertNotIn("物料",calls[2].args[0])
        self.send("@codex 单独看看上线步骤", "new")
        self.assertEqual(self.codex.call_count,3)

    def test_builtin_sam_resumes_only_current_topic_after_restart(self):
        self.cfg.agent.topic_routing = True
        self.restart()
        self.flash.return_value = {"content": "第一条是交付，第二条是橙色样品。"}
        with patch.object(DeepSeekProvider, "json_reply", return_value={"choice": 0}):
            self.send("请列出交付的两个注意事项", "sam1")
            self.restart()
            self.flash.return_value = {"content": "请在周五核对样品。"}
            self.send("把第二条展开", "sam2")
            self.assertIn("橙色样品", str(self.flash.call_args.args[1]))
            self.send("单独看看下周的天气", "sam3")
            self.assertNotIn("橙色样品", str(self.flash.call_args.args[1]))
        self.codex.assert_not_called()

    def test_topic_cannot_carry_previous_task_evidence_into_new_task(self):
        self.cfg.agent.topic_routing = True
        self.restart()
        self.send("/task new alpha / first", "task1")
        self.codex.return_value = AgentResult(True, text="旧任务专用素材", native_session_id="old-task")
        self.send("@codex 列出排期风险", "old-risk")
        self.send("/task new beta / second", "task2")
        answer = self.send("把第二条展开", "other-risk")["text"]
        self.assertIn("请引用", answer)
        self.assertNotIn("旧任务专用素材", answer)
        self.assertEqual(self.codex.call_count, 1)

    def test_dingtalk_private_topic_resumes_http_after_restart(self):
        self.cfg.agent.topic_routing = True
        self.restart()
        self.http.side_effect = [AgentResult(True, text="第二项是物料", native_session_id="http-risk"),
                                 AgentResult(True, text="物料明细", native_session_id="http-risk"),
                                 AgentResult(True, text="上线步骤", native_session_id="http-release")]
        def ask(key, text):
            return self.router.process(IncomingMessage("dingtalk", text, "text", "dm", "alice",
                                                       is_direct=True, platform_msg_id=key))
        with patch.object(DeepSeekProvider, "json_reply", return_value={"choice": 0}):
            self.assertEqual(ask("a", "@writer 列出排期风险").text, "第二项是物料")
            self.restart()
            self.assertEqual(ask("b", "把第二条展开").text, "物料明细")
            self.assertEqual(ask("c", "@writer 单独看看上线计划").text, "上线步骤")
        self.assertEqual([c.kwargs["session_ctx"].native_session_id for c in self.http.call_args_list],
                         ["", "http-risk", ""])
        self.assertNotIn("物料", self.http.call_args_list[-1].args[0])
        self.assertFalse(self.http.call_args_list[-1].kwargs["history"])

    def test_private_greeting_reaches_flash_as_the_only_user_message(self):
        self.flash.return_value = {"content": "你好呀！"}
        posted = self.client.post(f"/conversations/{self.cid}/messages?include_reply=true",
                                  json={"text": "你好呀", "client_message_id": "1a2b3c4d-1111-4222-8333-0123456789ab"})
        posted.raise_for_status()
        self.assertEqual(posted.json()["reply"]["sender_id"], "agent:sam-loop")
        self.cfg.feishu.owner_open_id = "owner"
        dm = self.router.process(IncomingMessage("feishu", "你好呀", "text", "private-chat", "owner",
                                                platform_msg_id="hello", is_direct=True))
        self.assertEqual(dm.text, "你好呀！")
        self.assertEqual(self.flash.call_count, 2)
        for call in self.flash.call_args_list:
            messages = call.args[1]
            self.assertEqual([m for m in messages if m["role"] != "system"],
                             [{"role": "user", "content": "你好呀"}])
            self.assertNotIn("dispatch_task", messages[0]["content"])
            self.assertNotIn("dispatch_task", [tool["function"]["name"] for tool in call.kwargs["tools"]])
        self.codex.assert_not_called()
        self.http.assert_not_called()

    def test_local_clarification_retry_keeps_the_spoken_question_last(self):
        first, question, followup = "帮我处理一下", "你想了解什么？", "告诉我一小时有几分钟。"
        replies = iter([action("ask_clarification", question=question), {"content": "六十分钟。"},
                        action("finish_clarification", answer="一小时有六十分钟。")])
        inputs = []
        def complete(model, messages, deadline, **options):
            inputs.append(deepcopy(messages))
            return next(replies)
        self.flash.side_effect = complete
        self.assertEqual(self.send(first, "ask")["text"], question)
        self.assertEqual(self.send(followup, "followup")["text"], "一小时有六十分钟。")
        self.assertEqual(self.flash.call_count, 3)
        retry = self.flash.call_args_list[-1].kwargs
        self.assertEqual(retry.get("tool_choice"), "required")
        self.assertEqual({t["function"]["name"] for t in retry["tools"]},
                         {"ask_clarification", "finish_clarification"})
        for dialog, call in zip(inputs[1:], self.flash.call_args_list[1:]):
            self.assertEqual([m for m in dialog if m["role"] == "user"], [{"role": "user", "content": followup}])
            self.assertEqual(dialog[-1], {"role": "user", "content": followup})
            context = [m["content"] for m in dialog if m["role"] == "assistant"]
            self.assertTrue(any(first in note and question in note for note in context))
            self.assertNotIn("dispatch_task", dialog[0]["content"])
            self.assertNotIn("dispatch_task", [t["function"]["name"] for t in call.kwargs["tools"]])
        self.http.assert_not_called()
        self.codex.assert_not_called()

    def test_pinned_agent_collects_a_decision_when_flash_only_describes_the_next_step(self):
        self.flash.side_effect = [{"content": "请告诉我目标，我好着手。"},
                                  action("ask_clarification", question="需要什么交付物？"),
                                  {"content": "我准备将任务转交给方案助手。"}, dispatch()]
        self.assertEqual(self.send("@writer 帮我处理一下", "ask-writer")["text"], "需要什么交付物？")
        self.http.assert_not_called()
        final = self.send("给我三行周五评审的议程。", "answer-writer")
        self.assertEqual(final["sender_id"], "agent:writer:handoff")
        for retry in (self.flash.call_args_list[1], self.flash.call_args_list[3]):
            self.assertEqual(retry.kwargs.get("tool_choice"), "required")
            allowed = {t["function"]["name"]: t for t in retry.kwargs["tools"]}
            self.assertEqual(set(allowed), {"ask_clarification", "finish_clarification", "dispatch_task"})
            self.assertEqual(allowed["dispatch_task"]["function"]["parameters"]["properties"]["agent_id"]["enum"], ["writer"])
        self.http.assert_called_once()

    def test_interleaved_projects_isolate_history_and_resume_the_right_native_thread(self):
        a = "11111111-2222-4333-8444-555555555555"
        b = "22222222-3333-4444-8555-666666666666"
        self.http.side_effect = [AgentResult(True, text="A 回执", native_session_id=a),
                                AgentResult(True, text="B 回执", native_session_id=b),
                                AgentResult(True, text="A 续接", native_session_id=a)]
        self.group("@writer A 项目排期，合成标记白桦。", "event-a")
        self.group("@writer B 项目排期，合成标记石松。", "event-b")
        args = self.http.call_args.kwargs
        self.assertEqual(args["session_ctx"].native_session_id, "")
        self.assertEqual(args["history"], [])
        self.group("@writer A 项目排期，继续核对。", "event-a-next")
        args = self.http.call_args.kwargs
        self.assertEqual(args["session_ctx"].native_session_id, a)
        history = json.dumps(args["history"], ensure_ascii=False)
        self.assertIn("白桦", history)
        self.assertNotIn("石松", history)

    def test_ambiguous_followup_survives_restart_and_only_original_speaker_can_choose(self):
        self.http.side_effect=[AgentResult(True,text="一",native_session_id="native-a"),
                               AgentResult(True,text="二",native_session_id="native-b"),
                               AgentResult(True,text="三",native_session_id="native-a")]
        self.group("@writer A 项目登录，白桦","a")
        self.group("@writer B 项目对账，石松","b")
        self.assertIn("哪个任务",self.group("继续修一下","unclear").text)
        self.assertIn("原发言人",self.group("2","other",actor="bob").text)
        self.assertEqual(self.http.call_count,2)
        self.restart()
        reply=self.group("登录","choice")
        self.assertIn("三",reply.text)
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id,"native-a")
        self.assertEqual(self.http.call_args.args[0],"继续修一下")
        self.assertNotIn("石松",str(self.http.call_args.kwargs["history"]))
        self.group("登录","choice")
        self.assertEqual(self.http.call_count,3)

    def test_explicit_project_sharing_requires_verified_owner_current_text_and_comment_permission(self):
        self.cfg.feishu.owner_open_id="alice"
        self.assertIn("已新建",self.group("/task new A / 排期","project").text)
        with patch("im_bridge.project_memory.ProjectMemory.call") as call:
            self.flash.return_value={"content":"收到"}
            self.group("他说「记到项目，白桦」","quoted")
            self.group("不要记到项目，白桦","negative")
            self.assertIn("本人",self.group("记到项目，白桦","foreign",actor="bob").text)
            call.assert_not_called()
        self.assertIn("写入器未连接",self.group("记到项目，周五验收","offline").text)

    def test_bound_group_quote_selects_task_and_conflicting_reference_never_executes(self):
        self.http.side_effect=[AgentResult(True,text="一",native_session_id="na"),
                               AgentResult(True,text="二",native_session_id="nb"),
                               AgentResult(True,text="三",native_session_id="na")]
        self.group("@writer A 项目登录，白桦","a")
        self.group("@writer B 项目对账，石松","b")
        quoted=IncomingMessage("feishu","继续修一下","text","design","alice",reply_to_msg_id="remote-a",
                               platform_msg_id="c")
        cid=self.router.desktop_store.conversation_id(quoted)
        self.routes.loop.tasks.link_reply(cid,cid+":a","remote-a")
        self.assertIn("三",self.router.process(quoted).text)
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id,"na")
        quoted.platform_msg_id,quoted.text="d","@writer B 项目对账，继续检查"
        self.assertIn("不一致",self.router.process(quoted).text)
        self.assertEqual(self.http.call_count,3)

    def test_identity_and_visibility_gate_cross_entry_binding(self):
        owner=self.cfg.feishu.owner_open_id="alice"
        created=self.group("/task new A / 登录","g",actor=owner)
        task=re.search(r"t-[0-9a-f]{32}",created.text)[0]
        self.assertNotIn("已选择",self.group("/task use "+task,"other",actor="bob").text)
        self.assertIn("已选择",self.send("/task use "+task,"desktop")["text"])
        self.http.return_value=AgentResult(True,text="私有答复",native_session_id="desk")
        self.send("@writer 请生成桌面私有清单","private")
        self.http.return_value=AgentResult(True,text="群内答复",native_session_id="group")
        self.group("@writer 请生成群内清单","public")
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id,"")
        self.assertEqual(self.http.call_args.kwargs["history"],[])

    def test_reply_credits_follow_execution_and_survive_replay(self):
        thread = "11111111-2222-4333-8444-555555555555"
        self.cfg.codex.cli_env.update(CODEX_SQLITE_HOME=str(self.dir))
        with sqlite3.connect(self.dir / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, name TEXT, title TEXT, first_user_message TEXT)")
            db.execute("INSERT INTO threads VALUES(?,?,?,?)", (thread, "登录改造", "初始标题", "私有原文"))
        self.codex.return_value = AgentResult(True, text="已核对登录流程。", native_session_id=thread)
        self.assertEqual(self.group("@codex 列出工作目录", "direct").reply_footer,
                         "[本任务由 Sam 加 Codex：「登录改造」处理完成]")
        self.flash.side_effect = [action("ask_clarification", question="要验收哪个项目？"), dispatch("codex")]
        first = self.send("@codex 帮我处理一下", "vraag")
        self.assertEqual(first["reply_footer"], "[本次由 Sam 追问，等待补充]")
        done = self.send("核对登录页的验收结果，只要结论。", "dispatch")
        self.assertEqual(done["reply_footer"], "[本任务由 Sam 加 Codex：「登录改造」处理完成]")
        self.assertEqual(done["sender_name"], "Codex")
        self.assertNotIn("[本任务由", done["text"])
        # Simulate a crash after the downstream receipt committed but before the chat row was projected.
        with self.routes.store.connect() as db:
            db.execute("DELETE FROM chat_messages WHERE message_key=?", (self.cid + ":dispatch:reply",))
        self.restart()
        recovered = self.send("核对登录页的验收结果，只要结论。", "dispatch")
        self.assertEqual((recovered["sender_name"], recovered["reply_footer"]), ("Codex", done["reply_footer"]))
        self.assertEqual(self.codex.call_count, 2)
        with self.routes.store.connect() as db:
            self.assertNotIn(done["reply_footer"], db.execute(
                "SELECT answer FROM sam_loop_turns WHERE source=?", (self.cid + ":dispatch",)).fetchone()[0])

    def test_only_executed_agents_receive_completion_credit(self):
        self.flash.return_value = {"content": "四。"}
        self.assertEqual(self.send("二加二是多少", "daily")["reply_footer"], "[本任务由 Sam 处理完成]")
        with patch("im_bridge.codex_client.CodexClient.read_only_answer",
                   return_value=AgentResult(True, text="梯度给出局部变化方向。")):
            answer = self.group("解释反向传播和梯度下降", "expert")
        self.assertEqual(answer.reply_footer, "[本任务由 Sam 加 Codex：「临时会话」处理完成]")
        self.codex.return_value = AgentResult(False, error="unavailable")
        failed = self.group("@codex 列出工作目录", "failure")
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.reply_footer, "[本次由 Sam 反馈执行状态]")

    def test_http_acknowledgement_does_not_claim_task_completion(self):
        self.http.return_value = AgentResult(True, text="工单已受理。")
        reply = self.group("@writer 撰写本周完整的项目周报", "queued")
        self.assertEqual(reply.reply_footer, "[本次由 Sam 加 方案助手 回复]")
        self.http.return_value = AgentResult(True, text="周报已生成。", task_completed=True,
                                             native_session_id="worker01", native_session_name="周报")
        reply = self.group("@writer 列出本周周报中的全部结论", "finished")
        self.assertEqual(reply.reply_footer, "[本任务由 Sam 加 方案助手：「周报」处理完成]")

    def test_every_chat_surface_and_targeted_turn_uses_loop_before_execution(self):
        from im_bridge.codex_client import CodexClient
        from im_bridge.deepseek_loop import AgentLoop
        bound = self.client.post("/conversations").json()["session_id"]
        entries = []
        route = AgentLoop.route

        def record(loop, msg, cid, key, **kwargs):
            entries.append((msg.platform, msg.platform_msg_id))
            return route(loop, msg, cid, key, **kwargs)

        self.cfg.dingtalk.allow_group_only = False
        with patch.object(AgentLoop, "route", record), patch.object(
                CodexClient, "read_only_answer", return_value=AgentResult(True, text="专业答复")) as codex:
            self.send("@writer 撰写会议摘要", "desktop-named")
            for platform in ("dingtalk", "feishu", "weixin"):
                msg = IncomingMessage(platform, "解释 Transformer", "text", platform, "member",
                                      platform_msg_id=platform, is_direct=False)
                self.assertEqual(self.router.process(msg, target_session_id=bound).text, "专业答复")
                self.assertFalse(self.router.process(msg, target_session_id=bound).text)
            command = self.group("/sessions", "command")
            self.assertTrue(command.text)
            self.assertEqual(entries, [("desktop", "desktop-named"), ("dingtalk", "dingtalk"),
                             ("feishu", "feishu"), ("weixin", "weixin"), ("feishu", "command")])
            self.http.assert_called_once()
            self.flash.assert_not_called()
            self.assertEqual(codex.call_count, 3)

    def test_targeted_daily_message_uses_flash_and_to_command_preserves_explicit_agent(self):
        from im_bridge.session_commands import CommandResult
        from im_bridge.message_router import OutgoingMessage
        bound = self.client.post("/conversations").json()["session_id"]
        self.flash.return_value = {"content": "你好。"}
        def msg(text, key):
            return IncomingMessage("feishu", text, "text", "group", "alice", platform_msg_id=key)
        with patch.object(self.router, "_execute_on_session", return_value=OutgoingMessage(text="会话答复")) as native:
            self.assertEqual(self.router.process(msg("你好", "daily"), target_session_id=bound).text, "你好。")
            with patch.object(self.router._commands, "parse_and_execute",
                              return_value=CommandResult(action="redirect", target_session_id=bound, payload="列出工作目录")):
                self.assertEqual(self.router.process(msg("/to S02 列出工作目录", "directed")).text, "会话答复")
                self.assertEqual(native.call_args.args[1:], (bound, "列出工作目录"))
            with patch.object(self.router._commands, "parse_and_execute", return_value=CommandResult(
                    action="redirect", target_session_id=bound, payload="@writer 撰写周报")):
                self.assertEqual(self.router.process(msg("/to S02 @writer 撰写周报", "named")).text, "可先缩小首屏图片。")
            native.assert_called_once()
            self.http.assert_called_once()

    def test_desktop_two_followups_restart_context_and_exactly_one_provider_call(self):
        self.flash.side_effect = [{"content": "这是别的话题。"},
            action("ask_clarification", question="要优化哪个页面，哪里慢？"),
            action("ask_clarification", question="需要什么交付物，何时交付？"), dispatch()]
        self.send("附近天气如何？", "unrelated")
        self.assertIn("哪个页面", self.send("@writer 帮我优化一下", "start")["text"])
        self.assertIn("何时", self.send("移动端首页首屏加载慢。", "second")["text"])
        self.http.assert_not_called()
        self.restart()
        final = "周四改成周五，只交方案。"
        result = self.send(final, "last")
        self.assertIn("方案助手 的回复", result["text"])
        self.assertEqual(self.http.call_args.kwargs["history"], [])
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id, "")
        self.assertIn("首屏图片", result["text"])
        self.assertEqual(self.send(final, "last")["text"], result["text"])
        self.assertEqual(self.flash.call_count, 4)
        self.assertEqual(self.http.call_count, 1)
        packet = json.loads(self.http.call_args.args[0].split("\n", 1)[1])
        self.assertEqual(packet["澄清对话"], [
            {"用户": "帮我优化一下", "SAM 追问": "要优化哪个页面，哪里慢？"},
            {"用户": "移动端首页首屏加载慢。", "SAM 追问": "需要什么交付物，何时交付？"}])
        self.assertEqual(packet["用户本轮原话"], final)
        self.assertNotIn("天气", str(packet))
        prompt = self.flash.call_args.args[1]
        handoff = next(t["function"] for t in self.flash.call_args.kwargs["tools"] if t["function"]["name"] == "dispatch_task")
        target = handoff["parameters"]["properties"]["agent_id"]
        self.assertEqual(target["enum"], ["writer"])
        self.assertIn("排期与方案撰写", target["description"])
        self.assertNotIn("排期与方案撰写", str(prompt))
        self.assertNotIn("127.0.0.1", str((prompt, handoff)))
        self.assertIsNone(self.routes.loop.state.pending_target((self.cid, "local-owner")))
        self.codex.assert_not_called()

    def test_pinned_group_agent_actor_isolation_and_original_authority(self):
        self.flash.side_effect = [action("ask_clarification", question="哪一块需要优化？"),
                                  {"content":"另一人的答复"}, {"content":"另一个群"},
                                  dispatch()]
        self.assertIn("哪一块", self.group("@codex 帮我优化一下", "one").text)
        self.assertEqual(self.group("我的私人样例", "two", "bob").text, "另一人的答复")
        self.assertEqual(self.group("另外的项目", "three", chat="elsewhere").text, "另一个群")
        self.restart()
        self.assertIn("Codex 的回复", self.group("首页只分析，给三个改进建议", "done").text)
        self.http.assert_not_called()  # The user selected Codex even though Flash proposed the other agent.
        prompt = self.codex.call_args.args[0]
        self.assertNotIn("私人样例", prompt)
        self.assertNotIn("另外的项目", prompt)
        self.assertEqual(self.codex.call_args.kwargs["authorization_text"], "帮我优化一下\n首页只分析，给三个改进建议")
        self.assertNotIn("可实施的方案", self.codex.call_args.kwargs["authorization_text"])

    def test_local_resolution_aside_and_cancellation(self):
        self.flash.side_effect = [action("ask_clarification", question="待办要记什么？"),
                                  action("finish_clarification", answer="四。", keep_open="yes"),
                                  action("save_todo", text="周五交采购表"),
                                  action("finish_clarification", answer="已添加周五交采购表。"),
                                  action("ask_clarification", question="想处理什么？")]
        self.send("添加一条待办", "start")
        self.assertEqual(self.send("顺便问一下，二加二？", "aside")["text"], "四。")
        self.assertIsNotNone(self.routes.loop.state.pending_target((self.cid, "local-owner")))
        self.assertIn("已添加", self.send("周五交采购表", "local")["text"])
        self.assertIsNone(self.routes.loop.state.pending_target((self.cid, "local-owner")))
        self.send("帮忙处理一下", "more")
        self.assertIn("已取消", self.send("取消任务", "cancel")["text"])
        self.assertEqual(self.flash.call_count, 5)
        with self.router.desktop_store.connect() as db:
            self.assertEqual(db.execute("SELECT text FROM sam_loop_items").fetchone()[0], "周五交采购表")
        self.http.assert_not_called()
        self.codex.assert_not_called()

    def test_user_hold_persists_until_released_and_new_topic_has_new_context(self):
        self.flash.side_effect = [action("ask_clarification", question="涉及哪张表？"),
                                  dispatch(), dispatch(), dispatch(), action("ask_clarification", question="什么主题？"),
                                  dispatch(topic="new")]
        self.group("先不要派单，帮我看看", "hold")
        self.assertIn("暂缓", self.group("月度排期表", "still-held").text)
        self.http.assert_not_called()
        self.assertIn("暂缓", self.group("还不可以转交", "veto").text)
        self.http.assert_not_called()
        self.group("现在可以转交", "release")
        packet = self.http.call_args.args[0]
        self.assertIn("月度排期表", packet)
        self.group("帮我处理员工礼物清单", "old")
        self.group("换个任务，写首页体验的改善方案", "change")
        self.assertNotIn("员工礼物", self.http.call_args.args[0])
        self.assertEqual(self.http.call_count, 2)

    def test_target_changes_while_flash_plans_and_legacy_settings_retain_role(self):
        self.flash.side_effect = [action("ask_clarification", question="有什么交付要求？")]
        self.send("@writer 帮我处理一下", "first")
        def during_planning(*args, **kwargs):
            settings = self.client.get("/desktop-agents").json()
            settings.pop("issues")
            target = next(a for a in settings["agents"] if a["id"] == "writer")
            target.pop("responsibility")  # an older client
            target["enabled"] = False
            self.client.put("/desktop-agents", json=settings).raise_for_status()
            return dispatch()
        self.flash.side_effect = during_planning
        self.assertIn("细节已保留", self.send("周五交首页方案", "disabled")["text"])
        self.http.assert_not_called()
        self.assertEqual(next(a for a in self.routes.settings().agents if a.id == "writer").responsibility, "排期与方案撰写")
        self.flash.side_effect = [dispatch("codex")]
        self.assertIn("Codex 的回复", self.send("@codex 按刚才的要求处理", "redirect")["text"])
        self.assertIn("周五交首页方案", self.codex.call_args.args[0])

    def test_crash_after_external_call_leaves_receipt_and_no_redispatch(self):
        self.flash.side_effect = [action("ask_clarification", question="想改哪一页？"), dispatch()]
        self.group("帮我优化一下", "first")
        msg = IncomingMessage("feishu", "首页，先给建议", "text", "design", "alice", platform_msg_id="handoff")
        cid, key, _ = self.router.desktop_store.receive(msg)
        self.router.desktop_store.start_execution(cid, key)
        with patch.object(self.routes.loop.state, "finish_dispatch", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.routes.loop.answer(msg, cid, key, msg.text)
        self.restart()
        self.assertFalse(self.router.process(msg).text)
        with self.router.desktop_store.connect() as db:
            row = db.execute("SELECT status,text FROM chat_messages WHERE message_key=?", (key + ":reply",)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertIn("尚未取得执行结果", row["text"])
        with self.assertRaisesRegex(LoopError, "尚未取得"):
            self.routes.loop.answer(msg, cid, key, msg.text)
        self.http.assert_called_once()
        self.assertIsNone(self.routes.loop.state.pending_target((cid, "alice")))

    def test_unknown_target_and_failed_delivery_never_claim_success(self):
        self.flash.side_effect = [dispatch("sam-loop"), dispatch("unknown"), dispatch()]
        for n in range(2):
            self.assertEqual(self.send("请给首页提供性能分析方案", f"bad{n}")["status"], "failed")
        self.http.assert_not_called()
        self.http.side_effect = TimeoutError()
        result = self.send("@writer 调整排期表的列宽", "timeout")
        self.assertEqual(result["status"], "failed")
        self.assertIn("结果未能确认", result["text"])
        self.send("@writer 调整排期表的列宽", "timeout")
        self.http.assert_called_once()

    def test_dispatch_starts_with_a_fresh_brief_and_preserves_direct_agent_thread(self):
        self.http.return_value = AgentResult(True, text="旧项目答复", native_session_id="prior-native")
        self.send("@writer 旧项目的会谈纪要", "explicit-before")
        self.http.return_value = AgentResult(True, text="独立派单完成", native_session_id="new-native")
        self.flash.side_effect = [dispatch()]
        self.send("@writer 调整排期表的列宽", "fresh")
        delegated = self.http.call_args
        self.assertEqual(delegated.kwargs["history"], [])
        self.assertEqual(delegated.kwargs["session_ctx"].native_session_id, "")
        self.assertNotIn("旧项目", delegated.args[0])
        self.send("@writer 继续旧项目", "explicit-after")
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id, "prior-native")
        self.assertNotIn("独立派单完成", str(self.http.call_args.kwargs["history"]))
        self.assertEqual(self.flash.call_count, 1)

    def test_short_named_request_gets_semantic_triage_and_can_dispatch_without_extra_question(self):
        self.flash.side_effect = [action("ask_clarification", question="登录页的什么体验需要改善？"), dispatch()]
        self.assertIn("什么体验", self.send("@writer 优化一下登录页", "open")["text"])
        self.send("首屏图片加载慢，只给方案", "specific")
        self.http.assert_called_once()
        self.assertIsNone(self.routes.loop.state.pending_target((self.cid, "local-owner")))
        self.flash.side_effect = [dispatch()]
        self.assertIn("方案助手 的回复", self.send("@writer 调整排期表的列宽", "clear")["text"])
        self.assertEqual(self.http.call_count, 2)

    def test_pending_task_can_be_cancelled_offline(self):
        self.flash.return_value = action("ask_clarification", question="需要什么结果？")
        self.send("帮我处理一下", "open")
        self.routes.loop.provider.credentials.path.unlink()
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}):
            self.assertIn("已取消", self.send("取消任务", "cancel-offline")["text"])
        self.flash.assert_called_once()
        self.http.assert_not_called()

    def test_private_chat_uses_builtin_even_with_an_external_default_and_honours_explicit_targets(self):
        from im_bridge.codex_client import CodexClient
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["default_id"] = "writer"
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        with patch.object(CodexClient, "read_only_answer", return_value=AgentResult(True, text="专业答复。")) as qa:
            self.flash.return_value = {"content": "SAM 专业答复。"}
            question = "Transformer 的自注意力为什么要缩放？"
            response = self.send(question, "automatic")
            self.assertEqual((response["text"], response["sender_name"]), ("SAM 专业答复。", "SAM"))
            self.send(question, "automatic")
            self.flash.assert_called_once()
            self.http.assert_not_called()
            self.send("@writer " + question, "mention")
            self.send("请让 writer 解释 Transformer", "natural")
            self.send("/agent writer " + question, "slash")
            self.assertEqual(self.http.call_count, 3)
            self.flash.return_value = {"content":"由我回答"}
            self.assertEqual(self.send("@sam "+question, "sam")["text"], "由我回答")
            qa.assert_not_called()

    def test_professional_context_survives_restart_and_is_private_to_speaker(self):
        from im_bridge.codex_client import CodexClient
        with patch.object(CodexClient, "read_only_answer", return_value=AgentResult(True,text="旋转位置编码")) as qa:
            with patch.object(DeepSeekProvider, "credential", side_effect=LoopError("无 Key")):
                self.assertEqual(self.group("解释 RoPE 在大模型中的作用", "initial").text,"旋转位置编码")
                self.restart()
                self.assertEqual(self.group("那它的优缺点呢？","follow").text,"旋转位置编码")
            self.assertIn("旋转位置编码", qa.call_args.args[1])
            with patch.object(DeepSeekProvider,"json_reply",return_value={"domain":"other"}):
                self.flash.return_value={"content":"需要补充对象"}
                self.assertEqual(self.group("那它的优缺点呢？","other",actor="bob").text,"需要补充对象")
            self.assertEqual(qa.call_count,2)

    def test_ai_semantic_gate_and_local_todo(self):
        from im_bridge.codex_client import CodexClient
        with patch.object(CodexClient,"read_only_answer",return_value=AgentResult(True,text="答复")) as qa:
            with patch.object(DeepSeekProvider,"json_reply",side_effect=[
                    {"domain":"ai"},{"domain":"other"},{"domain":"unexpected"}]) as classifier:
                self.assertEqual(self.group("为何要打乱标签估计经验风险？","latent").text,"答复")
                self.flash.return_value={"content":"清代文学答复"}
                self.assertEqual(self.group("古典诗歌用典有何作用？","other").text,"清代文学答复")
                self.assertEqual(self.group("估计量的误差为什么会累积？","unknown").text,"答复")
                self.assertEqual(classifier.call_count,3)
            self.flash.side_effect=[action("save_todo",text="读 RAG 论文"),{"content":"已记录"}]
            self.assertEqual(self.group("提醒我明天读 RAG 论文","todo").text,"已记录")
            self.assertEqual(self.group("明天读 RAG 论文加入待办，同时解释 RAG 的召回率","mixed").text,"答复")
            self.assertEqual(qa.call_count,3)

    def test_codex_unavailable_spoof_and_comment_authorization(self):
        from fastapi import HTTPException
        from im_bridge.codex_client import CodexClient
        from im_bridge.feishu_comment_context import CommentContext
        ctx=CommentContext(title="课程",quote="强化学习的奖励函数")
        with patch.object(CodexClient,"comment_answer",return_value=AgentResult(True,text="评论答复")) as comment:
            self.cfg.feishu.comments.all_mentions=True
            self.assertEqual(self.routes.reply_to_comment("这段如何理解？",["codex"],context=ctx),("codex","评论答复"))
            with self.assertRaises(HTTPException):
                self.routes.reply_to_comment("这段如何理解？",["writer"],context=ctx)
            comment.assert_called_once()
        settings=self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["agents"]=[a for a in settings["agents"] if a["kind"]!="codex"]
        next(a for a in settings["agents"] if a["id"]=="writer").update(id="codex",alias="codex",name="Codex")
        self.client.put("/desktop-agents",json=settings).raise_for_status()
        result=self.group("解释反向传播", "disabled")
        self.assertEqual(result.status, "failed")
        self.assertIn("需要 Codex",result.text)
        self.http.assert_not_called()
        self.flash.assert_not_called()

    def test_ai_in_clarification_explicit_override_and_user_hold(self):
        from im_bridge.codex_client import CodexClient
        with patch.object(CodexClient,"read_only_answer",return_value=AgentResult(True,text="知识答复")) as qa:
            self.flash.side_effect=[action("ask_clarification",question="需要哪方面？")]
            self.group("帮我看看", "start")
            self.assertEqual(self.group("想了解注意力机制的原理", "clarified").text,"知识答复")
            self.assertIn("需要哪方面",qa.call_args.args[1])
            self.assertIsNone(self.routes.loop.state.pending_target((self.router.desktop_store.conversation_id(
                IncomingMessage("feishu", "", "text", "design", "alice")), "alice")))
            self.assertIn("暂缓",self.group("先不要派单，解释反向传播","hold").text)
            self.assertEqual(self.group("现在可以转交","release").text,"知识答复")
            self.flash.side_effect=[action("ask_clarification",question="需要解释什么？"),dispatch("codex")]
            self.group("@writer 帮我看看","pinned")
            self.assertIn("方案助手 的回复",self.group("解释反向传播","pinned-details").text)
            self.assertEqual(qa.call_count,2)

    def test_expert_image_and_cli_failure_do_not_drop_data_or_switch_targets(self):
        from io import BytesIO
        from PIL import Image
        from im_bridge.codex_client import CodexClient

        image = BytesIO()
        Image.new("RGB", (5, 4), "blue").save(image, format="PNG")
        url = f"/conversations/{self.cid}"
        uploaded = self.client.post(url + "/attachments", files={"file": ("graph.png", image.getvalue(), "image/png")},
                                    data={"upload_key": "expert-figure"}).json()
        part = {"type": "image", "attachment_id": uploaded["attachment_id"]}
        with patch.object(CodexClient, "read_only_answer") as qa:
            self.flash.return_value = {"content": "这是注意力图。"}
            self.client.post(url + "/messages", json={"parts":[part], "client_message_id":"figure"}).raise_for_status()
            self.assertEqual(self.client.get(url + "/messages").json()[-1]["sender_name"], "SAM")
            content = self.flash.call_args.args[1][-1]["content"]
            self.assertTrue(any(block["type"] == "image_url" for block in content))
            self.codex.return_value = AgentResult(False, error="fixture")
            result = self.send("@codex 大模型为什么能记住前文？", "failed-codex")
            self.assertEqual(result["status"], "failed")
            self.send("@codex 大模型为什么能记住前文？", "failed-codex")
            self.codex.assert_called_once()
            qa.assert_not_called()
        self.http.assert_not_called()
        self.flash.assert_called_once()

    def test_unfinished_projection_restores_codex_attribution(self):
        from im_bridge.codex_client import CodexClient
        msg = IncomingMessage("feishu", "解释随机森林", "text", "design", "alice", platform_msg_id="crash")
        cid, key, _ = self.router.desktop_store.receive(msg)
        self.router.desktop_store.start_execution(cid, key)
        codex = self.routes.knowledge_codex(self.routes.settings())
        with patch.object(CodexClient, "read_only_answer", return_value=AgentResult(True, text="许多决策树。")) as qa:
            self.routes.answer_knowledge(codex, {}, msg, cid, key, msg.text, None)
            self.restart()
            self.router.process(msg)
            with self.router.desktop_store.connect() as db:
                row = db.execute("SELECT sender_name,sender_id,text FROM chat_messages WHERE message_key=?",
                                 (key + ":reply",)).fetchone()
            self.assertEqual(tuple(row), ("Codex", "agent:codex:ai-knowledge", "许多决策树。"))
            qa.assert_called_once()

    def test_standalone_expert_question_does_not_forward_unrelated_pending_work(self):
        from im_bridge.codex_client import CodexClient
        self.flash.return_value = action("ask_clarification", question="你需要哪份工资表？")
        self.group("帮我处理保密工资表", "payroll")
        with patch.object(CodexClient, "read_only_answer", return_value=AgentResult(True, text="说明")) as qa:
            self.assertEqual(self.group("什么是过拟合？", "aside-ai").text, "说明")
            self.assertNotIn("工资", qa.call_args.args[1])
            self.assertIsNotNone(self.routes.loop.state.pending_target((self.router.desktop_store.conversation_id(
                IncomingMessage("feishu", "", "text", "design", "alice")), "alice")))

    def test_private_speech_and_text_only_literal_assignments_change_agent(self):
        self.cfg.feishu.owner_open_id = "owner"
        self.flash.return_value = {"content": "SAM 的答复"}
        def dm(body, key):
            return self.router.process(IncomingMessage("feishu", body, "text", "dm-owner", "owner",
                                                       is_direct=True, platform_msg_id=key))
        with patch("im_bridge.codex_client.CodexClient.read_only_answer") as qa:
            for n, body in enumerate((
                "请问，使用 Codex 处理长文本有什么优势？", "用 Codex 做什么比较好？", "让 Codex 检查这个文件是什么体验？",
                "这条交给 Codex，算了别让它做", "你好呀", "Codex 和 DeepSeek 有什么区别？", "什么是 Transformer？", "不要让 Codex 回答",
                "他问「这条请 Codex 回答」，我该怎么解释？", "请解释为什么用 Codex 回答这类问题",
                "这条请 Codex 回答的问题有什么特点？", "试着分析这句话：\n> 请让 Codex 检查",
            )):
                with self.subTest(body=body):
                    self.assertEqual(self.send(body, "local-" + str(n))["sender_name"], "SAM")
                    self.assertEqual(dm(body, "dm-" + str(n)).text, "SAM 的答复")
                    tool_names = [t["function"]["name"] for t in self.flash.call_args.kwargs["tools"]]
                    self.assertNotIn("dispatch_task", tool_names)
            self.http.assert_not_called()
            self.codex.assert_not_called()
            qa.assert_not_called()
        result = self.send("请让 writer 检查周末计划", "single")
        self.assertEqual(result["sender_name"], "方案助手")
        self.assertEqual(self.http.call_args.args[0], "检查周末计划")
        self.assertEqual(self.send("分别列出 Codex 和 DeepSeek 的特点", "next")["sender_name"], "SAM")
        self.assertIn("可先缩小首屏图片", str(self.flash.call_args.args[1]))
        self.assertEqual(dm("这条请用 writer 回复：生成排期", "dm-one").text, "可先缩小首屏图片。")
        self.assertEqual(dm("继续说说", "dm-next").text, "SAM 的答复")
        self.assertEqual(self.http.call_count, 2)
        for n, body in enumerate(("请 Codex 回答：什么是注意力？", "请 Codex 分析这个方案有什么优势")):
            self.assertEqual(self.send(body, "direct-question-" + str(n))["sender_name"], "Codex")
        self.assertEqual(self.codex.call_count, 2)
        self.assertIn("哪位", self.send("帮我找个模型做这件事", "ambiguous")["text"])
        response = self.client.post(f"/conversations/{self.cid}/messages",
                                    json={"text": "请 Nova 回答", "client_message_id": "missing"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.http.call_count, 2)

    def test_private_task_assignment_persists_but_an_observed_last_agent_does_not(self):
        self.flash.return_value = {"content": "SAM 接待"}
        self.assertIn("哪项任务", self.send("这个任务接下来都交给 writer", "no-task")["text"])
        self.assertIn("已新建", self.send("/task new A / 排期", "new-a")["text"])
        self.assertIn("方案助手", self.send("这个任务接下来都交给 writer", "assign")["text"])
        self.http.return_value = AgentResult(True, text="答复", native_session_id="worker-a")
        self.assertEqual(self.send("预算也算上", "a-one")["sender_name"], "方案助手")
        self.restart()
        self.assertEqual(self.send("给两个选项", "a-two")["sender_name"], "方案助手")
        self.assertEqual(self.http.call_args.kwargs["session_ctx"].native_session_id, "worker-a")
        self.assertEqual(self.send("这条请 SAM 回答：这个成本合理吗？", "sam-once")["sender_name"], "SAM")
        self.assertEqual(self.send("再列一项", "a-three")["sender_name"], "方案助手")
        self.assertEqual(self.http.call_count, 3)
        self.send("交回 SAM", "revoke")
        self.assertEqual(self.send("继续", "a-default")["sender_name"], "SAM")
        self.send("/task new B / 设计", "new-b")
        self.http.return_value = AgentResult(True, text="答复", native_session_id="worker-b")
        self.send("@writer 检查工作日安排", "b-once")
        self.assertEqual(self.send("继续", "b-next")["sender_name"], "SAM")
        self.send("本任务之后都由 writer 负责", "b-set")
        self.assertEqual(self.send("换个话题，聊聊树木", "unrelated")["sender_name"], "SAM")
        self.assertEqual(self.http.call_count, 4)
        self.codex.assert_not_called()

    def test_untrusted_or_legacy_pending_never_grants_private_dispatch(self):
        self.flash.side_effect = [action("ask_clarification", question="要看哪个页面？"), dispatch()]
        self.send("@writer 优化一下首页", "pending")
        with self.routes.store.connect() as db:
            db.execute("UPDATE sam_loop_questions SET private_choice=0 WHERE cid=?", (self.cid,))
        self.assertEqual(self.send("是登录页", "legacy")["status"], "failed")
        self.assertNotIn("dispatch_task", [t["function"]["name"] for t in self.flash.call_args.kwargs["tools"]])
        self.http.assert_not_called()
        self.codex.assert_not_called()

    def test_private_task_authority_survives_one_turn_override_and_stays_out_of_groups(self):
        self.cfg.feishu.owner_open_id = "owner"
        self.flash.return_value = {"content": "SAM 回答"}
        def dm(body, key):
            return self.router.process(IncomingMessage("feishu", body, "text", "dm", "owner",
                platform_msg_id=key, is_direct=True))
        task = re.search(r"t-[a-f0-9]{32}", dm("/task new A / 汇总", "dm-create").text)[0]
        dm("本任务之后都由 writer 负责", "dm-set")
        self.http.return_value = AgentResult(True, text="答复", native_session_id="desk")
        self.send("/task use " + task, "bind")
        self.assertEqual(self.send("再核对预算", "desk-resume")["sender_name"], "方案助手")
        reply = self.group("/task use " + task, "group-attempt", actor="owner")
        self.assertNotIn("已选择", reply.text)
        self.send("/task reset " + task, "reset")
        self.assertEqual(self.send("再核对预算", "desk-reset")["sender_name"], "SAM")
        self.http.assert_called_once()
