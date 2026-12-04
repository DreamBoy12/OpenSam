"""Opt-in asynchronous desktop contract; legacy routes keep their own shapes."""
import functools
import re
import threading
from typing import Literal

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exception_handlers import http_exception_handler

from .agent_read_model import AgentReadModel, ReadModelNotFound
from .attachment_store import AttachmentError
from .engineering_cancel import cancel_queued_job
from .engineering_store import EngineeringStoreError
from .desktop_turn_admission import DesktopTurnAdmission
from .message_router import IncomingMessage
from .reception_dispatcher import ReceptionBusy
from .reception_store import ReceptionStoreError, FINAL_STATUSES, _canonical_parts

FEATURES = ['async_turns', 'task_status', 'agent_events', 'multiple_activities', 'task_cancel', 'reply_delivery', 'operator_recovery']


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    client_message_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')
    parts: list[dict] = Field(min_length=1, max_length=64)


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,128}$')


class RecoveryRequest(CancelRequest):
    kind: Literal["engineering", "engineering_delivery", "reply_delivery"]
    reference: str = Field(min_length=1, max_length=160)
    action: Literal["note", "confirm_sent", "confirm_not_sent", "close_interrupted", "retry_not_sent"]
    evidence: str = Field(min_length=4, max_length=512)
    observed_at: float = Field(ge=0, allow_inf_nan=False)


class APIError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def public_endpoint(fn):
    @functools.wraps(fn)
    async def call(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ReadModelNotFound:
            return JSONResponse(status_code=404, content={'code':'not_found', 'message':'找不到本会话的记录。'})
        except (AttachmentError, ReceptionStoreError, EngineeringStoreError) as error:
            return JSONResponse(status_code=error.http_status, content={'code':error.code, 'message':str(error)})
        except APIError as error:
            return JSONResponse(status_code=error.status, content={'code':error.code, 'message':error.message})
        except Exception:
            return JSONResponse(status_code=500, content={'code':'agent_api_failed', 'message':'暂时无法处理请求，请使用原编号查询或重试。'})
    return call


async def body(request, model):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw)+len(chunk)>512*1024:
            raise APIError(413, 'request_too_large', '消息请求超出大小限制。')
        raw.extend(chunk)
    try:
        return model.model_validate_json(raw)
    except (ValidationError, ValueError):
        raise APIError(422, 'invalid_request', '请求字段或格式无效。') from None


def mount_agent_api(app, config, desktop, get_router):
    value, lock = None, threading.Lock()
    def read_model():
        nonlocal value
        if config.agent.type.lower() != 'deepagents':
            raise APIError(409, 'async_turns_disabled', '当前后端未启用异步接待。')
        with lock:
            if value is None: value = AgentReadModel(config, desktop)
        return value
    admission = DesktopTurnAdmission(read_model, get_router)
    app.state.agent_admission = admission

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        if request.url.path == '/activities' or re.fullmatch(r'/conversations/[^/]+/(?:turns(?:/[^/]+)?|tasks/[^/]+(?:/cancel)?|events)', request.url.path):
            code, message = ('unauthorized', '桌面连接认证失败。') if error.status_code == 401 else ('invalid_request', '请求无效或记录不存在。')
            return JSONResponse(status_code=error.status_code, content={'code':code, 'message':message}, headers=error.headers)
        return await http_exception_handler(request, error)

    @app.post('/conversations/{cid}/turns')
    @public_endpoint
    async def create_turn(cid: str, request: Request):
        conversation = desktop.conversation(cid)
        if not conversation: raise ReadModelNotFound()
        if not config.session.enabled or not conversation['session_id']:
            raise APIError(409, 'conversation_not_bound', '此记录没有可续接的会话，请新建对话。')
        proposed = await body(request, TurnRequest)
        parts = _canonical_parts(proposed.parts)
        text = ''.join(p['text'] for p in parts if p['type']=='text')
        if len(text)>config.agent.deepagents.context_chars:
            raise APIError(413, 'request_too_large', '本轮文字内容超出长度限制。')
        if not text.strip() and not any(p['type'] in {'image','file'} for p in parts):
            raise APIError(422, 'empty_message', '消息不能为空。')
        msg = IncomingMessage('desktop', text, 'image' if any(p['type'] == 'image' for p in parts) else ('file' if any(p['type'] == 'file' for p in parts) else 'text'),
            cid, 'local-owner', sender_name='我（本机）', is_direct=True, platform_msg_id=proposed.client_message_id,
            history_conversation_id=cid, parts=parts)
        model = await run_in_threadpool(read_model)
        turn = await run_in_threadpool(model.reception.accept, msg, parts)
        identity = await run_in_threadpool(model.turn, cid, turn['turn_id'])
        if turn['status'] not in FINAL_STATUSES:
            try:
                await run_in_threadpool(admission.schedule, cid)
            except ReceptionBusy:
                return JSONResponse(status_code=429, content=dict(identity, accepted=True,
                    code='reception_queue_full', message='消息已保存，接待队列暂满；请保留原编号查询或重试。'))
        return JSONResponse(status_code=202 if turn['fresh'] else 200, content=identity)

    @app.get('/conversations/{cid}/turns/{tid}')
    @public_endpoint
    async def get_turn(cid: str, tid: str):
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(model.turn, cid, tid)

    @app.get('/conversations/{cid}/tasks/{jid}')
    @public_endpoint
    async def get_task(cid: str, jid: str):
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(model.task, cid, jid)

    @app.post('/conversations/{cid}/tasks/{jid}/cancel')
    @public_endpoint
    async def cancel_task(cid: str, jid: str, request: Request):
        proposed = await body(request, CancelRequest)
        model = await run_in_threadpool(read_model)
        await run_in_threadpool(cancel_queued_job, model.engineering, cid, jid, proposed.request_id)
        router = get_router()
        try:
            await run_in_threadpool(model.engineering.project, jid, router.registry)
        except Exception:
            pass  # A failed projection never undoes a committed cancellation.
        if router.runtime is not None: router.runtime.wake()
        return await run_in_threadpool(model.task, cid, jid)

    @app.get('/conversations/{cid}/events')
    @public_endpoint
    async def get_events(cid: str, request: Request):
        try:
            after, limit = int(request.query_params.get('after_seq', '0')), int(request.query_params.get('limit', '100'))
            if after<0 or not 1<=limit<=100 or after>9223372036854775807: raise ValueError()
        except ValueError:
            raise APIError(422, 'invalid_pagination', '事件分页参数无效。') from None
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(model.events, cid, after, limit)

    @app.get('/conversations/{cid}/turns/{tid}/deliveries')
    @public_endpoint
    async def reply_deliveries(cid: str, tid: str):
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(model.reply_deliveries, cid, tid)

    @app.get('/conversations/{cid}/recovery')
    @public_endpoint
    async def recovery_overview(cid: str):
        from .recovery import overview
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(overview, model, cid)

    @app.post('/conversations/{cid}/recovery')
    @public_endpoint
    async def apply_recovery(cid: str, request: Request):
        from .recovery import reconcile
        proposed = await body(request, RecoveryRequest)
        model = await run_in_threadpool(read_model)
        def apply():
            return reconcile(model.engineering, cid, proposed)
        result = await run_in_threadpool(apply)
        router = get_router()
        if router.runtime is not None:
            router.runtime.wake()
        return result

    @app.get('/activities')
    @public_endpoint
    async def activities():
        model = await run_in_threadpool(read_model)
        return await run_in_threadpool(model.activities)

    return read_model
