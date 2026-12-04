"""Public execution updates; never forward raw protocol payloads or private reasoning."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re

from .output_guard import contains_private_output

_sink = ContextVar("execution_progress", default=None)
_secret = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|Bearer\s+\S+)|(?:--(?:password|token|secret|api-key))\s+\S+", re.I)


def safe_text(value, limit=6000):
    if not isinstance(value, str):
        return ""
    # Inspect before truncating; a secret near the end must block the whole field.
    if contains_private_output(value, []) or _secret.search(value):
        return "[含敏感信息，已隐藏]"
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value)
    return value if len(value) <= limit else value[:limit] + "\n[内容较长，已截断]"


@contextmanager
def report_to(callback):
    token = _sink.set(callback)
    try:
        yield
    finally:
        _sink.reset(token)


def emit(key, kind, title, text="", status="completed"):
    sink = _sink.get()
    if sink is not None:
        try:
            sink(str(key)[:160], kind, safe_text(title, 120), safe_text(text), status)
        except Exception:
            # Progress observation must never retry or interrupt a business operation.
            logging.getLogger(__name__).warning("Unable to save execution progress")


def codex_event(event):
    if not isinstance(event, dict):
        return
    event_type = event.get("type")
    if event_type not in {"item.started", "item.updated", "item.completed"}:
        return
    item = event.get("item")
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        return
    key, kind = item["id"], item.get("type")
    status = "completed" if event_type == "item.completed" else "running"
    if item.get("status") in {"failed", "declined"}:
        status = "failed"
    if kind == "reasoning":
        # exec's public reasoning summary only; no rollout/analysis/raw-content fields.
        emit(key, "summary", "思考摘要", item.get("text", ""), status)
    elif kind == "agent_message":
        emit(key, "message", "Codex 输出", item.get("text", ""), status)
    elif kind == "command_execution":
        code = item.get("exit_code")
        if isinstance(code, int) and code != 0:
            status = "failed"
        command = safe_text(item.get("command", ""), 2000)
        output = safe_text(item.get("aggregated_output", ""), 4000)
        text = command + ("\n\n" + output if output else "")
        if isinstance(code, int):
            text += f"\n退出码：{code}"
        emit(key, "command", "执行命令", text, status)
    elif kind == "mcp_tool_call":
        # Arbitrary MCP arguments/results may contain credentials; retain safe identity only.
        emit(key, "tool", "调用工具", f"{safe_text(item.get('server', ''), 120)} · {safe_text(item.get('tool', ''), 120)}", status)
    elif kind == "web_search":
        emit(key, "search", "搜索资料", item.get("query", ""), status)
    elif kind == "file_change":
        changes = item.get("changes", [])
        text = "\n".join(f"{c.get('kind', '')} {c.get('path', '')}" for c in changes if isinstance(c, dict)) if isinstance(changes, list) else ""
        emit(key, "file", "文件变更", text, status)
    elif kind == "todo_list":
        items = item.get("items", [])
        text = "\n".join(f"{'✓' if t.get('completed') else '○'} {t.get('text', '')}" for t in items if isinstance(t, dict)) if isinstance(items, list) else ""
        emit(key, "plan", "处理计划", text, status)
