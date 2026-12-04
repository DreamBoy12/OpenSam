import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from im_bridge.agent_base import AgentResult, SessionContext
from im_bridge.codex_client import CodexClient
from im_bridge.config_loader import CodexConfig
from im_bridge.workspace_access import WorkspaceAccessPolicy

PROJECT_GROUPS = ("ExampleApp", "ExampleOps", "ExampleData")


class WorkspaceAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve() / "CODE "
        self.root = self.parent / "coding-harness"
        self.root.mkdir(parents=True)
        (self.root / "docs").mkdir()
        self.policy_data = {
            "projects": {"ExampleApp": None, "ExampleData": None,
                         "ExampleOps": {"files": ["AGENTS.md", "README.md", "scripts/query.py"],
                                        "markdown_dirs": [".harness-local"]}},
            "private_files": ["local-credentials.json"],
            "approver_name": "示例确认人",
        }
        (self.root / "docs/workspace_policy.yaml").write_text(json.dumps(self.policy_data))
        self.policy = WorkspaceAccessPolicy(self.root)
        for group in PROJECT_GROUPS:
            (self.root / "codespace" / group).mkdir(parents=True)

    def test_all_registered_projects_have_canonical_and_legacy_read_paths(self):
        for group in PROJECT_GROUPS:
            for base in (self.root / "codespace" / group, self.parent / group):
                for name in ("AGENTS.md", ".harness-local/需求索引.md"):
                    with self.subTest(group=group, base=base, name=name):
                        self.assertTrue(self.policy.allows(str(base / name)))
                        self.assertIsNone(self.policy.check_message(f"查看 {base / name}"))

    def test_linked_and_removed_legacy_alias_have_same_target(self):
        alias = self.parent / "ExampleApp"
        canonical = self.root / "codespace/ExampleApp"
        alias.symlink_to("coding-harness/codespace/ExampleApp")
        self.assertEqual(self.policy.canonical_path(str(alias / "README.md")), canonical / "README.md")
        alias.unlink()
        self.assertEqual(self.policy.canonical_path(str(alias / "README.md")), canonical / "README.md")
        self.assertTrue(self.policy.allows(str(alias / "README.md")))

    def test_public_standards_and_project_requirement_sources_are_readable(self):
        paths = (
            "AGENTS.md", "README.md", "codespace/AGENTS.md",
            "docs/standards/engineering-conventions.md", "docs/standards/versions/0.2.0.json",
            "docs/architecture/versions/v1.0.0.md", "projects/ExampleData.md",
            "requirements/register.md", "templates/requirement.md", "local-records/README.md",
            "local-records/catalog.json", "local-records/projects/ExampleApp.md",
            "codespace/ExampleApp/local_docs/项目上下文与决策记录.md",
            "codespace/ExampleData/sample-service/README.md",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(self.policy.allows(path))
                self.assertTrue(self.policy.allows(str(self.root / path)))

    def test_unregistered_roots_and_central_private_data_are_denied(self):
        paths = (
            "codespace/Unknown/README.md", "codespace/ExampleApp-private/README.md",
            "config.bot.yaml", "docs/project_context.yaml", "docs/workspace_policy.yaml", "data/sessions.sqlite",
            "logs/im_bridge.log", "local-records/migrations/2026-10-27/baseline.json",
            "local-records/other.json", "im_bridge/config_loader.py",
            "/etc/hosts", "/opt/private/README.md", "/Users/another/private.md",
        )
        for path in paths:
            with self.subTest(path=path):
                self.assertFalse(self.policy.allows(path))

    def test_restricted_project_only_exposes_original_entries_and_local_requirement_index(self):
        for name in ("AGENTS.md", "README.md", "scripts/query.py", ".harness-local/需求索引.md"):
            self.assertTrue(self.policy.allows(f"codespace/ExampleOps/{name}"))
        for name in (".local/local-credentials.json", "scripts/private.py", "state.json", "scripts"):
            self.assertFalse(self.policy.allows(f"codespace/ExampleOps/{name}"))

    def test_private_paths_blocked_in_every_project(self):
        for group in PROJECT_GROUPS:
            for path in (".local/token.txt", ".git/config", ".kube/context", ".env",
                         ".env_dev.example", "config.yaml", "run-params.json"):
                with self.subTest(group=group, path=path):
                    self.assertFalse(self.policy.allows(f"codespace/{group}/{path}"))

    def test_traversal_does_not_extend_read_scope(self):
        for path in (
            "codespace/ExampleData/../../config.bot.yaml",
            "codespace/ExampleData/../../../outside.txt",
            "docs/standards/../../data/session.db",
            "codespace/ExampleOps/scripts/../.local/token.txt",
            str(self.parent / "ExampleData/../../outside.txt"),
            "/tmp/../etc/hosts",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.policy.allows(path))

    def test_symlinks_cannot_escape_or_disguise_private_paths(self):
        project = self.root / "codespace/ExampleData"
        for name, target in (
            ("external", Path(self.temp.name) / "outside"),
            ("private", self.root / "config.bot.yaml"),
            ("git-content", project / ".git/config"),
            ("loop", project / "loop"),
        ):
            link = project / name
            link.symlink_to(target)
            with self.subTest(name=name):
                self.assertFalse(self.policy.allows(str(link)))
        (project / "readme-link").symlink_to(project / "README.md")
        self.assertTrue(self.policy.allows(str(project / "readme-link")))

    def test_redirected_old_alias_is_not_trusted(self):
        alias = self.parent / "ExampleData"
        alias.symlink_to(Path(self.temp.name) / "outside")
        self.assertFalse(self.policy.allows(str(alias / "README.md")))

    def test_temporary_files_preserved_but_symlink_targets_checked(self):
        self.assertTrue(self.policy.allows("/tmp/im-report.md"))
        link = Path(self.temp.name) / "report-link"
        link.symlink_to(self.root / "config.bot.yaml")
        self.assertFalse(self.policy.allows(str(link)))

    def test_message_paths_quotes_spaces_punctuation_and_multiple_paths(self):
        path = self.root / "codespace/ExampleData/docs/需求 说明.md"
        for quote in ("'", '"', '`'):
            self.assertIsNone(self.policy.check_message(f"读取 {quote}{path}{quote}。"))
        self.assertIsNone(self.policy.check_message(
            f"查看 {self.root}/docs/standards/README.md，及 codespace/ExampleData/local_docs/需求.md"))
        self.assertIsNone(self.policy.check_message("查看 `ExampleData/README.md` 和 docs/standards/README.md:12"))
        self.assertIsNone(self.policy.check_message("解释 https://example.com/docs/api 和 API /v1/jobs"))
        for text in (
            f"查看 {self.root}/codespace/ExampleData/README.md 再读 {self.root}/data/private.db",
            "查看 codespace/ExampleData/../../data/private.db",
            "查看 ~/private/file", "查看 /opt/private/file", "读取 local-records/migrations/a.json",
            f"执行 `cat {self.root}/data/private.db`",
            f'运行 "cat {self.root}/data/private.db"',
            "执行 'cat local-records/migrations/a.json'",
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(self.policy.check_message(text))

    def test_prompt_uses_canonical_paths_and_keeps_project_specific_gates(self):
        with patch("im_bridge.codex_client.WorkspaceAccessPolicy", return_value=self.policy):
            client = CodexClient(CodexConfig(cli_working_dir=str(self.root)))
            for mode in ("NORMAL", "ANALYSIS_ONLY", "CONFIRMED"):
                prompt = client._build_prompt("查看需求", [], mode)
                self.assertIn("ExampleOps", prompt)
                self.assertIn(".harness-local/需求索引.md", prompt)
                self.assertIn("最新已接受决定", prompt)
                self.assertIn("受保护文件", prompt)
                self.assertIn("确认不会提升沙箱权限", prompt)
                self.assertNotIn("/Users/developer/Desktop/ExampleOps", prompt)

    def test_denial_stops_agent_and_confirmation_stays_session_scoped(self):
        with patch("im_bridge.codex_client.WorkspaceAccessPolicy", return_value=self.policy):
            client = CodexClient(CodexConfig(cli_working_dir=str(self.root)))
        first = SessionContext(session_id="one")
        second = SessionContext(session_id="two")
        with patch("im_bridge.codex_client.WorkspaceAccessPolicy", return_value=self.policy), \
                patch.object(client, "_execute_cli", return_value=AgentResult(success=True)) as execute:
            result = client.execute(f"查看 {self.root}/data/private.db", session_ctx=first)
            self.assertFalse(result.success)
            execute.assert_not_called()
            client.execute("修改 ExampleData/README.md", session_ctx=first)
            self.assertEqual(execute.call_args.args[3], "ANALYSIS_ONLY")
            client.execute("确认", session_ctx=first, sender_name="其他人")
            self.assertNotEqual(execute.call_args.args[3], "CONFIRMED")
            client.execute("确认", session_ctx=second, sender_name="示例确认人")
            self.assertNotEqual(execute.call_args.args[3], "CONFIRMED")
            client.execute("确认", session_ctx=first, sender_name="示例确认人")
            self.assertEqual(execute.call_args.args[3], "CONFIRMED")


if __name__ == "__main__":
    unittest.main()
