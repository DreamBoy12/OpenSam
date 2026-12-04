import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from im_bridge.agent_base import AgentResult, SessionContext
from im_bridge.codex_client import CodexClient
from im_bridge.config_loader import CodexConfig
from im_bridge.workspace_access import WorkspaceAccessPolicy
from im_bridge.workspace_settings import WorkspaceSettings
from im_bridge.output_guard import contains_private_output


class WorkspaceSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "docs").mkdir()

    def write(self, data):
        (self.root / "docs/workspace_policy.yaml").write_text(json.dumps(data))

    def test_missing_policy_denies_projects_and_empty_approver_never_confirms(self):
        policy = WorkspaceAccessPolicy(self.root)
        self.assertFalse(policy.allows("codespace/ExampleApp/README.md"))
        with patch("im_bridge.codex_client.WorkspaceAccessPolicy", return_value=policy):
            client = CodexClient(CodexConfig(cli_working_dir=str(self.root)))
            with patch.object(client, "_execute_cli", return_value=AgentResult(True)) as execute:
                context = SessionContext(session_id="one")
                client.execute("提交代码", session_ctx=context)
                client.execute("确认", session_ctx=context, sender_name="任何用户")
                self.assertNotEqual(execute.call_args.args[3], "CONFIRMED")
                self.assertIn("one", client._pending_confirmations)

    def test_invalid_policy_fails_closed(self):
        for data in ([], None, {"projects": []}, {"projects": {"../outside": None}},
                     {"projects": {"ExampleOps": {"files": ["../../private"]}}},
                     {"projects": {"ExampleOps": {"file": ["README.md"]}}},
                     {"private_files": "secret"}, {"approver_name": ["someone"]},
                     {"unexpected": "value"}):
            with self.subTest(data=data):
                self.write(data)
                with self.assertRaisesRegex(ValueError, "Invalid local workspace policy"):
                    WorkspaceAccessPolicy(self.root)
        (self.root / "docs/workspace_policy.yaml").write_text("secret: [broken")
        with self.assertRaisesRegex(ValueError, "Invalid local workspace policy") as error:
            WorkspaceAccessPolicy(self.root)
        self.assertNotIn("broken", str(error.exception))

    def test_local_prompt_is_loaded_verbatim_and_restricted_empty_rule_denies(self):
        self.write({"projects": {"ExampleOps": {}}, "system_prompt": "本机规则 {literal}"})
        policy = WorkspaceAccessPolicy(self.root)
        self.assertFalse(policy.allows("codespace/ExampleOps/README.md"))
        with patch("im_bridge.codex_client.WorkspaceAccessPolicy", return_value=policy):
            client = CodexClient(CodexConfig(cli_working_dir=str(self.root)))
            self.assertIn("本机规则 {literal}", client._build_prompt("检查", []))

    def test_private_attachment_names_follow_local_policy(self):
        attachment = self.root / "example-private.json"
        attachment.write_text("{}")
        with patch("im_bridge.output_guard.load_workspace_settings",
                   return_value=WorkspaceSettings(private_files=(attachment.name,))):
            self.assertTrue(contains_private_output("", [str(attachment)]))
        with patch("im_bridge.output_guard.load_workspace_settings", side_effect=ValueError):
            self.assertTrue(contains_private_output("safe text", []))
