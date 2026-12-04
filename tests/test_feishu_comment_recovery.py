import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from im_bridge.config_loader import Config, FeishuCommentConfig, SessionConfig
from im_bridge.feishu_comments import CommentCLI, FeishuComments
from im_bridge.feishu_comment_recovery import MentionRecovery
from im_bridge.listener_controls import ListenerRule


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        cfg = Config(session=SessionConfig(db_path=str(path / "session.db")))
        catalog = path / "index.sqlite3"
        with sqlite3.connect(catalog) as db:
            db.execute("CREATE TABLE entries (document_id, status)")
            db.execute("INSERT INTO entries VALUES ('newDoc','active')")
        cfg.feishu.comments = FeishuCommentConfig(enabled=True, bot_open_id="ou_bot", agents=["codex"],
                                                   all_mentions=True, reconcile_catalog=str(catalog))
        self.cli = Mock(spec=CommentCLI)
        self.rx = FeishuComments(cfg, self.cli, Mock())
        self.scan = MentionRecovery(self.rx)
        self.now = int(time.time())
        self.root = dict(reply_id="r", user_id="ou_visitor", create_time=self.now-500, update_time=self.now,
                         content={"elements":[{"type":"person","person":{"user_id":"ou_bot"}}]})
        self.thread = dict(comment_id="c", is_solved=False, is_whole=False, reply_list={"replies":[self.root]})
        self.cli.items.return_value = [self.thread]
        self.cli.target.side_effect = CommentCLI.target

    def count(self):
        with self.rx.store.connect() as db:
            return db.execute("SELECT count(*) FROM feishu_comment_jobs").fetchone()[0]

    def test_edited_mention_discovered_in_catalog_without_notification(self):
        self.scan.step()
        self.assertEqual(1, self.count())
        self.assertIn("newDoc", self.cli.items.call_args.args[0])
        self.scan.scan("newDoc", "docx", self.now, 0)
        self.assertEqual(1, self.count())
        with self.rx.store.connect() as db:
            self.assertGreater(db.execute("SELECT checked FROM feishu_mention_checks").fetchone()[0], 0)

    def test_old_mentions_plain_text_wrong_target_and_self_are_ignored(self):
        for attrs in ({"update_time":self.now-10}, {"user_id":"ou_bot"},
                      {"content":{"elements":[{"type":"text_run","text_run":{"text":"@cyberSam"}}]}},
                      {"content":{"elements":[{"type":"person","person":{"user_id":"ou_other"}}]}}):
            self.thread["reply_list"]["replies"] = [{**self.root, **attrs}]
            self.scan.scan("newDoc", "docx", self.now, 0)
        self.assertEqual(0, self.count())

    def test_rules_changed_during_scan_or_paused_never_admit(self):
        with self.rx.store.connect() as db:
            db.execute("INSERT INTO listener_rules VALUES (?,?)", ("comments", ListenerRule(revision=1).model_dump_json()))
        self.scan.scan("newDoc", "docx", self.now, 0)
        self.assertEqual(0, self.count())
        with self.rx.store.connect() as db:
            db.execute("UPDATE listener_rules SET body=?", (ListenerRule(revision=2, enabled=False).model_dump_json(),))
        self.cli.items.reset_mock()
        self.scan.step()
        self.cli.items.assert_not_called()
