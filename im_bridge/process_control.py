"""Project-scoped receiver discovery and OS-released singleton lock (macOS/Linux)."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess


def current_feishu_bus(command):
    if not command:
        return {}
    try:
        output = subprocess.check_output([*command, "event", "status", "--current", "--json"],
                                         stderr=subprocess.DEVNULL, timeout=3)
        buses = json.loads(output).get("apps", [])
        if len(buses) == 1 and buses[0].get("running"):
            return buses[0]
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return {}


def owned_feishu_bus(command, receiver_pid):
    """A dedicated event bus can detach from the subscriber's process group."""
    bus = current_feishu_bus(command)
    try:
        pid = int(bus["pid"])
        parent = int(subprocess.check_output(["ps", "-p", str(pid), "-o", "ppid="],
                                             stderr=subprocess.DEVNULL, timeout=2))
        if (parent in {row.get("pid") for row in bus["consumers"]}
                and os.getpgid(parent) == receiver_pid):
            return bus["app_id"], pid
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        pass
    return None


def release_feishu_bus(command, identity):
    if not identity:
        return
    bus = current_feishu_bus(command)
    # The CLI omits both fields when their counts reach zero.
    if (bus.get("app_id"), bus.get("pid")) != identity or bus.get("active_consumers", 0) or bus.get("consumers"):
        return
    try:
        # The CLI rechecks active consumers at stop time, including new subscribers.
        subprocess.run([*command, "event", "stop", "--app-id", identity[0], "--json"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6)
    except (OSError, subprocess.SubprocessError):
        pass  # The event bus also exits when its idle timeout expires.


def _cwd(pid):
    if Path(f"/proc/{pid}/cwd").exists():
        return str(Path(f"/proc/{pid}/cwd").resolve())
    result = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                            capture_output=True, text=True, timeout=3)
    return next((s[1:] for s in result.stdout.splitlines() if s.startswith("n")), "")


def discover_receivers(workspace, exclude=()):
    """Only Python's exact im_bridge module, same user and cwd; no shell matches."""
    root = str(Path(workspace).resolve())
    result = subprocess.run(["ps", "-ww", "-axo", "pid=,uid=,lstart=,comm=,args="],
                            capture_output=True, text=True, check=True, timeout=5)
    found = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 7)
        if len(parts) < 8:
            continue
        try:
            pid, uid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if uid != os.getuid() or pid == os.getpid() or pid in exclude:
            continue
        # comm may contain spaces. Require the executable portion before -m to
        # contain Python, and reject known shells via the comm column prefix.
        rest = parts[7]
        if not re.search(r"(?:^|/)python(?:[0-9.]*)?(?:\s|$)", rest, re.I):
            continue
        if re.search(r"(?:^|/)(?:zsh|bash|sh)\s", rest):
            continue
        match = re.search(r"\s-m\s+im_bridge(?=\s|$)(.*)$", rest)
        if not match or "--api-only" in match.group(1).split():
            continue
        executable = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=3).stdout.strip()
        if not re.fullmatch(r"python[0-9.]*", Path(executable).name, flags=re.I):
            continue
        command = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=3).stdout.strip()
        option = re.search(r"\s(-\S.*)", command)
        if not option or not re.fullmatch(r"python[0-9.]*", Path(command[:option.start()].strip()).name, flags=re.I):
            continue
        invocation = re.match(r"(?:(?:-u|-B|-P|-I|-E|-s)\s+)*-m\s+im_bridge(?=\s|$)(.*)$", option.group(1))
        if not invocation or "--api-only" in invocation.group(1).split():
            continue
        if _cwd(pid) != root:
            continue
        started = " ".join(parts[2:7])
        fingerprint = hashlib.sha256((str(pid) + started + rest).encode()).hexdigest()
        flags = match.group(1)
        mode = "钉钉" if "--dingtalk-only" in flags else "飞书" if "--feishu-only" in flags else "全部平台"
        found.append(dict(pid=pid, started=started, fingerprint=fingerprint, mode=mode))
    return found


def stop_verified(workspace, expected):
    current = {p["pid"]: p for p in discover_receivers(workspace)}
    for item in expected:
        live = current.get(item["pid"])
        if live is None:
            continue
        if live["fingerprint"] != item["fingerprint"]:
            raise ValueError("进程身份已改变，请刷新服务状态后重试。")
        # Revalidate immediately before signalling. Never kill a process group
        # owned by an external terminal or force-kill an unresponsive receiver.
        fresh = next((p for p in discover_receivers(workspace) if p["pid"] == item["pid"]), None)
        if fresh != live:
            raise ValueError("进程状态已改变，请刷新后重试。")
        try:
            os.kill(item["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


class ReceiverLock:
    def __init__(self, workspace):
        folder = Path(workspace) / "data"
        folder.mkdir(parents=True, exist_ok=True)
        self.file = (folder / "bridge.receiver.lock").open("a+")
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.file.close()
            raise RuntimeError("本项目已有 IM 接收进程，请先停止已有服务。") from None

    def close(self):
        self.file.close()
