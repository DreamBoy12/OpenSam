"""Two subscriptions may share a process without sharing health or admission rules."""
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from im_bridge.channel_status import ChannelStatus
from im_bridge.config_loader import Config, FeishuCommentConfig, SessionConfig
from im_bridge.desktop_store import DesktopStore
from im_bridge.feishu_bot import FeishuBot
from im_bridge.feishu_comments import FeishuComments, CommentNotice
from im_bridge.listener_controls import mount_listeners, receiver_scope


class ExternalListenerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = Config(session=SessionConfig(db_path=str(Path(temp.name) / "session.db")))
        cfg.feishu.comments = FeishuCommentConfig(True, "bot", ["doc"], ["author"], ["codex"])
        self.store = DesktopStore(cfg)
        self.health = ChannelStatus(temp.name, store=self.store, scope=receiver_scope(cfg))
        self.addCleanup(self.health.close)
        self.health.set("feishu", "online", "ready")
        self.comments = FeishuComments(cfg, cli=Mock(), agent=Mock(), status=self.health)
        mgr = Mock(workspace=temp.name)
        mgr.status.return_value = {"external": [{"pid": os.getpid()}], "pid": None}
        self.app = FastAPI()
        mount_listeners(self.app, self.store, mgr)
        self.client = TestClient(self.app)

    def test_comment_failure_is_independent_and_idle_has_no_event(self):
        self.comments.stream_diagnostics(io.BytesIO(b"[event] ready event_key=drive.notice.comment_add_v1\n"))
        rows = self.client.get("/external-listeners").json()
        self.assertEqual([r["state"] for r in rows], ["online", "online"])
        self.assertIsNone(rows[1]["event"])
        self.comments.report("connecting", "retry")
        rows = self.client.get("/external-listeners").json()
        self.assertEqual([r["state"] for r in rows], ["online", "connecting"])
        with patch("im_bridge.channel_status.time.time", return_value=1):
            self.assertEqual(self.client.get("/external-listeners").json()[0]["state"], "unknown")

    def test_live_admission_revision_and_scope(self):
        rule = self.client.get("/external-listeners").json()[1]["rule"]
        url = "/external-listeners/comments"
        self.assertEqual(self.client.put(url, json={**rule, "excluded_documents": ["other"]}).status_code, 422)
        saved = self.client.put(url, json={**rule, "enabled": False}).json()["rule"]
        self.assertEqual(self.client.put(url, json=rule).status_code, 409)
        notice = CommentNotice("doc", "comment", "reply", "author", "add_reply")
        self.assertFalse(self.comments.admit(notice))
        saved = self.client.put(url, json={**saved, "enabled": True, "excluded_authors": ["author"]}).json()["rule"]
        self.assertFalse(self.comments.admit(notice))
        self.client.put(url, json={**saved, "excluded_authors": []}).raise_for_status()
        self.assertTrue(self.comments.admit(notice))
        self.assertFalse(self.comments.admit(notice))

    def test_listed_only_switch_narrows_and_restores_all_mentions(self):
        self.comments.policy.all_mentions = True
        self.health.listener_scope = receiver_scope(self.store.config)
        self.health.set("feishu_comments", "online", "ready")
        item = self.client.get("/external-listeners").json()[1]
        self.assertTrue(item["scope"]["all_mentions"])
        url = "/external-listeners/comments"
        rule = self.client.put(url, json={**item["rule"], "listed_only": True}).json()["rule"]
        new = CommentNotice("new-doc", "comment", "reply", "new-person", "add_reply")
        self.assertFalse(self.comments.admit(new))
        self.client.put(url, json={**rule, "listed_only": False}).raise_for_status()
        self.assertTrue(self.comments.admit(new))

    def test_direct_pause_precedes_attachment_and_reaction(self):
        config = self.store.config.feishu
        router = Mock(desktop_store=self.store, channel_status=self.health)
        bot = FeishuBot(config, router, str(self.store.path.parent / "files"))
        event = {"type": "im.message.receive_v1", "chat_type": "p2p", "chat_id": "oc_test",
                 "sender_id": "author", "sender_type": "user", "message_id": "om_123",
                 "message_type": "text", "content": "hello"}
        rule = self.client.get("/external-listeners").json()[0]["rule"]
        url = "/external-listeners/direct"
        saved = self.client.put(url, json={**rule, "enabled": False, "reaction": True}).json()["rule"]
        with patch.object(bot, "_acknowledge") as reaction, patch("im_bridge.reception_dispatcher.dispatch_reply") as route:
            bot._handle_event(event)
            route.assert_not_called()
            reaction.assert_not_called()
            self.client.put(url, json={**saved, "enabled": True}).raise_for_status()
            bot._handle_event(event)
            route.assert_called_once()
            reaction.assert_called_once_with("om_123")

    def test_old_receiver_cannot_claim_new_controls(self):
        self.health.listener_store = None
        self.health.set("feishu", "online", "ready")
        rows = self.client.get("/external-listeners").json()
        self.assertIsNone(rows[0]["scope"])
        self.assertEqual(rows[0]["state"], "unknown")
        self.assertEqual(self.client.put("/external-listeners/direct", json=rows[0]["rule"]).status_code, 409)
