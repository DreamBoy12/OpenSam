"""Lifecycle and authenticated desktop proxy for an opted-in knowledge workspace."""
import json
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from .desktop_services import StartupError


class DocumentWatchBridge:
    def __init__(self, config):
        self.root = Path(config.document_watch_root).expanduser()
        self.hub = self.root / 'apps/knowledge-hub'
        self.recipient = config.document_watch_recipient
        self.profile = config.feishu.profile
        self.python = config.document_watch_python or sys.executable
        self.worker = None
        self.lock = threading.Lock()
        self.last_start = 0
        self.closing = False

    def available(self):
        return (self.root.is_absolute() and (self.hub / 'knowledge_hub/document_watch.py').is_file()
                and Path(self.python).is_absolute() and os.access(self.python, os.X_OK))

    def env(self):
        values = os.environ.copy()
        values.pop('HARNESS_DESKTOP_TOKEN', None)
        values.pop('HARNESS_DESKTOP_PARENT', None)
        if self.recipient:
            values['DOCUMENT_WATCH_RECIPIENT'] = self.recipient
        if self.profile:
            values['DOCUMENT_WATCH_LARK_PROFILE'] = self.profile
        if sys.platform == 'darwin':
            values.setdefault('KH_LARK_CLI', shutil_lark())
        return values

    def command(self, action):
        return [self.python, '-m', 'knowledge_hub.document_watch', '--root', str(self.root), action]

    def start(self):
        with self.lock:
            if self.closing or not self.available() or (self.worker and self.worker.poll() is None):
                return
            if self.worker_running():
                return
            if time.monotonic() - self.last_start < 5:
                return
            self.last_start = time.monotonic()
            try:
                self.worker = subprocess.Popen(self.command('serve'), cwd=self.hub, env=self.env(),
                                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                self.worker = None

    def worker_running(self):
        try:
            with (self.root / 'runtime/knowledge-hub/document-watch.worker.lock').open('r') as source:
                fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            pass
        return False

    def alive(self):
        return self.worker is not None and self.worker.poll() is None

    def start_checked(self, cancel):
        if not self.available():
            raise StartupError("文档监听工作区或 Python 无效，请检查 document_watch 配置。")
        if not self.alive() and self.worker_running():
            raise StartupError("已有文档监听进程占用工作区，请在原入口退出后重试。")
        self.start()
        deadline = time.monotonic() + 6
        while self.alive() and not cancel.is_set() and time.monotonic() < deadline:
            if self.worker_running():
                return
            cancel.wait(0.1)
        raise StartupError("文档监听进程未取得工作区锁，请检查目录与数据库权限。")

    def stop(self):
        with self.lock:
            self.closing = True
            worker = self.worker
        if worker and worker.poll() is None:
            worker.terminate()
            try:
                worker.wait(5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(worker.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                worker.wait(3)

    def call(self, action, payload=None):
        if not self.available():
            raise HTTPException(409, '请在本机配置有效的文档监听工作区。')
        self.start()
        try:
            proc = subprocess.run(self.command(action), cwd=self.hub, env=self.env(),
                                  input=json.dumps(payload) if payload is not None else None,
                                  capture_output=True, text=True, timeout=90 if action == 'baseline' else 12)
            response = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise HTTPException(503, '文档监听工作进程未能返回状态。') from None
        if response.get('ok') is not True:
            raise HTTPException(409, response.get('error') or '文档监听操作未完成。')
        result = response['data']
        result['worker_running'] = self.worker_running()
        return result


def shutil_lark():
    import shutil
    return shutil.which('lark-cli') or str(Path.home() / '.local/bin/lark-cli')


def mount_document_watch(app, watcher):
    @app.get('/document-watch')
    async def state():
        return await run_in_threadpool(watcher.call, 'state')

    @app.put('/document-watch')
    async def settings(request: Request):
        return await run_in_threadpool(watcher.call, 'settings', await request_body(request))

    @app.post('/document-watch/baseline')
    async def baseline():
        return await run_in_threadpool(watcher.call, 'baseline')

    @app.post('/document-watch/check')
    async def check(request: Request):
        return await run_in_threadpool(watcher.call, 'request', await request_body(request))


async def request_body(request):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise HTTPException(413, '文档监听请求过大。')
        raw.extend(chunk)
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('object required')
        return value
    except ValueError:
        raise HTTPException(422, '文档监听请求格式无效。') from None
