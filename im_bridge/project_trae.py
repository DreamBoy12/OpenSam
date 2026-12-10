"""Private TRAE desktop turns in the operator-selected project. Also runs inside project hooks."""

import fcntl
import json
import os
import plistlib
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

MARKER = "[opensam-project] "
TICKET = re.compile(r"[0-9a-f]{32}")
THREAD = re.compile(r"[A-Za-z0-9_-]{1,128}")
HOOKS = ("SessionStart", "UserPromptSubmit", "Stop")


class NotStarted(Exception):
    """No project task content has been delivered to TRAE."""


def write_json(path, data):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", delete=False, encoding="utf-8"
    ) as out:
        temporary = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path):
    if path.is_symlink() or not path.is_file():
        return None
    with path.open(encoding="utf-8") as source:
        return json.loads(source.read(160_001))


def directories(root):
    settings = root / ".trae"
    inbox = settings / ".opensam-project"
    if settings.is_symlink() or inbox.is_symlink() or root.resolve(strict=True) != root:
        raise ValueError("项目 Hook 目录已变更。")
    return settings, inbox


def hook_command(root):
    return shlex.join(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "hook", str(root)]
    )


def registered_inbox(root):
    settings, inbox = directories(root)
    config = read_json(settings / "hooks.json") or {}
    command = hook_command(root)
    groups = config.get("hooks", {})
    if not inbox.is_dir() or not all(
        any(entry.get("type") == "command" and entry.get("command") == command
            for group in groups.get(event, []) for entry in group.get("hooks", []))
        for event in HOOKS
    ):
        raise NotStarted("项目的 OpenSam Hooks 尚未就绪，模型回传待检测。")
    return inbox


def prepare(root, *, wait=True):
    settings, inbox = directories(root)
    settings.mkdir(exist_ok=True)
    inbox.mkdir(mode=0o700, exist_ok=True)
    ignore = inbox / ".gitignore"
    if not ignore.exists():
        with ignore.open("x") as out:
            out.write("*\n")
    target = settings / "hooks.json"
    if target.is_symlink():
        raise ValueError("请检查项目的 TRAE Hook 配置文件。")
    command = hook_command(root)
    with (inbox / "settings.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = target.read_bytes() if target.exists() else None
        config = (
            json.loads(before) if before is not None else {"version": 1, "hooks": {}}
        )
        groups = config.setdefault("hooks", {})
        if not isinstance(groups, dict):
            raise ValueError("请检查项目的 TRAE Hook 配置格式。")
        changed = False
        for event in HOOKS:
            handlers = groups.setdefault(event, [])
            if not isinstance(handlers, list):
                raise ValueError("请检查项目的 TRAE Hook 事件配置。")
            # Replace only this app's earlier handler for this exact project after an upgrade or move.
            kept_groups = []
            for group in handlers:
                original = group.get("hooks", [])
                keep = []
                for entry in original:
                    try:
                        words = shlex.split(entry.get("command", ""))
                    except ValueError:
                        words = []
                    owned = (
                        entry.get("type") == "command"
                        and len(words) == 6
                        and words[1:3] == ["-I", "-B"]
                        and words[4:] == ["hook", str(root)]
                        and words[3].endswith(
                            (
                                "/im_bridge/project_trae.py",
                            )
                        )
                    )
                    if owned and entry["command"] != command:
                        changed = True
                    else:
                        keep.append(entry)
                if len(keep) != len(original):
                    if not keep:
                        continue
                    group["hooks"] = keep
                kept_groups.append(group)
            handlers[:] = kept_groups
            if not any(
                h.get("command") == command
                for group in handlers
                for h in group.get("hooks", [])
            ):
                handlers.append(
                    {"hooks": [{"type": "command", "command": command, "timeout": 12}]}
                )
                changed = True
        if changed:
            if (target.read_bytes() if target.exists() else None) != before:
                raise ValueError("TRAE Hook 配置刚被修改，请重试。")
            write_json(target, config)
    return inbox


def wait_file(path, seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        result = read_json(path)
        if result is not None:
            return result
        time.sleep(0.05)
    return None


def hook(root, event):
    kind = event.get("hook_event_name")
    native = event.get("session_id", "")
    if (
        kind not in HOOKS
        or not isinstance(native, str)
        or not THREAD.fullmatch(native)
        or not event.get("cwd")
        or Path(event["cwd"]).resolve() != root
    ):
        return {}
    _, inbox = directories(root)
    prompt = event.get("prompt", "")
    for job in inbox.glob("????????????????????????????????"):
        if job.is_symlink() or not job.is_dir() or not TICKET.fullmatch(job.name):
            continue
        meta = read_json(job / "request")
        if not meta or meta["expires"] < time.time():
            continue
        if (
            kind == "SessionStart"
            and event.get("source") == "startup"
            and not meta["native"]
        ):
            write_json(job / ("new-" + native), True)
        elif kind == "UserPromptSubmit":
            fresh = job / ("new-" + native)
            if prompt != MARKER + job.name:
                fresh.unlink(missing_ok=True)
                continue
            if meta["native"] != native and (
                meta["native"] or read_json(fresh) is not True
            ):
                return {
                    "decision": "block",
                    "reason": "TRAE 会话与本次项目派单不匹配。",
                }
            fresh.unlink(missing_ok=True)
            # A hard link publishes the complete claim once, even when two hooks
            # race after the GUI submits its opaque ticket.
            proposal = job / ("claim-" + uuid4().hex)
            write_json(proposal, native)
            try:
                os.link(proposal, job / "claim")
            except FileExistsError:
                return {"decision": "block", "reason": "这条项目任务已接收。"}
            finally:
                proposal.unlink(missing_ok=True)
            payload = wait_file(job / "context", 8)
            if not payload:
                return {
                    "decision": "block",
                    "reason": "这条项目任务已结束，请重新派单。",
                }
            return {
                "hookSpecificOutput": {
                    "hookEventName": kind,
                    "additionalContext": payload,
                }
            }
        elif (
            kind == "Stop"
            and not event.get("stop_hook_active")
            and not event.get("loop_count", 0)
            and read_json(job / "claim") == native
            and (job / "context").is_file()
        ):
            answer = event.get("last_assistant_message", "")
            if isinstance(answer, str) and answer.strip():
                write_json(
                    job / "reply", {"thread_id": native, "reply": answer[:12000]}
                )
            return {}
    if (
        kind == "UserPromptSubmit"
        and isinstance(prompt, str)
        and prompt.startswith(MARKER)
    ):
        return {"decision": "block", "reason": "当前项目没有对应的 OpenSam 工单。"}
    return {}


def client_cli(application):
    directory = application / "Contents/Resources/app/bin"
    for name in ("trae-cn", "trae"):
        command = directory / name
        if command.is_file() and os.access(command, os.X_OK):
            return command
    return directory / "trae-cn"


def open_project_window(application, root, directory):
    cli = client_cli(application)
    flags = ["--user-data-dir", directory] if directory else []
    opts = dict(check=True, capture_output=True, timeout=8)
    if flags:
        subprocess.run([cli, *flags, str(root)], **opts)
    else:
        subprocess.run(["/usr/bin/open", "-g", "-a", str(application), str(root)], **opts)
    if cli.is_file():
        help_text = subprocess.run([cli, "--help"], capture_output=True, timeout=8, text=True)
        if re.search(r"--mode\s+<ide\s*\|\s*agent>", help_text.stdout):
            # A folder-open event can select the IDE even when Agent is available.
            subprocess.run([cli, *flags, "--mode", "agent"], **opts)


def run(store, root, prompt, helper, native, *, application, receipts, directory="", probe=False):

    try:
        inbox = registered_inbox(root) if probe else prepare(root)
    except (OSError, ValueError, TypeError, AttributeError):
        raise NotStarted(
            "无法设置所选项目的 TRAE Hook，请检查文件夹及 .trae/hooks.json。"
        ) from None
    with store.connect() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS sam_trae_project_threads(native TEXT PRIMARY KEY, path TEXT NOT NULL, first_job TEXT NOT NULL)"
        )
        first = db.execute(
            "SELECT first_job FROM sam_trae_project_threads WHERE native=? AND path=?",
            (native, str(root)),
        ).fetchone()
    if native and not first:
        raise NotStarted("TRAE 的项目会话绑定已失效，请新建对话。")
    receipts.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        bundle_id = plistlib.loads((application / "Contents/Info.plist").read_bytes())[
            "CFBundleIdentifier"
        ]
    except (OSError, KeyError, ValueError):
        raise NotStarted("请在配置引导中选择已安装的 TRAE 客户端。") from None
    with (receipts / ".workspace-dispatch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NotStarted("TRAE 正在处理另一条项目任务，请稍后重试。") from None
        job = inbox / uuid4().hex
        job.mkdir(mode=0o700)
        receipt = receipts / (job.name + ".txt")
        try:
            write_json(
                job / "request", {"expires": time.time() + 109, "native": native or ""}
            )
            action = (
                ["--continue", job.name, first[0]] if native else ["--submit", job.name]
            )
            try:
                open_project_window(application, root, directory)
                subprocess.run(
                    [
                        "/usr/bin/open",
                        "-gj",
                        "-n",
                        "-a",
                        str(helper),
                        "--args",
                        *action,
                        "--target",
                        bundle_id,
                        "--receipts",
                        str(receipts),
                        *(["--probe-active", str(job / "request")] if probe else []),
                        "--project",
                        root.name,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=8,
                )
            except (OSError, subprocess.SubprocessError):
                raise NotStarted("TRAE 个人版或桌面桥接器未能启动。") from None
            until = time.monotonic() + 22
            while time.monotonic() < until:
                claim = read_json(job / "claim")
                if claim:
                    break
                if receipt.is_file() and not receipt.is_symlink():
                    status = receipt.read_text()[:300]
                    if status != "sent":
                        raise NotStarted(status)
                time.sleep(0.08)
            else:
                raise NotStarted(
                    "TRAE 尚未从选定目录接单。请在 TRAE Agent 窗口添加这个项目并启用项目 Hooks。"
                )
            if (
                not isinstance(claim, str)
                or not THREAD.fullmatch(claim)
                or native
                and claim != native
            ):
                raise NotStarted("TRAE 返回了其他原生会话。")
            write_json(job / "context", prompt)
            result = wait_file(job / "reply", 76)
            if (
                not result
                or result.get("thread_id") != claim
                or not result.get("reply")
            ):
                raise TimeoutError("TRAE 已接收任务，尚未确认结果。")
            with store.connect() as db:
                db.execute(
                    "INSERT OR IGNORE INTO sam_trae_project_threads VALUES(?,?,?)",
                    (claim, str(root), job.name),
                )
            return result
        finally:
            receipt.unlink(missing_ok=True)
            shutil.rmtree(job)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "hook":
    try:
        reply = hook(Path(sys.argv[2]), json.loads(sys.stdin.read(160_001)))
    except (OSError, KeyError, ValueError, TypeError):
        reply = {}
    print(json.dumps(reply, ensure_ascii=False))
