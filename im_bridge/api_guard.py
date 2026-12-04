"""Authenticate legacy API requests before parsing uploads or dispatching work."""
import asyncio
import hmac
import threading

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

MAX_UPLOAD_BYTES = 30 * 1024 * 1024
MAX_JSON_BYTES = 512 * 1024
MAX_BATCH_ITEMS = 32


async def _bounded_body(receive, limit):
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return None
        chunk = message.get("body", b"")
        if len(body) + len(chunk) > limit:
            raise ValueError("request too large")
        body.extend(chunk)
        if not message.get("more_body"):
            return bytes(body)


class LegacyAPIGuard:
    def __init__(self, app, config):
        self.app = app
        self.config = config
        self.send_slots = threading.BoundedSemaphore(4)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "").rstrip("/")
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root):]
        public = {"", "/api/health", "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"}
        if scope["type"] != "http" or path in public:
            return await self.app(scope, receive, send)

        async def reject(status, message):
            await JSONResponse({"detail": message}, status_code=status)(scope, receive, send)

        config = self.config()
        if config is None:
            return await reject(503, "API 尚未初始化")
        headers = Headers(scope=scope)
        if config.api.api_key:
            keys = headers.getlist("x-api-key")
            if len(keys) != 1 or not hmac.compare_digest(keys[0].encode("latin-1"), config.api.api_key.encode()):
                return await reject(401, "Invalid API key")
        if scope["method"] != "POST":
            return await self.app(scope, receive, send)

        sending = path in {"/api/send", "/api/send/json", "/api/send/batch"}
        if sending and not self.send_slots.acquire(blocking=False):
            return await reject(429, "发送队列已满，请稍后重试。")
        try:
            limit = MAX_UPLOAD_BYTES + 64 * 1024 if path == "/api/send" else MAX_JSON_BYTES
            try:
                declared = int(headers.get("content-length", "0"))
            except ValueError:
                return await reject(400, "无效的请求长度")
            if not 0 <= declared <= limit:
                return await reject(413, "请求超过大小限制")
            # Count actual bytes too, including chunked uploads. At most four
            # file requests enter here. Starlette owns its multipart spool.
            body = await asyncio.wait_for(_bounded_body(receive, limit), timeout=60)
            if body is None:
                return
        except ValueError:
            return await reject(413, "请求超过大小限制")
        except asyncio.TimeoutError:
            return await reject(408, "接收请求超时")
        else:
            delivered = False

            async def replay():
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}

            return await self.app(scope, replay, send)
        finally:
            if sending:
                self.send_slots.release()
