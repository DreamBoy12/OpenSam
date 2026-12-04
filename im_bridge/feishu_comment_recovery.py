"""Bounded backfill for comment mentions whose create notification did not arrive."""
import logging
from pathlib import Path
import sqlite3
import time

from .feishu_comments import CommentNotice, FILE_PATHS, IDENTIFIER, ReadFailed, mentions_person
from .listener_controls import read_rule

logger = logging.getLogger(__name__)
INTERVAL = 3
RECENT_LIMIT = 8


def modified_at(reply):
    values = []
    for key in ("create_time", "update_time"):
        value = str(reply.get(key, ""))
        if value.isascii() and value.isdecimal() and len(value) <= 16:
            stamp = int(value)
            values.append(stamp // 1000 if stamp >= 10**12 else stamp)
    return max(values, default=0)


class MentionRecovery:
    def __init__(self, receiver):
        self.receiver = receiver
        self.catalog = []
        self.refresh_after = 0
        self.prefer_recent = True
        with receiver.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS feishu_mention_checks (
                scope TEXT, document TEXT, file_type TEXT, attempted REAL, checked REAL,
                PRIMARY KEY(scope,document,file_type))""")
            db.execute("INSERT OR IGNORE INTO feishu_comment_poll_baselines VALUES (?,?,?)",
                       (receiver.scope, "@mentions", int(time.time())))
            self.start = db.execute("SELECT since FROM feishu_comment_poll_baselines WHERE scope=? AND document=?",
                                    (receiver.scope, "@mentions")).fetchone()[0]

    def catalog_documents(self, now):
        path = self.receiver.policy.reconcile_catalog
        if path and now >= self.refresh_after:
            self.refresh_after = now + 120
            try:
                uri = Path(path).as_uri() + "?mode=ro"
                db = sqlite3.connect(uri, uri=True, timeout=2)
                try:
                    self.catalog = [(token, "docx") for token, in db.execute(
                        "SELECT DISTINCT document_id FROM entries WHERE status='active' ORDER BY document_id")
                        if isinstance(token, str) and IDENTIFIER.fullmatch(token)]
                finally:
                    db.close()
            except (OSError, ValueError, sqlite3.Error):
                logger.warning("无法更新飞书评论补查目录，保留已读取范围")
        return self.catalog

    def scan(self, document, file_type, since, revision):
        receiver = self.receiver
        source = CommentNotice(document, "", "", "", "", file_type)
        comments = receiver.cli.items(["+list-comments", *receiver.cli.target(source), "--comment-scope", "all",
                                       "--solved-status", "false", "--page-size", "100"])
        for thread in comments:
            if receiver.done.is_set():
                return
            cid = thread.get("comment_id")
            if not isinstance(cid, str) or not IDENTIFIER.fullmatch(cid) or thread.get("is_solved") is not False:
                continue
            roots = (thread.get("reply_list") or {}).get("replies") or []
            if not roots:
                continue
            first = roots[0].get("reply_id")
            replies = (receiver.cli.replies(CommentNotice(document, cid, "", "", "", file_type))
                       if thread.get("has_more") is True else roots)
            for reply in replies:
                if not isinstance(reply, dict) or modified_at(reply) < since:
                    continue
                if mentions_person(reply, receiver.policy.bot_open_id):
                    rid = reply.get("reply_id")
                    kind = "add_comment" if rid == first else "add_reply"
                    receiver.admit(CommentNotice(document, cid, rid, reply.get("user_id"), kind, file_type),
                                   expected_revision=revision)

    def step(self):
        rx = self.receiver
        now = time.time()
        with rx.store.connect() as db:
            rule = read_rule(db, "comments")
            if not rule.enabled:
                return
            recent = [(d, t) for d, t in db.execute("""SELECT document,file_type FROM feishu_comment_jobs
                WHERE scope=? GROUP BY document,file_type ORDER BY MAX(id) DESC LIMIT ?""", (rx.scope, RECENT_LIMIT))]
            checks = {(d, t): (a, c) for d, t, a, c in db.execute(
                "SELECT document,file_type,attempted,checked FROM feishu_mention_checks WHERE scope=?", (rx.scope,))}
        listed = [(d, "docx") for d in rx.policy.documents if d not in rule.excluded_documents]
        if rule.listed_only:
            candidates = set(listed)
        else:
            candidates = set(recent + listed + self.catalog_documents(now))
        hot = set(recent + listed[:RECENT_LIMIT]) & candidates
        groups = [(hot, 25), (candidates - hot, 120)]
        if not self.prefer_recent:
            groups.reverse()
        self.prefer_recent = not self.prefer_recent
        for group, delay in groups:
            due = [key for key in group if key[1] in FILE_PATHS and now - checks.get(key, (0, 0))[0] >= delay]
            if due:
                key = min(due, key=lambda k: (checks.get(k, (0, 0))[0], k))
                break
        else:
            return
        last = checks.get(key, (0, 0))[1]
        # Overlap successful checks to accommodate the API's second-resolution timestamps.
        since = max(self.start, rule.changed_at, int(last) - 60)
        completed = False
        try:
            self.scan(*key, since, rule.revision)
            completed = not rx.done.is_set()
        finally:
            with rx.store.connect() as db:
                db.execute("INSERT OR REPLACE INTO feishu_mention_checks VALUES (?,?,?,?,?)",
                           (rx.scope, *key, now, now if completed else last))
            if rx.status:
                rx.status.reconciliation(len(candidates), completed)

    def run(self):
        while not self.receiver.done.is_set():
            try:
                self.step()
            except (ReadFailed, OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
                logger.warning("飞书评论补查暂未完成 (%s)", type(exc).__name__)
            self.receiver.done.wait(INTERVAL)
