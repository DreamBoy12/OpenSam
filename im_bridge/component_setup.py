"""Desktop-only setup of the four supported agents. Agent definitions remain shared with IM."""
import hashlib
import os
import shlex
import shutil
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .deepseek_credentials import LoopError, MacKeychain, validate_key
from .deepseek_provider import ENDPOINT, FLASH, PRO
from .entry_permissions import slot_agents
from .native_clients import APPS


def api_url(value):
    parts = urlsplit(value)
    if (not parts.hostname or parts.username is not None or parts.password is not None or parts.port == 0
            or parts.query or parts.fragment or not parts.path.strip("/") or any(c.isspace() for c in value)
            or not (parts.scheme == "https" or parts.scheme == "http" and parts.hostname in {"localhost","127.0.0.1","::1"})):
        raise ValueError("请输入完整的 HTTPS 请求地址。本机接口也可使用 HTTP。")
    return value


def key_store(store, slot, url):
    account = hashlib.sha256((str(store.path.resolve()) + "\0" + url).encode()).hexdigest()
    vault = MacKeychain(account)
    vault.service = "local.opensam.desktop." + slot
    return vault


class SamConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(default=0, ge=0)
    enabled: bool = True
    url: str = Field(default=ENDPOINT, max_length=512)
    profile: str = Field(default=FLASH, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")
    model: str = Field(default=PRO, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")


def sam_connection(store, db=None):
    if db is None:
        with store.connect() as conn:
            return sam_connection(store, conn)
    row = db.execute("SELECT body FROM opensam_sam_connection WHERE id=1").fetchone()
    return SamConnection.model_validate_json(row[0]) if row else SamConnection()


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0)
    enabled: bool = True
    native: bool = False
    program: str = Field(default="", max_length=4096)
    directory: str = Field(default="", max_length=4096)
    profile: str = Field(default="", max_length=160)
    model: str = Field(default="", max_length=160)
    url: str = Field(default="", max_length=512)
    key: str = Field(default="", max_length=512, repr=False)


def mount_setup(app, routes, services=None):
    store = routes.store

    def component(slot):
        settings = routes.settings()
        if slot == "sam":
            if not routes.loop:
                raise HTTPException(409, "请在本机配置启用 SAM 接待后重新连接。")
            return {**Edit(revision=0).model_dump(), **sam_connection(store).model_dump()}
        if slot not in {"codex", *APPS}:
            raise HTTPException(404, "找不到此组件。")
        for target, _, _, _, item in slot_agents(settings):
            if target == slot:
                row = Edit(revision=settings.revision, enabled=bool(item and item.enabled), native=slot in APPS).model_dump()
                if item:
                    row.update(native=bool(item.native), program=item.program, directory=item.directory,
                               profile=item.profile, url=item.url, model=item.model)
                return row
        raise HTTPException(404, "找不到此组件。")

    def save(slot, value):
        if slot == "sam":
            if not routes.loop:
                raise HTTPException(409, "SAM 接待尚未启用。")
            current = SamConnection(revision=value.revision, enabled=value.enabled, url=api_url(value.url), profile=value.profile, model=value.model)
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if current.revision != sam_connection(store, db).revision:
                    raise HTTPException(409, "设置已更新，请重新载入。")
                if value.key:
                    routes.loop.provider.save_key(value.key, endpoint=current.url)
                current.revision += 1
                db.execute("INSERT OR REPLACE INTO opensam_sam_connection VALUES(1,?)", (current.model_dump_json(),))
            if services:
                services.mark("loop", "unchecked" if current.enabled else "stopped",
                              "配置已保存，等待检测。" if current.enabled else "已在配置引导停用。")
        else:
            from .desktop_agents import DesktopAgent
            settings = routes.settings()
            if value.revision != settings.revision:
                raise HTTPException(409, "设置已更新，请重新载入。")
            match = next((row for row in slot_agents(settings) if row[0] == slot), None)
            if not match or slot not in {"codex", *APPS}:
                raise HTTPException(404, "找不到此组件。")
            _, name, alias, kind, old = match
            item = old or DesktopAgent(id=slot, name=name, alias=alias, kind=kind)
            native = slot if slot in APPS and value.native else ""
            fields = dict(native=native, program=value.program, directory=value.directory, profile=value.profile,
                          enabled=value.enabled, url="" if native or kind == "codex" else value.url,
                          model="" if native else value.model)
            if old and old.url != fields["url"]:
                fields.update(key_env="", saved_key=False)
            if value.key and (native or kind != "http"):
                raise ValueError("只有 HTTP 接口支持 API Key。")
            if value.key:
                fields.update(key_env="", saved_key=True)
            item = DesktopAgent.model_validate({**item.model_dump(), **fields})
            settings.agents = [item if a.id == item.id else a for a in settings.agents] if old else [*settings.agents,item]
            if not item.enabled and settings.default_id == item.id:
                other = next((a for a in settings.agents if a.enabled), None)
                if not other:
                    raise ValueError("请先启用一个其他默认回复者。")
                settings.default_id = other.id
            routes.save(settings, credential=(item, validate_key(value.key)) if value.key else None)
        return component(slot)

    @app.get("/component-setup/{slot}")
    def read(slot: str):
        return component(slot)

    @app.put("/component-setup/{slot}")
    async def write(slot: str, request: Request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 16384:
                raise HTTPException(413, "配置输入过长。")
            data.extend(chunk)
        try:
            value = Edit.model_validate_json(data)
            result = await run_in_threadpool(save, slot, value)
        except LoopError as error:
            raise HTTPException(409, str(error)) from None
        except (ValueError, OSError):
            raise HTTPException(422, "请核对接口地址、模型 ID、程序路径及凭据格式。") from None
        return JSONResponse(result, headers={"Cache-Control":"no-store"})

    @app.get("/component-setup/{slot}/availability")
    def availability(slot: str):
        from .native_clients import application
        value = component(slot)
        if slot == "sam":
            return {"message": "已加载内置 SAM" if value["enabled"] else "已停用", "login": ""}
        match = next((row for row in slot_agents(routes.settings()) if row[0] == slot), None)
        item = match[-1] if match else None
        if slot == "codex":
            driver = routes.codex_driver(item) if item else routes.config.codex
            command = shutil.which(driver.cli_command)
            home = driver.cli_env.get("CODEX_HOME") or os.environ.get("CODEX_HOME", "")
            login = (["env", "CODEX_HOME=" + home] if home else []) + [command or driver.cli_command, "login"]
            return {"message": "已找到 Codex CLI" if command else "尚未找到 Codex CLI", "login": shlex.join(login)}
        if not value["native"]:
            return {"message": "使用兼容 HTTP 接口", "login": ""}
        from .desktop_agents import DesktopAgent
        candidate = item or DesktopAgent(id=slot, name=slot, alias=slot, kind="http", native=slot)
        try:
            path = application(candidate)
            return {"message": "已找到 " + path.name, "login": ""}
        except LoopError as error:
            return {"message": str(error), "login": ""}

    def display_identity(slot, entry, form):
        from .component_identity import identity
        result = identity(routes, slot, entry, form)
        return {**result, "slot": slot, "model": form["model"],
                "reception": form["profile"] if slot == "sam" else ""}

    @app.get("/component-setup/{slot}/identity")
    def component_identity(slot: str, revision: int):
        form = component(slot)
        if revision != form["revision"]:
            raise HTTPException(409, "组件配置已更新，请重新载入。")
        entry = next((a for k, _, _, _, a in slot_agents(routes.settings()) if k == slot), None)
        result = display_identity(slot, entry, form)
        if revision != component(slot)["revision"]:
            raise HTTPException(409, "组件配置已更新，请重新载入。")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/desktop-agents/{agent_id}/identity")
    def agent_identity(agent_id: str, revision: int):
        settings = routes.settings()
        if settings.revision != revision:
            raise HTTPException(409, "Agent 配置已更新，请重新载入。")
        for slot, _, _, _, entry in slot_agents(settings):
            if entry and entry.id == agent_id:
                slot = "sam" if slot == "sam-loop" else slot
                form = component(slot)
                result = display_identity(slot, entry, form)
                if component(slot)["revision"] != form["revision"]:
                    raise HTTPException(409, "组件配置已更新，请重新载入。")
                break
        else:
            entry = next((a for a in settings.agents if a.id == agent_id and a.kind == "http"), None)
            if not entry:
                raise HTTPException(404, "找不到已保存的 Agent。")
            result = display_identity("", entry, {"model": entry.model})
        if routes.settings().revision != revision:
            raise HTTPException(409, "Agent 配置已更新，请重新载入。")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/component-setup/trae-personal/access")
    def trae_access():
        from .component_identity import trae_helper
        import subprocess
        try:
            reply = trae_helper("--check-access")
        except (LoopError, OSError, subprocess.SubprocessError):
            reply = ""
        if reply not in {"ready", "permission-required"}:
            raise HTTPException(503, "未收到当前助手的权限回执，请重试。")
        return {"granted": reply == "ready"}

    @app.post("/component-setup/{slot}/check")
    def check(slot: str):
        from .desktop_services import StartupError
        from .project_workspace import workspace_choice
        from .native_clients import execute_native
        from .codex_client import CodexClient
        from .http_agent_client import HTTPAgentClient
        component(slot)
        try:
            if slot == "sam":
                message = routes.loop.provider.check()
                if services:
                    services.mark("loop", "ready", message)
                return {"message": message}
            entry = next((a for k, _, _, _, a in slot_agents(routes.settings()) if k == slot), None)
            if not entry or (reason := routes.unavailable(entry)):
                raise LoopError(reason if entry else "请先保存并启用此组件。")
            prompt = "请只回复 OK。"
            if entry.native:
                result = execute_native(entry, store, workspace_choice(store, for_execution=True).path, prompt)
            elif entry.kind == "codex":
                result = CodexClient.comment_answer(routes.codex_driver(entry), prompt, entry.model)
            else:
                result = HTTPAgentClient(routes.http_config(entry)).execute(prompt)
            if not result.success or not result.text.strip():
                raise LoopError("未收到模型回复，请核对配置和登录状态。")
            return {"message":"已收到模型回复"}
        except (StartupError, LoopError) as error:
            if services and slot == "sam":
                services.mark("loop", "failed", str(error))
            raise HTTPException(409, str(error)) from None
