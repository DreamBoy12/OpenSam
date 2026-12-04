"""State owned by the legacy HTTP control panel."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading

import yaml


class LegacyControl:
    def __init__(self, config):
        self.config = config
        self.workspace = Path(__file__).resolve().parent.parent
        self.config_path = config.source_path or self.workspace / "config.yaml"
        self.process = None
        self.lock = threading.RLock()

    def status(self):
        with self.lock:
            running = self.process is not None and self.process.poll() is None
            return {"running": running, "pid": self.process.pid if running else None}

    def start(self):
        with self.lock:
            if self.status()["running"]:
                return {"success": False, "message": "IM Bridge is already running", "pid": self.process.pid}
            try:
                self.process = subprocess.Popen(
                    [sys.executable, "-m", "im_bridge", "--config", str(self.config_path),
                     "--dingtalk-only", "--no-api"], cwd=self.workspace,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                code = self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                return {"success": True, "message": "IM Bridge started", "pid": self.process.pid}
            except OSError:
                return {"success": False, "message": "IM Bridge could not start"}
            return {"success": False, "message": f"IM Bridge exited ({code})"}

    def stop(self):
        with self.lock:
            if not self.status()["running"]:
                return {"success": False, "message": "IM Bridge is not running"}
            try:
                self.process.terminate()
                try:
                    self.process.wait(timeout=70)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                return {"success": False, "message": "IM Bridge stop could not be confirmed"}
            self.process = None
            return {"success": True, "message": "IM Bridge stopped"}

    def set_self_reply(self, value):
        with self.lock:
            path = Path(self.config_path)
            try:
                old = path.read_text(encoding="utf-8")
                new = _edit_self_reply(old, value)
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                    temporary = Path(output.name)
                try:
                    with temporary.open("wb") as output:
                        output.write(new.encode("utf-8"))
                        output.flush()
                        os.fsync(output.fileno())
                    temporary.chmod(stat.S_IMODE(path.stat().st_mode))
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            except (OSError, ValueError, yaml.YAMLError):
                return {"success": False, "message": "无法更新当前配置中的 dingtalk.allow_self_messages"}
            self.config.dingtalk.allow_self_messages = value
            return {"success": True, "allow_self_messages": value, "message": "已更新，重启 IM Bridge 后生效"}


def _edit_self_reply(text, value):
    """Change only the DingTalk flag, retaining comments, formatting and other sections."""
    data = yaml.safe_load(text)
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode) or not isinstance(data.get("dingtalk", {}), dict):
        raise ValueError("invalid config")
    sections = [v for k, v in root.value if k.value == "dingtalk"]
    flag = "true" if value else "false"
    if not sections:
        edited = text.rstrip() + f"\ndingtalk:\n  allow_self_messages: {flag}\n"
    else:
        if len(sections) != 1 or not isinstance(sections[0], yaml.MappingNode):
            raise ValueError("ambiguous dingtalk section")
        section = sections[0]
        flags = [v for k, v in section.value if k.value == "allow_self_messages"]
        if flags:
            if len(flags) != 1 or not isinstance(flags[0], yaml.ScalarNode):
                raise ValueError("ambiguous flag")
            edited = text[:flags[0].start_mark.index] + flag + text[flags[0].end_mark.index:]
        elif section.flow_style:
            at = section.start_mark.index + 1
            separator = ", " if section.value else ""
            edited = text[:at] + f"allow_self_messages: {flag}{separator}" + text[at:]
        else:
            at = section.start_mark.index
            indent = " " * section.start_mark.column
            edited = text[:at] + f"allow_self_messages: {flag}\n" + indent + text[at:]
    expected = {**data, "dingtalk": {**data.get("dingtalk", {}), "allow_self_messages": value}}
    if yaml.safe_load(edited) != expected:
        raise ValueError("config edit would affect other settings")
    return edited
