"""Public, per-reply credits built from execution metadata."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3

from .output_guard import contains_private_output


SAM_REPLY = "[本次由 Sam 回复]"
SAM_QUESTION = "[本次由 Sam 追问，等待补充]"
SAM_FEEDBACK = "[本次由 Sam 反馈执行状态]"
TEMPORARY_SESSION = "临时会话"
NATIVE_ID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def public_label(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or not value.isprintable() or len(value) > 80 or contains_private_output(value, []):
        return ""
    return value.replace("[", "［").replace("]", "］")


def credit(agent="", session="", *, reply_only=False):
    who = "Sam"
    if agent:
        who += " 加 " + (public_label(agent) or "下游 Agent")
    who += f"：「{session}」" if session else " "
    return f"[本次由 {who}回复]" if reply_only else f"[本任务由 {who}处理完成]"


def signed_text(body, footer):
    if not footer:
        return body
    return f"{body}\n\n{footer}" if body else footer


def codex_session(config, native_id, registered_title=""):
    """Read only this CLI thread's name. Never use prompts or previews as a title."""
    label = public_label(registered_title)
    if isinstance(native_id, str) and NATIVE_ID.fullmatch(native_id):
        if config.mode == "cli":
            env = {**os.environ, **config.cli_env}
            home = env.get("CODEX_SQLITE_HOME") or env.get("CODEX_HOME") or Path.home() / ".codex"
            path = Path(home).expanduser() / "state_5.sqlite"
            try:
                uri = path.absolute().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=0.15)) as db:
                    columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
                    fields = ["name"] if "name" in columns else []
                    if {"first_user_message", "title"} <= columns:
                        # Older runtimes often copy the full first prompt into title.
                        fields.append("CASE WHEN title <> first_user_message THEN title END")
                    if fields:
                        row = db.execute("SELECT " + ",".join(fields) + " FROM threads WHERE id=?", (native_id,)).fetchone()
                        for field in row or ():
                            if name := public_label(field):
                                return name
            except (OSError, sqlite3.Error, ValueError):
                pass
        return label or "未命名会话 · " + native_id[-8:]
    return label or "会话名称未提供"
