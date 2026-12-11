import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.deepseek_provider import DeepSeekProvider, FLASH
from im_bridge.desktop_server import create_app
from im_bridge.desktop_store import DesktopStore
from im_bridge import project_trae


class ComponentSetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(self.root / "sessions.db")))
        self.config.agent.loop_enabled = True
        self.client = TestClient(create_app(self.config, "unused", str(self.root), "test", desktop_agent_routing=True),
                                 headers={"X-Desktop-Token":"test"})

    def form(self, slot):
        response = self.client.get("/component-setup/" + slot)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def save(self, slot, form):
        return self.client.put("/component-setup/" + slot, json=form)

    def test_four_slots_and_single_cli(self):
        for slot in ("sam","codex","deepseek-harness","trae-personal"):
            self.assertEqual(self.form(slot)["key"], "")
        for slot in ("sam-loop","codex2","gemini-web","gemini-api"):
            self.assertEqual(self.client.get("/component-setup/" + slot).status_code, 404)
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        item = next(a for a in settings["agents"] if a["kind"] == "codex")
        settings["agents"].append(dict(item, id="second", name="Second", alias="second"))
        self.assertEqual(self.client.put("/desktop-agents", json=settings).status_code, 422)

    def test_custom_sam_endpoint_binds_key_and_models(self):
        keys = {}
        def vault(store, slot, url):
            return SimpleNamespace(write=lambda value: keys.update({(slot,url):value}), read=lambda: keys.get((slot,url)))
        with patch("im_bridge.component_setup.key_store", side_effect=vault):
            form = dict(self.form("sam"), url="https://example.org/v1/chat/completions",
                        model="test-reason", profile="test-fast", key="test-private-value")
            response = self.save("sam", form)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn(form["key"], response.text)
            self.assertEqual(self.save("sam", form).status_code, 409)
            provider = DeepSeekProvider(DesktopStore(self.config))
            with patch("im_bridge.deepseek_provider.httpx.post") as post:
                post.return_value = Mock(status_code=200)
                post.return_value.json.return_value = {"choices":[{"finish_reason":"stop","message":{"content":"done"}}]}
                provider.complete(FLASH, [], time.monotonic() + 10)
                self.assertEqual(post.call_args.args[0], form["url"])
                self.assertEqual(post.call_args.kwargs["json"]["model"], form["profile"])
                self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer " + form["key"])
            changed = dict(self.form("sam"), url="https://example.net/v1/chat/completions")
            self.assertEqual(self.save("sam", changed).status_code, 200)
            with self.assertRaisesRegex(ValueError, "独立"):
                provider.credential()
            self.assertNotIn(form["key"].encode(), DesktopStore(self.config).path.read_bytes())

    def test_identity_uses_saved_revision_and_hides_keys(self):
        path = "/component-setup/sam/identity"
        form = self.form("sam")
        secret = "test-not-a-real-credential"
        with patch.dict("os.environ", DEEPSEEK_API_KEY=secret), patch(
                "im_bridge.deepseek_credentials.DeepSeekCredentials.read", return_value=secret):
            response = self.client.get(path, params={"revision": form["revision"]})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(secret, response.text)
            self.assertEqual(response.json()["display"], "test-•••••ntial")
            self.assertEqual(response.headers["cache-control"], "no-store")
            settings = self.client.get("/desktop-agents").json()
            agent = next(a for a in settings["agents"] if a["kind"] == "loop")
            detail = self.client.get("/desktop-agents/" + agent["id"] + "/identity",
                                     params={"revision": settings["revision"]})
            self.assertEqual(detail.json(), response.json())
        self.assertEqual(self.client.get(path, params={"revision": 999}).status_code, 409)
        from im_bridge.component_identity import key_display
        self.assertEqual(key_display("short")["display"], "")

    def test_trae_permission_receipt_and_invalid_response(self):
        path = "/component-setup/trae-personal/access"
        for reply, expected in (("ready", True), ("permission-required", False), ("", None)):
            with self.subTest(reply=reply), patch("im_bridge.component_identity.trae_helper", return_value=reply) as helper:
                response = self.client.get(path)
                helper.assert_called_once_with("--check-access")
                if expected is None:
                    self.assertEqual(response.status_code, 503)
                else:
                    self.assertEqual(response.json(), {"granted": expected})

    def test_workspace_routes_native_and_rejects_stale_selection(self):
        item = dict(self.form("deepseek-harness"), native=True, enabled=True, profile="work")
        self.assertEqual(self.save("deepseek-harness", item).status_code, 200)
        store = DesktopStore(self.config)
        from im_bridge.desktop_agents import DesktopAgents
        from im_bridge.message_router import IncomingMessage
        routes = DesktopAgents(store, self.config)
        dsh = next(a for a in routes.settings().agents if a.native)
        msg = IncomingMessage("desktop", "你好", "text", "group", "local-owner", is_direct=True)
        first = dict(path=str(self.root), revision=0)
        self.assertEqual(self.client.put("/project-workspace", json=first).status_code, 200)
        new = self.root / "next"
        new.mkdir()
        self.assertEqual(self.client.put("/project-workspace", json=dict(first, path=str(new))).status_code, 409)
        with patch("im_bridge.desktop_agents.execute_native", return_value=AgentResult(True, text="完成", native_session_id="test-thread")) as execute:
            routes.execute(dsh, msg, "conversation", "1", "你好")
            self.assertEqual(execute.call_args.args[2:], (str(self.root), "你好", ""))
            routes.execute(dsh, msg, "conversation", "2", "继续")
            self.assertEqual(execute.call_args.args[-1], "test-thread")
            self.assertEqual(self.client.put("/project-workspace", json=dict(path=str(new),revision=1)).status_code, 200)
            routes.execute(dsh, msg, "conversation", "3", "继续")
            self.assertEqual(execute.call_args.args[2:], (str(new), "继续", ""))

    def test_codex_uses_selected_directory_and_account_after_restart(self):
        from im_bridge.desktop_agents import DesktopAgents
        from im_bridge.message_router import IncomingMessage
        chosen = self.root / "project"
        chosen.mkdir()
        cfg = dict(self.form("codex"), program="/test/bin/codex", directory=str(self.root / "account"), model="selected")
        self.assertEqual(self.save("codex", cfg).status_code, 200)
        self.assertEqual(self.client.put("/project-workspace", json={"path":str(chosen), "revision":0}).status_code, 200)
        routes = DesktopAgents(DesktopStore(self.config), self.config)
        item = next(a for a in routes.settings().agents if a.kind == "codex")
        msg = IncomingMessage("desktop", "你好", "text", "desktop", "local-owner", is_direct=True)
        with patch("im_bridge.desktop_agents.CodexClient.execute", autospec=True,
                   return_value=AgentResult(True,text="OK",native_session_id="sid")) as execute:
            routes.execute(item, msg, "cid", "id", "你好", original_session="old-legacy-session")
            client = execute.call_args.args[0]
            self.assertEqual(client.config.cli_command, "/test/bin/codex")
            self.assertEqual(client.config.cli_env["CODEX_HOME"], str(self.root / "account"))
            self.assertEqual(client.config.cli_working_dir, str(chosen))
            self.assertEqual(execute.call_args.kwargs["session_ctx"].native_session_id, "")
        form = dict(self.form("sam"), enabled=False)
        self.assertEqual(self.save("sam", form).status_code, 200)
        settings = routes.settings()
        self.assertEqual(settings.default_id, item.id)
        self.assertFalse(next(a for a in settings.agents if a.kind == "loop").enabled)
        with self.assertRaisesRegex(ValueError, "停用"):
            routes.loop.provider.complete(FLASH, [], time.monotonic()+5)

    def test_trae_project_hook_confirms_exact_session_and_preserves_existing_hooks(self):
        import json
        folder = self.root / ".trae"
        folder.mkdir()
        existing = {"hooks":[{"command":"echo existing", "type":"command"}]}
        (folder / "hooks.json").write_text(json.dumps({"hooks":{"Stop":[existing]}}))
        inbox = project_trae.prepare(self.root)
        self.assertEqual(project_trae.prepare(self.root), inbox)
        self.assertIn(existing, json.loads((folder / "hooks.json").read_text())["hooks"]["Stop"])
        ticket = "a" * 32
        job = inbox / ticket
        job.mkdir()
        project_trae.write_json(job / "request", {"expires":time.time()+30, "native":"native"})
        project_trae.write_json(job / "context", "synthetic-task")
        base = {"cwd":str(self.root), "hook_event_name":"UserPromptSubmit", "prompt":project_trae.MARKER+ticket}
        self.assertEqual(project_trae.hook(self.root, dict(base,session_id="wrong"))["decision"], "block")
        reply = project_trae.hook(self.root, dict(base,session_id="native"))
        self.assertEqual(reply["hookSpecificOutput"]["additionalContext"], "synthetic-task")
        stop = dict(base, hook_event_name="Stop", last_assistant_message="OK")
        project_trae.hook(self.root, dict(stop, session_id="wrong"))
        self.assertFalse((job / "reply").exists())
        project_trae.hook(self.root, dict(stop, session_id="native"))
        self.assertEqual(project_trae.read_json(job/"reply"), {"thread_id":"native","reply":"OK"})
