"""Opt-in bot mentions in Feishu Docx comments, with durable admission and delivery."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from .attachment_store import AttachmentError, image_preview
from .channel_status import process_started
from .deepseek_provider import LoopError
from .desktop_agents import DesktopAgents
from .desktop_store import DesktopStore
from .feishu_comment_context import CommentImage, comment_context
from .im_attachments import bounded_cli_file, bounded_cli_read
from .message_router import IncomingMessage, OutgoingMessage
from .progress import report_to
from .reply_attribution import SAM_FEEDBACK, signed_text

logger = logging.getLogger(__name__)
EVENT = "drive.notice.comment_add_v1"
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
FILE_PATHS = {"docx": "docx", "doc": "docs", "sheet": "sheets", "bitable": "base",
              "slides": "slides", "file": "file", "apps": "page"}
RETRY_DELAYS = (5, 20)
PAGE_LIMIT = 10
POLL_SECONDS = 15
MAX_EVENT_LINE = 64 * 1024


def queue_scope(feishu):
    return hashlib.sha256(f"{feishu.profile}\0{feishu.comments.bot_open_id}".encode()).hexdigest()


def comment_document_token(conversation):
    if not conversation or conversation["platform"] != "feishu":
        return None
    parts = conversation["chat_id"].split(":")
    if len(parts) == 3 and parts[0] == "comment" and all(IDENTIFIER.fullmatch(item) for item in parts[1:]):
        return parts[1], "docx"
    if (len(parts) == 4 and parts[0] == "comment" and parts[1] in FILE_PATHS
            and all(IDENTIFIER.fullmatch(item) for item in parts[2:])):
        return parts[2], parts[1]
    return None


class ReadFailed(Exception):
    """No trustworthy response to a read; bounded retry is safe."""


class Review(Exception):
    """The record needs attention and must not be dispatched automatically."""


@dataclass(frozen=True)
class CommentNotice:
    document: str
    comment: str
    reply: str
    author: str
    kind: str
    file_type: str = "docx"

    @classmethod
    def from_event(cls, event, policy):
        if (not isinstance(event, dict) or event.get("type") != EVENT
                or event.get("is_mentioned") is not True
                or event.get("to_open_id") != policy.bot_open_id
                or event.get("from_user_type") != "user"):
            return None
        notice = cls(*(event.get(key) for key in (
            "file_token", "comment_id", "reply_id", "from_open_id", "notice_type", "file_type")))
        return notice if notice.allowed(policy) else None

    def allowed(self, policy):
        return (self.kind in ("add_comment", "add_reply")
                and all(isinstance(item, str) and IDENTIFIER.fullmatch(item)
                        for item in (self.document, self.comment, self.reply, self.author))
                and isinstance(self.file_type, str) and self.file_type in FILE_PATHS
                and (policy.all_mentions and policy.transport == "event" or
                     self.file_type == "docx" and self.document in policy.documents and self.author in policy.authors)
                and self.author != policy.bot_open_id)


def reply_elements(reply):
    if not isinstance(reply, dict) or not isinstance(reply.get("content"), dict):
        return []
    elements = reply["content"].get("elements")
    return [element for element in elements if isinstance(element, dict)] if isinstance(elements, list) else []


def reply_text(reply):
    return "".join(
        element["text_run"]["text"] for element in reply_elements(reply)
        if element.get("type") == "text_run"
        and isinstance(element.get("text_run"), dict)
        and isinstance(element["text_run"].get("text"), str)
    ).strip()


def text_mention(text, policy):
    alias = policy.text_mention
    if not alias:
        return None
    return re.match(rf"^{re.escape(alias)}(?=$|[\s:：,，])\s*[:：,，]?\s*", text, re.IGNORECASE)


def mentions_person(reply, open_id):
    return any(element.get("type") == "person" and isinstance(element.get("person"), dict)
               and element["person"].get("user_id") == open_id for element in reply_elements(reply))


def poll_comment(document, comment, reply, kind, policy, since):
    created = reply.get("create_time")
    if not isinstance(created, (str, int)) or not re.fullmatch(r"[0-9]{1,16}", str(created)):
        return None
    timestamp = int(created)
    if timestamp >= 10**12:
        timestamp /= 1000
    if timestamp < since:
        return None
    if policy.all_mentions:
        return None
    mentioned = mentions_person(reply, policy.bot_open_id)
    if not mentioned and not text_mention(reply_text(reply), policy):
        return None
    notice = CommentNotice(document, comment, reply.get("reply_id"), reply.get("user_id"), kind)
    return notice if notice.allowed(policy) else None


class CommentCLI:
    def __init__(self, config):
        self.command = [config.cli_path or "lark-cli"]
        if config.profile:
            self.command += ["--profile", config.profile]

    def call(self, args, content=None):
        try:
            result = subprocess.run(
                self.command + args, input=content, text=True, encoding="utf-8",
                capture_output=True, timeout=20, check=False,
            )
            output = json.loads(result.stdout)
        except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired):
            raise ReadFailed("飞书 CLI 无有效回包") from None
        if result.returncode != 0 or (isinstance(output, dict) and output.get("ok") is False):
            raise ReadFailed("飞书 CLI 请求失败，请核对评论权限与应用身份")
        return output.get("data", output) if isinstance(output, dict) else output

    def drive(self, args, content=None):
        payload = self.call(["drive", *args], content)
        if not isinstance(payload, dict):
            raise ReadFailed("飞书 CLI 回包格式变化")
        return payload

    def consume(self):
        return subprocess.Popen(
            self.command + ["event", "consume", EVENT, "--as", "bot"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    @staticmethod
    def target(notice):
        return ["--token", notice.document, "--type", notice.file_type, "--as", "bot"]

    def comment(self, notice):
        payload = self.drive(["+batch-query-comments", *self.target(notice),
                             "--comment-ids", notice.comment])
        items = payload.get("items")
        if not isinstance(items, list):
            raise ReadFailed("飞书评论查询回包格式变化")
        for item in items:
            if isinstance(item, dict) and item.get("comment_id") == notice.comment:
                return item
        raise ReadFailed("未读取到原评论")

    def document(self, notice):
        args = ["docs", "+fetch", "--doc", notice.document, "--as", "bot",
                "--doc-format", "xml", "--detail", "with-ids"]
        try:
            _, output, _ = bounded_cli_read(self.command + args, time.monotonic() + 15)
            payload = json.loads(output)
            snapshot = payload["data"]["document"]
            if payload.get("ok") is not True or snapshot.get("document_id") != notice.document:
                raise ValueError
        except (AttachmentError, OSError, AttributeError, KeyError, TypeError, ValueError):
            raise ReadFailed("未能回读这篇飞书文档") from None
        return snapshot

    def image(self, token):
        if not re.fullmatch(r"[A-Za-z0-9]{1,128}", token):
            raise ReadFailed("图片标识无效")
        try:
            data, _, receipt = bounded_cli_file(self.command + ["docs", "+media-download", "--as", "bot",
                "--token", token, "--output", "attachment"], None, time.monotonic() + 25)
            if not isinstance(receipt, dict) or receipt.get("ok") is not True:
                raise ReadFailed("未能确认图片下载结果")
            preview, mime = image_preview(data)
            return CommentImage(mime, preview)
        except (AttachmentError, OSError, ValueError) as exc:
            raise ReadFailed("机器人未能读取此图片，请核对媒体下载权限、文档权限和图片格式。") from exc

    def document_link(self, token, file_type="docx"):
        request = {"request_docs": [{"doc_token": token, "doc_type": file_type}], "with_url": True}
        args = ["drive", "metas", "batch_query", "--data", json.dumps(request), "--as", "bot"]
        try:
            code, output, _ = bounded_cli_read(self.command + args, time.monotonic() + 4)
            payload = json.loads(output)
            if code or payload.get("ok") is not True:
                raise ValueError
            meta = next(item for item in payload["data"]["metas"] if item["doc_token"] == token)
            url = urlsplit(meta["url"])
            host = url.hostname or ""
            valid_host = any(host == domain or host.endswith("." + domain)
                             for domain in ("feishu.cn", "larksuite.com"))
            if (url.scheme != "https" or not valid_host or url.username is not None or url.password is not None
                    or url.port not in (None, 443) or url.path.rstrip("/") != f"/{FILE_PATHS[file_type]}/{token}"):
                raise ValueError
        except (AttachmentError, OSError, AttributeError, KeyError, TypeError, ValueError, StopIteration):
            raise ReadFailed("未能取得飞书文档链接") from None
        return f"https://{host}/{FILE_PATHS[file_type]}/{token}"

    def replies(self, notice):
        base = ["+list-replies", *self.target(notice), "--comment-id", notice.comment,
                "--page-size", "100"]
        return self.items(base)

    def open_comments(self, document):
        return self.items(["+list-comments", "--token", document, "--type", "docx", "--as", "bot",
                           "--comment-scope", "partial", "--solved-status", "false", "--page-size", "100"])

    def items(self, base):
        args = base
        seen = set()
        for _ in range(PAGE_LIMIT):
            payload = self.drive(args)
            if not isinstance(payload.get("items"), list) or type(payload.get("has_more")) is not bool:
                raise ReadFailed("飞书评论分页回包格式变化")
            yield from (item for item in payload["items"] if isinstance(item, dict))
            if not payload["has_more"]:
                return
            page = payload.get("page_token")
            if not isinstance(page, str) or not page or page in seen:
                break
            seen.add(page)
            args = base + ["--page-token", page]
        raise ReadFailed("评论分页未能完整回读")

    def whole_answer(self, notice, text):
        content = {"file_type": notice.file_type, "reply_elements": [
            {"type": "mention_user", "mention_user": notice.author}, {"type": "text", "text": text}]}
        payload = self.drive(["file.comments", "create_v2", "--file-token", notice.document,
                              "--as", "bot", "--data", "-"], json.dumps(content, ensure_ascii=False))
        comment_id = payload.get("comment_id")
        return comment_id if isinstance(comment_id, str) and IDENTIFIER.fullmatch(comment_id) else ""

    def whole_comments(self, notice):
        return self.items(["+list-comments", *self.target(notice), "--comment-scope", "whole",
                           "--solved-status", "all", "--page-size", "100"])

    def answer(self, notice, text):
        content = json.dumps([{"type": "text", "text": text}], ensure_ascii=False)
        payload = self.drive(["+add-reply", *self.target(notice),
                             "--comment-id", notice.comment, "--content", "-"], content)
        remote_id = payload.get("reply_id")
        return remote_id if isinstance(remote_id, str) and IDENTIFIER.fullmatch(remote_id) else ""


class FeishuComments:
    def __init__(self, config, cli=None, agent=None, status=None):
        self.config = config
        self.status = status
        self.policy = config.feishu.comments
        self.scope = queue_scope(config.feishu)
        self.cli = cli if cli is not None else CommentCLI(config.feishu)
        self.store = DesktopStore(config)
        self.routes = DesktopAgents(self.store, config) if agent is None else None
        self.reply = agent
        self.owner_started = process_started(os.getpid())
        self.done = threading.Event()
        self.process_lock = threading.Lock()
        self.claim_lock = threading.Lock()
        self.claimed = set()
        self.process = None
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS feishu_comment_jobs (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, document TEXT NOT NULL,
                    comment TEXT NOT NULL, reply TEXT NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', answer TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '', source_sha TEXT NOT NULL DEFAULT '',
                    remote_id TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                    UNIQUE (scope, document, comment, reply));
                CREATE INDEX IF NOT EXISTS feishu_comment_work
                    ON feishu_comment_jobs(scope,state,next_attempt,id);
                CREATE TABLE IF NOT EXISTS feishu_comment_poll_baselines (
                    scope TEXT NOT NULL, document TEXT NOT NULL, since INTEGER NOT NULL,
                    PRIMARY KEY(scope,document));
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(feishu_comment_jobs)")}
            if "file_type" not in columns:
                db.execute("ALTER TABLE feishu_comment_jobs ADD COLUMN file_type TEXT NOT NULL DEFAULT 'docx'")
            if "whole_delivery" not in columns:
                db.execute("ALTER TABLE feishu_comment_jobs ADD COLUMN whole_delivery INTEGER NOT NULL DEFAULT 0")

    def report(self, state, detail):
        if self.status:
            self.status.set("feishu_comments", state, detail)

    def receive(self, event):
        return self.admit(CommentNotice.from_event(event, self.policy))

    def admit(self, notice, *, expected_revision=None):
        if notice is None or self.done.is_set() or not notice.allowed(self.policy):
            return False
        with self.store.connect() as db:
            from .listener_controls import read_rule
            db.execute("BEGIN IMMEDIATE")
            rule = read_rule(db, "comments")
            if expected_revision is not None and rule.revision != expected_revision:
                return False
            listed = not self.policy.all_mentions or rule.listed_only
            if not rule.enabled or (listed and (notice.file_type != "docx" or notice.document not in self.policy.documents
                    or notice.author not in self.policy.authors or notice.document in rule.excluded_documents
                    or notice.author in rule.excluded_authors)):
                return False
            added = db.execute("""INSERT OR IGNORE INTO feishu_comment_jobs
                (scope,document,comment,reply,author,kind,file_type) VALUES (?,?,?,?,?,?,?)""",
                (self.scope, notice.document, notice.comment, notice.reply, notice.author, notice.kind, notice.file_type)).rowcount
            if added:
                self.history(db, notice)
                if self.status:
                    self.status.activity("feishu_comments")
            return bool(added)

    def history_keys(self, notice):
        prefix = "comment" if notice.file_type == "docx" else f"comment:{notice.file_type}"
        thread = f"{prefix}:{notice.document}:{notice.comment}"
        message = IncomingMessage("feishu", "已收到飞书评论，等待读取。", "text", thread,
                                  notice.author, "飞书评论作者", bot_instance=self.scope,
                                  platform_msg_id=notice.reply)
        cid = self.store.conversation_id(message)
        if self.config.agent.topic_routing:
            # In-flight jobs accepted before the upgrade retain their original message keys.
            with self.store.connect() as db:
                legacy = db.execute("SELECT 1 FROM chat_messages WHERE message_key=?", (f"{cid}:{notice.reply}",)).fetchone()
            if not legacy:
                document_chat = f"{prefix}:{notice.document}:document"
                cid = self.store.conversation_id(replace(message, chat_id=document_chat))
                message = replace(message, history_conversation_id=cid)
        return message, cid, f"{cid}:{notice.reply}"

    def history(self, db, notice):
        message, cid, key = self.history_keys(notice)
        run = db.execute("SELECT * FROM executions WHERE message_key=?", (key,)).fetchone()
        if (run is not None and run["owner_pid"] == os.getpid()
                and run["owner_started"] == self.owner_started and run["state"] == "running"):
            return cid, key, run["id"]
        if run is None:
            if message.history_conversation_id:
                message = replace(message, chat_id=message.chat_id.rsplit(":", 1)[0] + ":document")
            self.store.receive(message, title_override="飞书评论", db=db)
        rid = self.store.start_execution(cid, key, resume=True, db=db)
        if run is None:
            self.store.step(rid, "accepted", "status", "已收到飞书评论", "", "completed", db=db)
            self.store.step(rid, "context", "search", "等待读取评论上下文", "", "running", db=db)
        return cid, key, rid

    def generate(self, notice, job, context, text, cid, key):
        if self.reply is not None:
            agent, result = self.reply(text, self.policy.agents, context=context)
            return agent, OutgoingMessage(text=result)
        message, _, _ = self.history_keys(notice)
        prefix = message.chat_id.rsplit(":", 1)[0] + ":"
        with self.store.connect() as db:
            # A whole-document answer is a new comment. Follow only verified outbound IDs
            # for this author/document, so a reply there can continue the original question.
            rows = db.execute("""WITH RECURSIVE threads(comment, cutoff, depth) AS (
                SELECT :comment, :job, 0 UNION ALL
                SELECT j.comment, j.id + 1, t.depth + 1 FROM threads t JOIN feishu_comment_jobs j
                  ON j.remote_id=t.comment AND j.id<t.cutoff AND j.whole_delivery=1
                WHERE t.depth<5 AND j.state='sent' AND j.scope=:scope AND j.document=:doc
                  AND j.file_type=:kind AND j.author=:author)
                SELECT DISTINCT j.id, m.message_key AS source, m.text AS user, a.text AS answer, q.item_key AS clarification, q.text AS target FROM threads t
                JOIN feishu_comment_jobs j ON j.comment=t.comment AND j.id<t.cutoff
                JOIN conversations c ON c.platform='feishu' AND c.bot_instance=j.scope AND (c.chat_id=:prefix || j.comment OR c.id=:cid)
                JOIN chat_messages m ON m.message_key=c.id || ':' || j.reply AND m.sender_id=j.author
                JOIN chat_messages a ON a.message_key=m.message_key || ':reply' AND a.status='sent'
                LEFT JOIN executions e ON e.message_key=m.message_key
                LEFT JOIN execution_steps q ON q.execution_id=e.id AND q.item_key='loop-clarify'
                WHERE j.state='sent' AND j.scope=:scope AND j.document=:doc AND j.file_type=:kind AND j.author=:author
                ORDER BY j.id DESC LIMIT 6""", dict(comment=notice.comment, job=job["id"], scope=self.scope,
                    doc=notice.document, kind=notice.file_type, author=notice.author, prefix=prefix,cid=cid)).fetchall()
        history = []
        for r in reversed(rows):
            origin = r["source"].rsplit(":",1)[0]
            loop = getattr(self.routes,"loop",None)
            route = loop.tasks.lookup(origin,notice.author,r["source"]) if loop else None
            history.append({"user":r["user"][:1600],"answer":r["answer"][:3500],
                            "clarifying":bool(r["clarification"]),"target":r["target"] or "",
                            "task":route.task if route else "", "revision":route.revision if route else "",
                            "generation":route.generation if route else 0})
        if self.config.agent.topic_routing:
            audience = hashlib.sha256(f"{self.scope}:{notice.file_type}:{notice.document}".encode()).hexdigest()
            if job["whole_delivery"] and not self.policy.all_mentions:
                audience += ":private:" + notice.author
            message = replace(message, topic_audience=audience, topic_lane=notice.comment)
        return self.routes.comment_response(text, self.policy.agents, context=context, history=history,
                                            message=replace(message, platform="feishu-comment", text=text), cid=cid, key=key)

    def poll_document(self, document):
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO feishu_comment_poll_baselines VALUES (?,?,?)",
                       (self.scope, document, int(time.time())))
            since = db.execute("SELECT since FROM feishu_comment_poll_baselines WHERE scope=? AND document=?",
                               (self.scope, document)).fetchone()["since"]
        for comment in self.cli.open_comments(document):
            if self.done.is_set():
                return
            comment_id = comment.get("comment_id")
            if not isinstance(comment_id, str) or not IDENTIFIER.fullmatch(comment_id):
                continue
            reply_list = comment.get("reply_list")
            replies = reply_list.get("replies", []) if isinstance(reply_list, dict) else []
            if comment.get("has_more") is True:
                replies = self.cli.replies(CommentNotice(document, comment_id, "", "", ""))
            elif not isinstance(replies, list):
                continue
            for index, reply in enumerate(replies):
                if isinstance(reply, dict):
                    kind = "add_comment" if index == 0 else "add_reply"
                    self.admit(poll_comment(document, comment_id, reply, kind, self.policy, since))

    def poll(self):
        logger.info("Feishu comment polling enabled for %d configured documents", len(self.policy.documents))
        while not self.done.is_set():
            failed = False
            for document in self.policy.documents:
                if self.done.is_set():
                    return
                try:
                    self.poll_document(document)
                except ReadFailed as exc:
                    failed = True
                    logger.warning("Feishu comment scan could not complete: %s", exc)
            self.report("failed" if failed else "polling", "评论版本检查失败" if failed else "评论轮询正常")
            self.done.wait(POLL_SECONDS)

    def update(self, job, state, *, detail="", attempts=0, after=0, answer=None, remote_id=None,
               agent=None, source_sha=None, whole_delivery=None, footer=""):
        if self.status and state in ("sent", "review", "local_only"):
            self.status.activity("feishu_comments", result={"sent": "已在同一文档回复", "review": "待核对", "local_only": "已保存到本机"}[state])
        notice = CommentNotice(*(job[key] for key in ("document", "comment", "reply", "author", "kind", "file_type")))
        _, cid, key = self.history_keys(notice)
        with self.store.connect() as db:
            self.store.save_reply_footer(db, key, footer)
            db.execute("""UPDATE feishu_comment_jobs SET state=?,detail=?,attempts=?,next_attempt=?,
                answer=COALESCE(?,answer),remote_id=COALESCE(?,remote_id),
                agent=COALESCE(?,agent),source_sha=COALESCE(?,source_sha),
                whole_delivery=COALESCE(?,whole_delivery) WHERE id=?""",
                (state, detail, attempts, time.time() + after,
                 "" if state == "local_only" else answer, remote_id, agent, source_sha, whole_delivery, job["id"]))
            row = db.execute("SELECT id FROM executions WHERE message_key=?", (key,)).fetchone()
            rid = row["id"] if row else None
            if rid is None:
                return
            if state == "ready":
                self.store.step(rid, "agent", "status", "答复已生成", "", "completed", db=db)
            elif state == "sending":
                self.store.step(rid, "delivery", "status", "正在确认飞书评论投递", "", "running", db=db)
            elif state in {"sent", "review", "local_only"}:
                delivered = state == "sent"
                successful = state != "review"
                label = {"sent": "飞书回复已确认", "review": "需要核对", "local_only": "答复已保存到本机"}[state]
                self.store.step(rid, "result", "status", label, detail,
                                "completed" if successful else "failed", db=db)
                if delivered:
                    self.store.step(rid, "delivery", "status", "飞书答复已回读", "", "completed", db=db)
                footer = self.store.reply_footer(key, db)
                marker = signed_text(self.reference(job), footer)
                result = job["answer"].removesuffix("\n\n" + marker)
                if state == "local_only":
                    result = answer
                    self.store.step(rid, "agent", "status", "答复已生成", "", "completed", db=db)
                elif not delivered:
                    result = detail + ("\n\n已生成的答复：\n" + result if result else "")
                    footer = SAM_FEEDBACK if self.routes and self.routes.loop else ""
                self.store.reply(cid, key, OutgoingMessage(text=result, reply_footer=footer), state if successful else "failed",
                                 sender_id="agent:cybersam-comment", sender_name="cyberSam", db=db)
                self.store.finish_execution(rid, "completed" if successful else "failed", db=db)
        if state == "review":
            logger.warning("Feishu document comment job %d: %s", job["id"], detail)

    def open_comment(self, notice):
        comment = self.cli.comment(notice)
        if comment.get("is_solved") is True:
            raise Review("评论已解决")
        if type(comment.get("is_whole")) is not bool or comment.get("is_solved") is not False:
            raise ReadFailed("无法核对评论类型和状态")
        return comment

    def source_text(self, notice, comment):
        if notice.kind == "add_comment":
            reply_list = comment.get("reply_list")
            roots = reply_list.get("replies") if isinstance(reply_list, dict) else None
            candidates = roots[:1] if isinstance(roots, list) else []
        else:
            candidates = self.cli.replies(notice)
        target = next((row for row in candidates if isinstance(row, dict)
                       and row.get("reply_id") == notice.reply), None)
        if target is None:
            raise ReadFailed("未读回触发回复")
        if target.get("user_id") != notice.author:
            raise Review("评论作者与飞书通知不符")
        if self.policy.transport == "poll" and not poll_comment(
            notice.document, notice.comment, target, notice.kind, self.policy, 0
        ):
            raise Review("原评论已移除机器人提及或触发前缀")
        if self.policy.all_mentions and not mentions_person(target, self.policy.bot_open_id):
            raise Review("原评论中已无对机器人的真实提及")
        text = reply_text(target)
        if prefix := text_mention(text, self.policy):
            text = text[prefix.end():]
        if not text and self.policy.all_mentions:
            text = "@cyberSam"
        if not text or len(text) > 6000:
            raise Review("仅处理 6000 字以内的纯文本评论")
        return text

    @staticmethod
    def reference(job):
        fingerprint = hashlib.sha256(
            "\0".join(job[key] for key in ("scope", "document", "comment", "reply")).encode()
        ).hexdigest()[:16]
        return f"〔CyberSAM {fingerprint}〕"

    def verify(self, job, notice):
        if job["whole_delivery"]:
            comments = ([self.cli.comment(replace(notice, comment=job["remote_id"]))] if job["remote_id"]
                        else self.cli.whole_comments(notice))
            for comment in comments:
                if comment.get("is_whole") is not True:
                    continue
                replies = (comment.get("reply_list") or {}).get("replies") or []
                root = replies[0] if replies else {}
                if (root.get("user_id") == self.policy.bot_open_id and mentions_person(root, notice.author)
                        and reply_text(root) == job["answer"] and isinstance(comment.get("comment_id"), str)):
                    self.update(job, "sent", answer="", remote_id=comment["comment_id"])
                    return
            raise ReadFailed("未回读到同一文档中的全文答复")
        for reply in self.cli.replies(notice):
            rid = reply.get("reply_id")
            if (isinstance(rid, str) and IDENTIFIER.fullmatch(rid)
                    and (not job["remote_id"] or rid == job["remote_id"])
                    and reply.get("user_id") == self.policy.bot_open_id
                    and reply_text(reply) == job["answer"]):
                self.update(job, "sent", answer="", remote_id=rid)
                return
        raise ReadFailed("未回读到机器人的评论回复")

    @staticmethod
    def image_signature(text, token):
        return "img:" + hashlib.sha256((text + "\0" + token).encode()).hexdigest()

    def process_one(self):
        with self.claim_lock:
            with self.store.connect() as db:
                jobs = db.execute("""SELECT * FROM feishu_comment_jobs
                    WHERE scope=? AND state IN ('queued','ready','sending') AND next_attempt <= ?
                    ORDER BY id LIMIT 32""", (self.scope, time.time())).fetchall()
            job = next((row for row in jobs if row["id"] not in self.claimed), None)
            if job is None:
                return False
            self.claimed.add(job["id"])
        try:
            return self._process_job(job)
        finally:
            with self.claim_lock:
                self.claimed.discard(job["id"])

    def _process_job(self, job):
        notice = CommentNotice(*(job[key] for key in ("document", "comment", "reply", "author", "kind", "file_type")))
        try:
            if not notice.allowed(self.policy):
                raise Review("文档或作者已不在授权范围")
            with self.store.connect() as db:
                cid, key, rid = self.history(db, notice)
            if job["state"] == "sending":
                self.verify(job, notice)
            elif job["state"] == "ready":
                if job["agent"] not in self.policy.agents:
                    raise Review("生成回复的 Agent 已移出授权范围")
                comment = self.open_comment(notice)
                if job["whole_delivery"] and not self.policy.all_mentions:
                    raise Review("接收配置已关闭同文档全文答复")
                if comment["is_whole"] != bool(job["whole_delivery"]):
                    raise Review("评论类型已变化")
                text = self.source_text(notice, comment)
                signature = hashlib.sha256(text.encode()).hexdigest()
                if job["source_sha"].startswith("img:"):
                    snapshot = self.cli.document(notice)
                    current = comment_context(snapshot, notice.comment, comment.get("quote"))
                    signature = self.image_signature(text, current.image_token)
                if signature != job["source_sha"]:
                    raise Review("原评论已修改，暂缓投递旧答复")
                if self.done.is_set():
                    return False
                # Persist the remote write intent first. A failure after this transition
                # can only be reconciled by a read, even if CLI returned no reply ID.
                if self.routes and self.routes.loop and self.routes.loop.topics:
                    try:
                        self.routes.loop.topics.assert_current(key)
                    except LoopError as error:
                        raise Review(str(error)) from None
                self.update(job, "sending")
                try:
                    send = self.cli.whole_answer if job["whole_delivery"] else self.cli.answer
                    remote_id = send(notice, job["answer"])
                except ReadFailed:
                    remote_id = ""
                self.update(job, "sending", after=1, remote_id=remote_id)
            else:
                self.store.step(rid, "context", "search", "正在读取飞书评论和正文", "", "running")
                comment = self.open_comment(notice)
                text = self.source_text(notice, comment)
                if self.done.is_set():
                    return False
                try:
                    snapshot = self.cli.document(notice) if notice.file_type == "docx" else {}
                except ReadFailed:
                    snapshot = {}
                context = comment_context(snapshot, notice.comment, comment.get("quote"))
                if context.image_token:
                    try:
                        context = replace(context, image=self.cli.image(context.image_token))
                    except ReadFailed:
                        pass
                    self.store.step(rid, "image", "search",
                                    "已读取评论引用的图片" if context.image else "机器人未能读取引用图片",
                                    "" if context.image else "请核对应用媒体下载权限、文档权限或图片格式。",
                                    "completed" if context.image else "failed")
                descriptions = {
                    "anchor": "已定位评论选区和邻近正文",
                    "quote_match": "已按唯一引用匹配正文段落",
                    "document": "已读取文档摘录",
                    "quote": "已读取评论引用",
                    "unavailable": "未获取到文档上下文",
                }
                with self.store.connect() as db:
                    db.execute("UPDATE chat_messages SET text=? WHERE message_key=?", (text, key))
                    if context.title:
                        db.execute("UPDATE conversations SET title=? WHERE id=?", ("飞书评论 · " + context.title, cid))
                    self.store.step(rid, "context", "search", descriptions[context.location], context.quote,
                                    "failed" if context.location == "unavailable" else "completed", db=db)
                    self.store.step(rid, "agent", "status", "正在生成答复", "", "running", db=db)
                if self.done.is_set():
                    return False
                try:
                    with report_to(lambda *args: self.store.step(rid, *args)):
                        agent, result = self.generate(notice, {**dict(job), "whole_delivery": comment["is_whole"]},
                                                      context, text, cid, key)
                except LoopError as error:
                    raise Review(str(error)) from None
                except subprocess.TimeoutExpired:
                    raise Review("生成答复超时，请在本机核对") from None
                except (OSError, RuntimeError, TypeError, ValueError):
                    raise Review("Agent 执行失败，请检查本机连接和配置") from None
                if not isinstance(result.text, str) or not result.text.strip():
                    raise Review("Agent 未返回可用于评论的文本")
                answer = result.text.strip()
                if not result.reply_footer:
                    answer = answer[:3500]  # Preserve the legacy comment profile.
                if comment["is_whole"] and not self.policy.all_mentions:
                    self.update(job, "local_only", agent=agent, answer=answer, footer=result.reply_footer,
                                detail="飞书全文评论不支持在原线程回复。")
                else:
                    signature = (self.image_signature(text, context.image_token) if context.image_token
                                 else hashlib.sha256(text.encode()).hexdigest())
                    wire = signed_text(answer + "\n\n" + self.reference(job), result.reply_footer)
                    self.update(job, "ready", agent=agent, source_sha=signature, footer=result.reply_footer,
                                whole_delivery=comment["is_whole"], answer=wire)
        except HTTPException as exc:
            self.update(job, "review", detail=str(exc.detail), answer="")
        except Review as exc:
            self.update(job, "review", detail=str(exc), answer="")
        except ReadFailed as exc:
            attempts = job["attempts"]
            if attempts >= len(RETRY_DELAYS):
                detail = str(exc)
                if job["state"] == "sending":
                    detail = "投递结果待人工确认。程序不会重复发送"
                self.update(job, "review", detail=detail, answer="")
            else:
                self.update(job, job["state"], detail=str(exc),
                            attempts=attempts + 1, after=RETRY_DELAYS[attempts])
        return True

    def work(self):
        while not self.done.is_set():
            try:
                if self.process_one():
                    continue
            except Exception as exc:
                logger.error("Feishu comment worker error: %s", type(exc).__name__)
                if self.done.wait(5):
                    return
            self.done.wait(0.5)

    def listen(self):
        while not self.done.is_set():
            with self.process_lock:
                if self.done.is_set():
                    return
                proc = self.process = self.cli.consume()
            diagnostics = threading.Thread(target=self.stream_diagnostics, args=(proc.stderr,), daemon=True)
            diagnostics.start()
            try:
                for line in iter(lambda: proc.stdout.readline(MAX_EVENT_LINE + 1), b""):
                    if self.done.is_set() or len(line) > MAX_EVENT_LINE:
                        break
                    try:
                        self.receive(json.loads(line))
                    except (UnicodeError, ValueError):
                        continue
            finally:
                with self.process_lock:
                    self.close_stream(proc)
                    self.process = None
                diagnostics.join(timeout=1)
                proc.stderr.close()
            if not self.done.is_set():
                self.report("connecting", "评论订阅已断开，等待重连")
                logger.warning("Feishu comment stream closed; check bot subscription, lark-cli and app permissions")
                self.done.wait(10)

    def stream_diagnostics(self, stream):
        ready = f"[event] ready event_key={EVENT}".encode()
        try:
            for line in stream:
                if line.strip() == ready:
                    self.report("online", "评论订阅已就绪")
                    logger.info("Feishu document comment event stream is ready")
        except (OSError, ValueError):
            return

    def start(self):
        self.report("connecting", "正在启动评论接收器")
        lock_path = self.store.path.with_name("feishu-comment-" + self.scope[:16] + ".lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.report("failed", "评论接收器已被占用")
                logger.error("Feishu comment receiver is already running")
                return
            try:
                self.run()
            finally:
                self.report("stopped", "评论接收器已停止")

    def run(self):
        if self.policy.transport == "event":
            try:
                available = self.cli.call(["event", "list", "--domain", "drive", "--json"])
            except ReadFailed:
                available = []
            if not isinstance(available, list) or not any(
                isinstance(entry, dict) and entry.get("key") == EVENT for entry in available
            ):
                logger.error("Feishu comment events require a supporting lark-cli (v1.0.100 verified)")
                return
        workers = [threading.Thread(target=self.work,name=f"feishu-comment-{i}",daemon=True)
                   for i in range(4 if self.config.agent.topic_routing else 1)]
        for worker in workers:
            worker.start()
        recovery = None
        if self.policy.all_mentions and self.policy.transport == "event":
            from .feishu_comment_recovery import MentionRecovery
            recovery = threading.Thread(target=MentionRecovery(self).run, name="feishu-mention-recovery", daemon=True)
            recovery.start()
        try:
            if self.policy.transport == "poll":
                self.poll()
            else:
                self.listen()
        finally:
            self.stop()
            for worker in workers:
                worker.join(timeout=2)
            if recovery:
                recovery.join(timeout=2)

    @staticmethod
    def close_stream(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdin.close()
        proc.stdout.close()

    def stop(self):
        self.done.set()
        with self.process_lock:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()


def main():
    from .config_loader import load_config
    parser = argparse.ArgumentParser(description="Read local Feishu comment delivery status")
    parser.add_argument("--config", required=True)
    cfg = load_config(parser.parse_args().config)
    path = Path(cfg.session.db_path).resolve().with_name("desktop.sqlite3")
    counts, recent = [], []
    if path.is_file():
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='feishu_comment_jobs'").fetchone():
                scope = (queue_scope(cfg.feishu),)
                counts = db.execute("""SELECT state,count(*) count FROM feishu_comment_jobs
                    WHERE scope=? GROUP BY state""", scope).fetchall()
                recent = db.execute("""SELECT id,state,detail FROM feishu_comment_jobs
                    WHERE scope=? ORDER BY id DESC LIMIT 20""", scope).fetchall()
        finally:
            db.close()
    print(json.dumps({"enabled": cfg.feishu.comments.enabled, "transport": cfg.feishu.comments.transport,
                      "counts": [dict(row) for row in counts],
                      "recent": [dict(row) for row in recent]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
