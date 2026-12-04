"""HTTP API server - allows Codex/Trae to send files and messages to IM contacts.

Run standalone:
    python -m im_bridge.api_server --config /path/to/config.yaml

Or use the integrated launcher:
    python -m im_bridge --api-only

Endpoints:
    GET  /api/health              - health check
    GET  /api/contacts            - list all configured contacts
    POST /api/send                - send text/file to a contact
    POST /api/send/batch          - send to multiple contacts
    GET  /                        - web control panel (HTML)
    GET  /api/status              - IM Bridge process status
    POST /api/bridge/start        - start IM Bridge
    POST /api/bridge/stop         - stop IM Bridge
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from fastapi.security import APIKeyHeader
from fastapi import APIRouter, Depends, FastAPI, HTTPException, UploadFile, File, Form, Query
from fastapi.responses import HTMLResponse
import uvicorn

from .api_guard import LegacyAPIGuard, MAX_BATCH_ITEMS, MAX_UPLOAD_BYTES
from .api_control import LegacyControl
from .config_loader import load_config, Config, validate_api_listener
from .sender import IMSender

logger = logging.getLogger(__name__)

app = FastAPI(
    title="SAM IM Bridge API",
    description="Send files and messages to DingTalk/Feishu contacts from your coding environment.",
    version="0.2.0",
)

_sender: IMSender | None = None
_config: Config | None = None
_session_registry = None
_control: LegacyControl | None = None
app.add_middleware(LegacyAPIGuard, config=lambda: _config)


secured = APIRouter(dependencies=[Depends(APIKeyHeader(name="X-API-Key", auto_error=False))])


def get_sender() -> IMSender:
    global _sender
    if _sender is None:
        raise RuntimeError("IMSender not initialized")
    return _sender


def init_app(config: Config) -> None:
    global _sender, _config, _session_registry, _control
    errors = validate_api_listener(config.api)
    if errors:
        raise ValueError(errors[0])
    _control = LegacyControl(config)
    _config = config
    _sender = IMSender(config)
    if _session_registry is not None:
        _session_registry.close()
        _session_registry = None
    if config.session.enabled:
        from .session_registry import SessionRegistry
        _session_registry = SessionRegistry(config.session.db_path)
        logger.info("Session routing enabled, registry at %s", config.session.db_path)
    logger.info("API server initialized with %d contacts",
                len(config.contacts.dingtalk) + len(config.contacts.feishu))


@app.get("/api/health")
def health():
    return {"status": "ok", "services": {
        "dingtalk": _config.dingtalk.enabled if _config else False,
        "feishu": _config.feishu.enabled if _config else False,
    }}


@secured.get("/api/contacts")
def list_contacts():
    return get_sender().list_contacts()


@secured.post("/api/send")
def send_message(
    platform: str = Form(...),
    target: str = Form(...),
    text: str = Form(""),
    is_group: bool = Form(False),
    file: UploadFile | None = File(None),
):
    """Send a text message and/or file to a contact on DingTalk or Feishu.

    - **platform**: "dingtalk" or "feishu"
    - **target**: contact alias, name, or ID
    - **text**: optional text message
    - **is_group**: send to a group chat instead of a user
    - **file**: optional file attachment (multipart upload)
    """

    if not text and not file:
        raise HTTPException(status_code=400, detail="Must provide text or file")

    file_path = None
    try:
        if file:
            if file.size is not None and file.size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "文件超过 30 MiB")
            with tempfile.NamedTemporaryFile(delete=False, suffix=Path(file.filename or "upload").suffix) as tmp:
                file_path = tmp.name
                shutil.copyfileobj(file.file, tmp)
        result = get_sender().send(
            platform=platform,
            target=target,
            text=text,
            file_path=file_path or "",
            is_group=is_group,
        )
        if not result.success:
            raise HTTPException(status_code=502, detail=f"{result.message}: {result.detail}")
        return {"success": True, "message": result.message, "detail": result.detail}
    finally:
        if file_path:
            try:
                os.unlink(file_path)
            except OSError:
                pass


@secured.post("/api/send/json")
def send_json(
    body: dict,
):
    """Send a message/file using JSON body (for when file is already on disk).

    Body format:
    {
        "platform": "dingtalk" | "feishu",
        "target": "alias or ID",
        "text": "optional text",
        "file_path": "/path/to/local/file",
        "is_group": false
    }
    """

    platform = body.get("platform", "")
    target = body.get("target", "")
    text = body.get("text", "")
    file_path = body.get("file_path", "")
    is_group = body.get("is_group", False)

    if not text and not file_path:
        raise HTTPException(status_code=400, detail="Must provide text or file_path")

    result = get_sender().send(
        platform=platform,
        target=target,
        text=text,
        file_path=file_path,
        is_group=is_group,
    )
    if not result.success:
        raise HTTPException(status_code=502, detail=f"{result.message}: {result.detail}")
    return {"success": True, "message": result.message, "detail": result.detail}


@secured.post("/api/send/batch")
def send_batch(
    body: dict,
):
    """Send to multiple contacts in one call.

    Body format:
    {
        "items": [
            {
                "platform": "dingtalk",
                "target": "leader",
                "text": "report attached",
                "file_path": "/path/to/report.pdf",
                "is_group": false
            },
            ...
        ]
    }
    """

    items = body.get("items", [])
    if not items:
        raise HTTPException(status_code=400, detail="No items provided")

    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise HTTPException(422, "items must be a list of objects")
    if len(items) > MAX_BATCH_ITEMS:
        raise HTTPException(413, f"最多 {MAX_BATCH_ITEMS} 个收件项")
    deadline = time.monotonic() + 120
    results = []
    for item in items:
        if time.monotonic() >= deadline:
            results.append({"target": item.get("target", ""), "platform": item.get("platform", ""),
                            "success": False, "message": "批次处理超时，本项未发送", "detail": ""})
            continue
        r = get_sender().send(
            platform=item.get("platform", ""),
            target=item.get("target", ""),
            text=item.get("text", ""),
            file_path=item.get("file_path", ""),
            is_group=item.get("is_group", False),
        )
        results.append({
            "target": item.get("target", ""),
            "platform": item.get("platform", ""),
            "success": r.success,
            "message": r.message,
            "detail": r.detail,
        })
    return {"results": results}


# --- Session Management Endpoints ---

@secured.post("/api/sessions/register")
def register_session(
    body: dict,
):
    """Idempotently register a native dev session, returns stable ID and short code.

    Body:
    {
        "project_id": "proj_001",
        "project_name": "商城",
        "device_id": "macbook-air-01",
        "agent_type": "codex",
        "native_session_id": "codex_session_abc123",
        "working_dir": "/path/to/project",
        "title": "登录功能",
        "owner": "zhangsan",
        "capabilities": ["submit_input", "read_status", "receive_files"]
    }
    """
    if not _session_registry:
        raise HTTPException(status_code=400, detail="Session routing not enabled")

    project_id = body.get("project_id", "")
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id is required")

    _session_registry.register_project(
        project_id, body.get("project_name", project_id),
        body.get("repo_entry", ""),
    )

    session = _session_registry.register_session(
        project_id=project_id,
        device_id=body.get("device_id", ""),
        agent_type=body.get("agent_type", ""),
        native_session_id=body.get("native_session_id", ""),
        working_dir=body.get("working_dir", ""),
        title=body.get("title", ""),
        owner=body.get("owner", ""),
        capabilities=body.get("capabilities", []),
    )

    _session_registry.update_heartbeat(
        session.session_id, body.get("adapter_instance", "")
    )

    return {
        "session_id": session.session_id,
        "short_code": session.short_code,
        "project_id": session.project_id,
    }


@secured.get("/api/sessions")
def list_sessions(
    archived: bool = False,
):
    """List all registered dev sessions."""
    if not _session_registry:
        raise HTTPException(status_code=400, detail="Session routing not enabled")

    sessions = _session_registry.list_sessions(include_archived=archived)
    projects = {p.project_id: p for p in _session_registry.list_projects()}

    result = []
    for s in sessions:
        conn = _session_registry.get_connection(s.session_id)
        effective = _session_registry.get_effective_connection_state(
            s.session_id, _config.session.heartbeat_timeout
        )
        active_task = _session_registry.get_active_task_for_session(s.session_id)
        proj = projects.get(s.project_id)

        result.append({
            "session_id": s.session_id,
            "short_code": s.short_code,
            "project_id": s.project_id,
            "project_name": proj.display_name if proj else s.project_id,
            "title": s.title,
            "agent_type": s.agent_type,
            "working_dir": s.working_dir,
            "device_id": s.device_id,
            "archived": s.archived,
            "connection_state": effective,
            "active_task_status": active_task.status if active_task else None,
            "last_heartbeat": conn.last_heartbeat,
        })
    return {"sessions": result}


@secured.get("/api/tasks")
def list_tasks(
    active_only: bool = True,
):
    """List tasks, optionally filtered to active only."""
    if not _session_registry:
        raise HTTPException(status_code=400, detail="Session routing not enabled")

    tasks = _session_registry.list_active_tasks() if active_only else []
    sessions = {s.session_id: s for s in _session_registry.list_sessions()}
    projects = {p.project_id: p for p in _session_registry.list_projects()}

    result = []
    for t in tasks:
        s = sessions.get(t.session_id)
        proj = projects.get(s.project_id) if s else None
        result.append({
            "task_id": t.task_id,
            "session_id": t.session_id,
            "short_code": s.short_code if s else "",
            "project_name": proj.display_name if proj else "",
            "title": s.title if s else "",
            "status": t.status,
            "progress_summary": t.progress_summary,
            "pending_question": t.pending_question,
            "updated_at": t.updated_at,
        })
    return {"tasks": result}


@secured.get("/api/sessions/{session_id}")
def get_session_detail(
    session_id: str,
):
    """Get session details and latest task status."""
    if not _session_registry:
        raise HTTPException(status_code=400, detail="Session routing not enabled")

    session = _session_registry.get_session(session_id)
    if not session:
        session = _session_registry.get_session_by_short_code(session_id.upper())
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")

    conn = _session_registry.get_connection(session.session_id)
    effective = _session_registry.get_effective_connection_state(
        session.session_id, _config.session.heartbeat_timeout
    )
    active_task = _session_registry.get_active_task_for_session(session.session_id)
    latest_task = active_task or _session_registry.get_latest_task_for_session(session.session_id)
    caps = _session_registry.get_session_capabilities(session)

    projects = {p.project_id: p for p in _session_registry.list_projects()}
    proj = projects.get(session.project_id)

    return {
        "session_id": session.session_id,
        "short_code": session.short_code,
        "project_id": session.project_id,
        "project_name": proj.display_name if proj else session.project_id,
        "title": session.title,
        "agent_type": session.agent_type,
        "working_dir": session.working_dir,
        "device_id": session.device_id,
        "capabilities": caps,
        "archived": session.archived,
        "connection_state": effective,
        "last_heartbeat": conn.last_heartbeat,
        "active_task": {
            "task_id": latest_task.task_id,
            "status": latest_task.status,
            "progress_summary": latest_task.progress_summary,
            "pending_question": latest_task.pending_question,
            "updated_at": latest_task.updated_at,
        } if latest_task else None,
    }


@secured.post("/api/sessions/{session_id}/events")
def report_session_event(
    session_id: str,
    body: dict,
):
    """Report heartbeat, progress, and task lifecycle events.

    Body:
    {
        "event_type": "heartbeat" | "task_started" | "task_progress" |
                      "task_waiting_input" | "task_succeeded" | "task_failed" |
                      "task_cancelled",
        "task_id": "tsk_001",        // required for task_* events
        "progress_summary": "...",    // optional, for task_progress
        "pending_question": "...",   // optional, for task_waiting_input
        "adapter_instance": "...",   // optional, for heartbeat
    }
    """
    if not _session_registry:
        raise HTTPException(status_code=400, detail="Session routing not enabled")

    session = _session_registry.get_session(session_id)
    if not session:
        session = _session_registry.get_session_by_short_code(session_id.upper())
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")

    event_type = body.get("event_type", "")
    task_id = body.get("task_id", "")

    if event_type == "heartbeat":
        _session_registry.update_heartbeat(
            session.session_id, body.get("adapter_instance", "")
        )
        return {"success": True, "message": "Heartbeat recorded"}

    task_status_map = {
        "task_started": "running",
        "task_waiting_input": "waiting_input",
        "task_succeeded": "succeeded",
        "task_failed": "failed",
        "task_cancelled": "cancelled",
    }

    if event_type in task_status_map:
        if not task_id:
            raise HTTPException(status_code=400, detail="task_id required for task events")
        updates = {"status": task_status_map[event_type]}
        if event_type == "task_progress":
            updates["progress_summary"] = body.get("progress_summary", "")
        if event_type == "task_waiting_input":
            updates["pending_question"] = body.get("pending_question", "")
        _session_registry.update_task(task_id, **updates)
        return {"success": True, "message": f"Task {task_id} -> {task_status_map[event_type]}"}

    raise HTTPException(status_code=400, detail=f"Unknown event_type: {event_type}")


def run(config: Config) -> None:
    init_app(config)
    uvicorn.run(
        app,
        host=config.api.host,
        port=config.api.port,
        log_level=config.logging.level,
    )


# --- Bridge Control Endpoints ---

@secured.get("/api/bridge/status")
def bridge_status():
    return _control.status()


@secured.post("/api/bridge/start")
def bridge_start():
    return _control.start()


@secured.post("/api/bridge/stop")
def bridge_stop():
    return _control.stop()


@secured.get("/api/bridge/logs")
def bridge_logs(lines: int = Query(50, ge=1, le=500)):
    if not _config.logging.file:
        return {"lines": []}
    try:
        with Path(_config.logging.file).open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            offset = max(0, end - 256 * 1024)
            stream.seek(offset)
            if offset:
                stream.readline(256 * 1024)
            tail = stream.read(256 * 1024).decode("utf-8", errors="replace")
        return {"lines": tail.splitlines()[-lines:]}
    except FileNotFoundError:
        return {"lines": []}


@secured.get("/api/config/self-reply")
def get_self_reply():
    return {"allow_self_messages": _config.dingtalk.allow_self_messages}


@secured.post("/api/config/self-reply")
def set_self_reply(payload: dict):
    if type(payload.get("value")) is not bool:
        raise HTTPException(422, "value 必须是布尔值")
    return _control.set_self_reply(payload["value"])


@app.get("/", response_class=HTMLResponse)
def control_panel():
    """Web control panel for IM Bridge."""
    return Path(__file__).with_name("control_panel.html").read_text(encoding="utf-8")





app.include_router(secured)


def main():
    parser = argparse.ArgumentParser(description="IM Bridge API Server")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    args = parser.parse_args()

    config = load_config(args.config)
    logging.basicConfig(
        level=getattr(logging, config.logging.level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger.info("Starting API server on %s:%d", config.api.host, config.api.port)
    run(config)


if __name__ == "__main__":
    main()
