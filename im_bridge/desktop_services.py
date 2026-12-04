"""Owned local helpers and startup checks for a native CyberSAM session."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import selectors
import signal
import subprocess
import threading
import time
from pathlib import Path


class StartupError(RuntimeError):
    """An actionable diagnostic safe to display on the desktop."""


def group_children(leader):
    try:
        table = subprocess.check_output(["ps", "-axo", "pid=,pgid=,uid=,stat=,lstart="],
                                        text=True, timeout=2, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return {}
    members = {}
    for line in table.splitlines():
        row = line.split(None, 4)
        if len(row) == 5 and row[1] == str(leader) and row[2] == str(os.getuid()) and "Z" not in row[3]:
            if int(row[0]) != leader:
                members[int(row[0])] = row[4]
    return members


def signal_owned_group(child, signum):
    try:
        os.killpg(child.pid, signum)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin can report EPERM for a disappearing group. The direct child
        # remains identifiable through Popen until wait() reaps it.
        child.send_signal(signum)


class LocalService:
    """The child signals readiness on its own private pipe after initialization."""

    def __init__(self, spec, base, log_dir, memory_receipts=None):
        if not isinstance(spec, dict):
            raise StartupError("desktop.local_services 的每一项都需要填写 name 和 command。")
        self.name = spec.get("name")
        self.command = spec.get("command")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 80:
            raise StartupError("本地桥接服务需要 1 到 80 字的名称。")
        if not isinstance(self.command, list) or not self.command or not all(
                isinstance(arg, str) and arg and "\0" not in arg for arg in self.command):
            raise StartupError(f"{self.name} 的 command 需要填写可执行文件和参数列表。")
        cwd = spec.get("cwd", ".")
        if not isinstance(cwd, str) or not cwd:
            raise StartupError(f"{self.name} 的 cwd 需要填写工作目录。")
        self.cwd = base / cwd
        flag = spec.get("when_file_exists")
        if flag is not None and (not isinstance(flag, str) or not flag):
            raise StartupError(f"{self.name} 的 when_file_exists 需要填写文件路径。")
        self.enabled = flag is None or (base / flag).is_file()
        self.log_dir = log_dir
        self.memory_receipts = memory_receipts
        self.process = None

    def alive(self):
        child = self.process
        return child is not None and child.poll() is None

    def start(self, cancel):
        if self.alive():
            return
        if not self.cwd.is_dir():
            raise StartupError("工作目录不存在，请检查 cwd。")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        read_fd, write_fd = os.pipe()
        try:
            env = os.environ.copy()
            env.pop("HARNESS_DESKTOP_TOKEN", None)
            env.pop("HARNESS_DESKTOP_PARENT", None)
            env.pop("CYBERSAM_MEMORY_RECEIPTS", None)
            if self.memory_receipts and any(self.command[i:i+3]==["-m","knowledge_hub.task_memory","serve"]
                                            for i in range(len(self.command))):
                env["CYBERSAM_MEMORY_RECEIPTS"] = str(self.memory_receipts)
            env["CYBERSAM_READY_FD"] = str(write_fd)
            with (self.log_dir / "desktop-services.log").open("ab") as log:
                self.process = subprocess.Popen(self.command, cwd=self.cwd, env=env,
                                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                                pass_fds=(write_fd,), start_new_session=True)
        except BaseException:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        try:
            reply = bytearray()
            deadline = time.monotonic() + 12
            with selectors.DefaultSelector() as selector:
                selector.register(read_fd, selectors.EVENT_READ)
                while not cancel.is_set() and time.monotonic() < deadline:
                    if not selector.select(0.15):
                        continue
                    block = os.read(read_fd, 4096)
                    reply.extend(block)
                    if b"\n" in reply or not block or len(reply) >= 4096:
                        break
            if cancel.is_set():
                raise StartupError("启动已取消。")
            try:
                report = json.loads(reply) if reply else {}
            except (ValueError, UnicodeError):
                report = {}
            if isinstance(report, dict) and report.get("ready") is True and self.alive():
                return
            if isinstance(report, dict) and isinstance(report.get("error"), str):
                raise StartupError(report["error"][:400])
            code = self.process.poll()
            reason = f"启动进程已退出（退出码 {code}）" if code is not None else "未收到就绪确认"
            raise StartupError(f"{reason}，请查看 logs/desktop-services.log。")
        except BaseException:
            self.stop()
            raise
        finally:
            os.close(read_fd)

    def stop(self):
        child = self.process
        if child is None or child.poll() is not None:
            return
        descendants = group_children(child.pid)
        deadline = time.monotonic() + 4
        signal_owned_group(child, signal.SIGTERM)
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            signal_owned_group(child, signal.SIGKILL)
            child.wait(timeout=3)
        while descendants:
            live = group_children(child.pid)
            descendants = {pid: birth for pid, birth in descendants.items() if live.get(pid) == birth}
            if time.monotonic() >= deadline:
                for pid in descendants:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                break
            if descendants:
                time.sleep(.1)
        self.process = None


class DesktopServices:
    def __init__(self, config, config_path, workspace):
        specs = config.local_services
        if not isinstance(specs, list):
            raise StartupError("desktop.local_services 需要填写服务列表。")
        base = Path(config_path).resolve().parent
        receipts = Path(config.session.db_path).resolve().with_name("desktop.sqlite3")
        helpers = (LocalService(spec, base, Path(workspace) / "logs", receipts) for spec in specs)
        self.helpers = [service for service in helpers if service.enabled]
        self.token_env = config.service_token_env
        if not isinstance(self.token_env, str) or (self.token_env and
                (not re.fullmatch(r"[A-Z][A-Z0-9_]*_TOKEN", self.token_env) or self.token_env == "HARNESS_DESKTOP_TOKEN")):
            raise StartupError("desktop.service_token_env 需要填写独立的桥接令牌环境变量名（以 _TOKEN 结尾）。")
        self.original_token = None
        self.issued_token = False
        self.checks = {}
        self.rows = {}
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.thread = None
        for index, service in enumerate(self.helpers):
            self.add(f"local-{index}", service.name, service.start, service.alive)

    def add(self, key, name, start, alive):
        if any(row["name"] == name for row in self.rows.values()):
            raise StartupError(f"服务名称重复：{name}。")
        self.checks[key] = (start, alive)
        self.rows[key] = dict(id=key, name=name, state="pending", detail="")

    def open(self):
        if self.token_env:
            self.original_token = os.environ.get(self.token_env)
            os.environ[self.token_env] = secrets.token_urlsafe(32)
            self.issued_token = True
        self.schedule()

    def schedule(self, only=None):
        with self.lock:
            if self.cancel.is_set():
                return
            self.snapshot()
            for key, row in self.rows.items():
                if row["state"] == "failed" and (only is None or key == only):
                    self.mark(key, "pending")
            if self.thread is None and any(row["state"] == "pending" for row in self.rows.values()):
                self.thread = threading.Thread(target=self._start, daemon=True)
                self.thread.start()

    def mark(self, key, state, detail=""):
        with self.lock:
            if key in self.rows:
                self.rows[key].update(state=state, detail=detail)

    def recheck(self, key):
        with self.lock:
            self.mark(key, "pending")
            self.schedule(only=key)

    def _start(self):
        while True:
            with self.lock:
                key = next((k for k, row in self.rows.items() if row["state"] == "pending"), None)
                if key is None or self.cancel.is_set():
                    self.thread = None
                    return
                self.mark(key, "starting")
            try:
                detail = self.checks[key][0](self.cancel)
                state = "ready"
            except Exception as error:
                state = "failed"
                if isinstance(error, StartupError):
                    detail = str(error)
                elif isinstance(error, FileNotFoundError):
                    detail = "找不到启动程序或配置文件，请检查路径。"
                elif isinstance(error, PermissionError):
                    detail = "启动程序或工作目录缺少访问权限。"
                else:
                    detail = f"启动检查失败（{type(error).__name__}），请查看 logs/desktop-control.log。"
            with self.lock:
                # A newer credential may have queued a fresh check on this same worker.
                if self.rows[key]["state"] == "starting":
                    self.mark(key, state, detail or "")
                    if state == "failed":
                        logging.getLogger(__name__).error("%s: %s", self.rows[key]["name"], detail)

    def snapshot(self):
        with self.lock:
            for key, row in self.rows.items():
                if row["state"] == "ready" and not self.checks[key][1]():
                    self.mark(key, "failed", "服务进程已退出，可重试启动。")
            return [row.copy() for row in self.rows.values()]

    def cancel_startup(self):
        with self.lock:
            self.cancel.set()
            thread = self.thread
        if thread:
            thread.join()

    def close(self):
        failures = []
        for service in reversed(self.helpers):
            try:
                service.stop()
            except (OSError, subprocess.SubprocessError) as error:
                failures.append(f"{service.name}（{type(error).__name__}）")
        if self.issued_token:
            if self.original_token is None:
                os.environ.pop(self.token_env, None)
            else:
                os.environ[self.token_env] = self.original_token
        if failures:
            raise StartupError("以下服务未能完成退出：" + "、".join(failures))
