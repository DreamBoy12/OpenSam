"""Session commands - parse IM commands and generate response text.

Supported commands:
  /tasks              - list active tasks grouped by project
  /sessions           - list all registered dev sessions
  /status S02         - show session details and latest task
  /to S02 <content>   - send input to specific session (one-shot)
  /use S02            - bind current session as default target
  /unuse              - clear current binding
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .session_registry import SessionRegistry, Session, Task

logger = logging.getLogger(__name__)


@dataclass
class CommandResult:
    handled: bool = True        # whether this was a recognized command
    text: str = ""             # response text to send back
    action: str = ""           # "query" | "bind" | "unbind" | "redirect"
    target_session_id: str = ""   # for redirect: which session to send to
    payload: str = ""           # for redirect: the actual content to send


class SessionCommands:
    """Parses and executes IM session commands."""

    def __init__(self, registry: SessionRegistry, timezone_str: str = "Asia/Shanghai",
                 page_size: int = 10):
        self.registry = registry
        self._tz = ZoneInfo(timezone_str)
        self.page_size = page_size

    def parse_and_execute(
        self,
        text: str,
        platform: str,
        bot_instance: str,
        chat_id: str,
        user_id: str,
        reply_to_msg_id: str = "",
    ) -> CommandResult:
        """Parse IM text and execute if it's a command.

        Returns CommandResult with handled=True if this was a command,
        handled=False if it's a normal message for the agent.
        """
        stripped = text.strip()
        if not stripped.startswith("/"):
            return CommandResult(handled=False)

        parts = stripped.split(maxsplit=1)
        cmd = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""

        if cmd == "/tasks":
            return self._cmd_tasks()
        elif cmd == "/sessions":
            return self._cmd_sessions()
        elif cmd == "/status":
            return self._cmd_status(rest)
        elif cmd == "/to":
            return self._cmd_to(rest)
        elif cmd == "/use":
            return self._cmd_use(rest, platform, bot_instance, chat_id, user_id)
        elif cmd == "/unuse":
            return self._cmd_unuse(platform, bot_instance, chat_id, user_id)
        else:
            return CommandResult(
                handled=True,
                text=f"未知指令: {cmd}\n"
                     "可用指令: /tasks /sessions /status S02 /to S02 <内容> /use S02 /unuse",
            )

    # --- /tasks ---

    def _cmd_tasks(self) -> CommandResult:
        tasks = self.registry.list_active_tasks()
        if not tasks:
            return CommandResult(
                handled=True,
                text="当前没有执行中或等待回复的任务。发送 /sessions 查看已接入的开发会话。",
            )

        sessions_by_id: dict[str, Session] = {}
        for s in self.registry.list_sessions():
            sessions_by_id[s.session_id] = s

        projects_by_id = {p.project_id: p for p in self.registry.list_projects()}

        grouped: dict[str, list[tuple[Session, Task]]] = {}
        for t in tasks:
            s = sessions_by_id.get(t.session_id)
            if not s or s.archived:
                continue
            proj = projects_by_id.get(s.project_id)
            proj_name = proj.display_name if proj else s.project_id
            grouped.setdefault(proj_name, []).append((s, t))

        lines: list[str] = []
        lines.append(f"当前任务 · 更新于 {self._now_str()}")
        running = sum(1 for t in tasks if t.status == "running")
        waiting = sum(1 for t in tasks if t.status == "waiting_input")
        queued = sum(1 for t in tasks if t.status == "queued")
        lines.append(f"执行中 {running} 个 · 等待回复 {waiting} 个 · 排队 {queued} 个")
        lines.append("")

        for proj_name, entries in grouped.items():
            lines.append(proj_name)
            for s, t in entries:
                icon = self._status_icon(t.status)
                lines.append(f"  {icon} {s.short_code} · {s.title or '未命名'}")
                if t.progress_summary:
                    lines.append(f"     {t.progress_summary}")
                if t.status == "waiting_input" and t.pending_question:
                    lines.append(f"     等待你确认：{t.pending_question}")
                lines.append(f"     最近进度：{self._relative_time(t.updated_at)}")
            lines.append("")

        lines.append("发送 /status S02 查看详情")
        lines.append("发送 /to S02 <内容> 向该会话发送指令")
        lines.append("发送 /sessions 查看全部会话")

        return CommandResult(handled=True, text="\n".join(lines))

    # --- /sessions ---

    def _cmd_sessions(self) -> CommandResult:
        sessions = [s for s in self.registry.list_sessions() if not s.archived]
        if not sessions:
            return CommandResult(
                handled=True,
                text="尚无已接入的开发会话，请先在开发工具中登记或绑定会话。",
            )

        projects_by_id = {p.project_id: p for p in self.registry.list_projects()}
        lines: list[str] = []
        lines.append(f"开发会话 · 共 {len(sessions)} 个 · 更新于 {self._now_str()}")

        for s in sessions:
            proj = projects_by_id.get(s.project_id)
            proj_name = proj.display_name if proj else s.project_id
            conn_state = self.registry.get_effective_connection_state(
                s.session_id, self.registry_timeout()
            )
            task = self.registry.get_active_task_for_session(s.session_id)
            if task:
                status_label = {"running": "执行中", "waiting_input": "等待回复",
                                "queued": "排队中"}.get(task.status, task.status)
            elif conn_state == "online":
                status_label = "空闲"
            elif conn_state == "offline":
                status_label = "离线"
            else:
                status_label = "状态未知"

            lines.append(f"{s.short_code}  {proj_name} / {s.title or '未命名'}       {status_label}")

        binding = ""  # user binding handled by caller
        lines.append("")
        lines.append("发送 /use S02 选择会话，或 /to S02 <内容> 单次发送。")
        lines.append("此列表仅包含已接入 Bridge 的开发会话。")

        return CommandResult(handled=True, text="\n".join(lines))

    # --- /status S02 ---

    def _cmd_status(self, target: str) -> CommandResult:
        target = target.strip()
        if not target:
            return CommandResult(handled=True, text="用法: /status S02")

        session = self._resolve_session(target)
        if not session:
            return CommandResult(handled=True,
                                 text=f"找不到会话 {target}。发送 /sessions 查看可用会话。")

        conn = self.registry.get_connection(session.session_id)
        effective_conn = self.registry.get_effective_connection_state(
            session.session_id, self.registry_timeout()
        )
        task = self.registry.get_active_task_for_session(session.session_id)
        if not task:
            task = self.registry.get_latest_task_for_session(session.session_id)

        projects_by_id = {p.project_id: p for p in self.registry.list_projects()}
        proj = projects_by_id.get(session.project_id)
        proj_name = proj.display_name if proj else session.project_id

        caps = self.registry.get_session_capabilities(session)

        lines: list[str] = []
        lines.append(f"{session.short_code} · {proj_name} / {session.title or '未命名'}")
        lines.append(f"设备: {session.device_id or '未指定'}")
        lines.append(f"Agent: {session.agent_type or '未指定'}")
        lines.append(f"工作目录: {session.working_dir or '未指定'}")
        lines.append(f"连接状态: {effective_conn}")
        if caps:
            lines.append(f"能力: {', '.join(caps)}")

        if task:
            lines.append("")
            lines.append(f"任务: {task.task_id}")
            lines.append(f"状态: {self._status_label(task.status)}")
            if task.progress_summary:
                lines.append(f"进度: {task.progress_summary}")
            if task.status == "waiting_input" and task.pending_question:
                lines.append(f"待回答: {task.pending_question}")
            lines.append(f"更新: {self._relative_time(task.updated_at)}")
        else:
            lines.append("")
            lines.append("当前无活动任务")

        return CommandResult(handled=True, text="\n".join(lines))

    # --- /to S02 <content> ---

    def _cmd_to(self, rest: str) -> CommandResult:
        match = re.match(r"^(\S+)\s+(.+)$", rest, re.DOTALL)
        if not match:
            return CommandResult(handled=True, text="用法: /to S02 <内容>")

        target_code = match.group(1)
        content = match.group(2).strip()

        session = self._resolve_session(target_code)
        if not session:
            return CommandResult(handled=True,
                                 text=f"找不到会话 {target_code}。发送 /sessions 查看可用会话。")

        if session.archived:
            return CommandResult(handled=True,
                                 text=f"会话 {target_code} 已归档，无法发送。")

        conn_state = self.registry.get_effective_connection_state(
            session.session_id, self.registry_timeout()
        )
        if conn_state == "offline":
            return CommandResult(
                handled=True,
                text=f"会话 {target_code} 当前离线，连接状态未知。请确认设备在线后重试。",
            )

        return CommandResult(
            handled=True,
            action="redirect",
            target_session_id=session.session_id,
            payload=content,
            text=self._receipt_text(session, content),
        )

    # --- /use S02 ---

    def _cmd_use(self, target: str, platform: str, bot_instance: str,
                 chat_id: str, user_id: str) -> CommandResult:
        target = target.strip()
        if not target:
            binding = self.registry.get_user_binding(platform, bot_instance, chat_id, user_id)
            if binding:
                session = self.registry.get_session(binding)
                if session:
                    return CommandResult(
                        handled=True,
                        text=f"当前绑定: {session.short_code} · {session.title or '未命名'}",
                    )
            return CommandResult(handled=True, text="当前未绑定会话。用法: /use S02")

        session = self._resolve_session(target)
        if not session:
            return CommandResult(handled=True,
                                 text=f"找不到会话 {target}。发送 /sessions 查看可用会话。")

        if session.archived:
            return CommandResult(handled=True,
                                 text=f"会话 {target} 已归档，无法绑定。")

        self.registry.set_user_binding(platform, bot_instance, chat_id, user_id, session.session_id)
        return CommandResult(
            handled=True,
            action="bind",
            target_session_id=session.session_id,
            text=f"已绑定 {session.short_code} · {session.title or '未命名'}\n"
                 f"后续消息将默认发送到此会话。发送 /unuse 取消绑定。",
        )

    # --- /unuse ---

    def _cmd_unuse(self, platform: str, bot_instance: str,
                   chat_id: str, user_id: str) -> CommandResult:
        cleared = self.registry.clear_user_binding(platform, bot_instance, chat_id, user_id)
        if cleared:
            return CommandResult(
                handled=True,
                action="unbind",
                text="已取消当前会话绑定。后续消息需要指定目标或重新 /use。",
            )
        return CommandResult(
            handled=True,
            text="当前未绑定会话，无需取消。",
        )

    # --- Helpers ---

    def _resolve_session(self, target: str) -> Session | None:
        """Resolve short code, session_id, or alias to Session."""
        session = self.registry.get_session_by_short_code(target.upper())
        if session:
            return session
        session = self.registry.get_session(target)
        return session

    def _receipt_text(self, session: Session, content: str) -> str:
        proj_name = session.project_id
        projects = {p.project_id: p for p in self.registry.list_projects()}
        if session.project_id in projects:
            proj_name = projects[session.project_id].display_name
        label = f"[{proj_name} · {session.title or '未命名'} · {session.short_code}]"
        preview = content[:60] + ("..." if len(content) > 60 else "")
        return f"已接收 → {proj_name} / {session.title or '未命名'} / {session.short_code}\n指令：{preview}\n状态：排队中"

    def registry_timeout(self) -> int:
        return 60

    def _now_str(self) -> str:
        now = datetime.now(self._tz)
        return now.strftime("%H:%M (%Z)")

    def _relative_time(self, ts: float) -> str:
        if not ts:
            return "未知"
        diff = datetime.now(timezone.utc).timestamp() - ts
        if diff < 60:
            return f"{int(diff)} 秒前"
        elif diff < 3600:
            return f"{int(diff / 60)} 分钟前"
        elif diff < 86400:
            return f"{int(diff / 3600)} 小时前"
        else:
            return f"{int(diff / 86400)} 天前"

    @staticmethod
    def _status_icon(status: str) -> str:
        return {
            "running": "🟢",
            "waiting_input": "🟡",
            "queued": "🔵",
            "succeeded": "✅",
            "failed": "🔴",
            "cancelled": "⚪",
        }.get(status, "❓")

    @staticmethod
    def _status_label(status: str) -> str:
        return {
            "queued": "排队中",
            "running": "执行中",
            "waiting_input": "等待回复",
            "succeeded": "成功",
            "failed": "失败",
            "cancelled": "已取消",
        }.get(status, status)
