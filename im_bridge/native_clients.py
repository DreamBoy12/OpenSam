"""Run the two local desktop integrations using their existing login."""
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess

from . import project_trae
from .agent_base import AgentResult
from .deepseek_credentials import LoopError

DSH = "deepseek-harness"
TRAE = "trae-personal"
APPS = {DSH: "DeepSeek Harness.app", TRAE: "Trae CN.app"}
BUNDLES = {DSH: "com.deepseek.dsh", TRAE: "cn.trae.app"}


def application(item):
    name = APPS[item.native]
    candidates = [Path(item.program)] if item.program else [
        Path("/Applications") / name, Path.home() / "Applications" / name]
    for path in candidates:
        try:
            info = plistlib.loads((path / "Contents/Info.plist").read_bytes())
            if path.is_absolute() and info.get("CFBundleIdentifier") == BUNDLES[item.native]:
                return path
        except (OSError, ValueError):
            continue
    raise LoopError(f"请选择已安装的{name}。")


def helper_path():
    name = "Contents/Helpers/OpenSam TRAE Bridge.app"
    configured = os.environ.get("OPENSAM_TRAE_HELPER")
    candidates = [Path(configured)] if configured else [
        Path.home() / "Applications/OpenSam.app" / name,
        Path(__file__).resolve().parents[1] / "macos/dist/CyberSAM.app" / name]
    for helper in candidates:
        if (helper / "Contents/MacOS/OpenSamTRAEBridge").is_file():
            return helper
    raise LoopError("请使用包含 TRAE 桌面助手的 OpenSam App 启动服务。")


def execute_native(item, store, workspace, prompt, native_id=""):
    app = application(item)
    if not workspace and item.native == DSH:
        default = store.path.parent / "opensam-dsh-workspace"
        default.mkdir(mode=0o700, exist_ok=True)
        workspace = str(default)
    if not workspace:
        raise LoopError("请在设置中选择项目工作区，再向本机客户端派单。")
    root = Path(workspace)
    if item.native == TRAE:
        try:
            result = project_trae.run(store, root, prompt, helper_path(), native_id,
                application=app, directory=item.directory, receipts=store.path.parent / "opensam-trae-receipts")
        except project_trae.NotStarted as error:
            raise LoopError(str(error)) from None
        except TimeoutError:
            raise LoopError("TRAE 已接单，等待回复超时。请到原会话核对结果。") from None
        return AgentResult(True, text=result["reply"], native_session_id=result["thread_id"], task_completed=True)

    cli = app / "Contents/Resources/runtime/cli/bin/dsh"
    args = [str(cli), "--profile", item.profile or "headless", "--patch", str(Path(__file__).with_name("dsh-account.yml"))]
    if native_id:
        args.extend(["--session-id", native_id])
    args.extend(["--permission-mode", "read-only", "--approval-policy", "never", "--json", "-"])
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR", "USER") if k in os.environ}
    try:
        proc = subprocess.run(args, cwd=root, input=prompt, text=True, capture_output=True, timeout=115,
                              env={**env, "DSH_TELEMETRY_DISABLED": "1"})
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        final = next(event for event in reversed(events) if event.get("type") == "final")
        sid = final.get("sessionId", "")
        if (proc.returncode or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", sid) or native_id and sid != native_id
                or final.get("reason", {}).get("kind") != "completed" or not isinstance(final.get("text"), str)):
            raise ValueError
        return AgentResult(True, text=final["text"], native_session_id=sid, task_completed=True)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError, StopIteration):
        raise LoopError("DeepSeek Harness 未完成请求。请检查客户端登录、profile 和模型权限。") from None
