import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CHECKER = Path(__file__).resolve().parents[1] / "scripts/check_shareable.py"
DESTINATION = "https://example.invalid/org/OpenSam.git"


class ShareableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "README.md").write_text("Example shared code\n")
        self.git("add", "README.md")
        self.git("commit", "-qm", "初始化：测试仓库")
        self.anchor = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("config", "sam.publicRoot", self.anchor)
        self.git("config", "sam.allowedRemote", DESTINATION)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True)

    def check(self, *args, stdin=""):
        return subprocess.run([sys.executable, str(CHECKER), *args], cwd=self.root,
                              capture_output=True, text=True, input=stdin)

    def push(self, oid=None, remote_ref="refs/heads/main"):
        return self.check("--pre-push", "origin", DESTINATION,
                          stdin=f"refs/heads/main {oid or self.anchor} {remote_ref} {'0' * 40}\n")

    def test_normal_history_passes_and_private_refs_fail(self):
        self.assertEqual(self.push().returncode, 0)
        self.assertNotEqual(self.push(remote_ref="refs/heads/private-history").returncode, 0)
        self.assertNotEqual(self.check("--pre-push", "other", "https://example.invalid/repo").returncode, 0)

    def test_local_files_blocked_even_if_force_added_or_deleted_later(self):
        (self.root / "config.yaml").write_text("example: local-value\n")
        self.git("add", "config.yaml")
        self.assertNotEqual(self.check("--staged").returncode, 0)
        self.git("commit", "-qm", "测试：本机文件")
        self.git("rm", "config.yaml")
        self.git("commit", "-qm", "测试：移除本机文件")
        self.assertNotEqual(self.check("--history", "HEAD").returncode, 0)

    def test_another_root_is_blocked_even_with_clean_current_tree(self):
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        other = self.git("commit-tree", tree, "-m", "测试：其他起点").stdout.strip()
        merged = self.git("commit-tree", tree, "-p", self.anchor, "-p", other,
                          "-m", "测试：合并其他历史").stdout.strip()
        result = self.push(merged)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unapproved root/history", result.stderr)

    def test_ignored_files_and_local_markers_are_rejected(self):
        (self.root / ".gitignore").write_text("private-notes.txt\n/local-records/\n")
        (self.root / "private-notes.txt").write_text("notes\n")
        self.git("add", ".gitignore")
        self.git("add", "-f", "private-notes.txt")
        self.assertNotEqual(self.check("--staged").returncode, 0)
        self.git("rm", "--cached", "private-notes.txt")
        directory = self.root / "local-records/gitee-migration"
        directory.mkdir(parents=True)
        (directory / "private-markers.json").write_text('["FixturePrivateProject"]')
        (self.root / "README.md").write_text("FixturePrivateProject\n")
        self.git("add", "README.md")
        result = self.check("--staged")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("FixturePrivateProject", result.stderr)
