from __future__ import annotations

import json
import os

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.core.security_headers import resolve_request_id

DEFAULT_MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024
_MIN_MAX_REQUEST_BODY_BYTES = 1024
_MAX_MAX_REQUEST_BODY_BYTES = 1024 * 1024 * 1024

# 该路由已有 500 MiB 级流式恢复上限，交由业务侧校验，不在此重复限制
EXEMPT_REQUEST_BODY_PATHS = frozenset({"/api/ops/backup/import"})

# 带文件上传的既有路由在业务层另有更大的独立上限（会话导入 50MB / 插件包 10MB / 插件 2MB），
# 至少放行这些业务上限为它们预留同样宽裕的请求体空间，避免 4 MiB 全局上限误杀合法上传。
_ROUTE_MIN_BODY_BYTES = {
    "/api/accounts/import-session": 72 * 1024 * 1024,
    "/api/plugins/import-bundle": 12 * 1024 * 1024,
    "/api/plugins/upload": 3 * 1024 * 1024,
}


def resolve_max_request_body_bytes(raw: str | None = None) -> int:
    value = os.getenv("APP_MAX_REQUEST_BODY_BYTES", "") if raw is None else raw
    text = str(value or "").strip()
    if not text:
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    return max(_MIN_MAX_REQUEST_BODY_BYTES, min(parsed, _MAX_MAX_REQUEST_BODY_BYTES))


def format_body_size_limit(limit_bytes: int) -> str:
    if limit_bytes % (1024 * 1024) == 0:
        return f"{limit_bytes // (1024 * 1024)} MiB"
    if limit_bytes % 1024 == 0:
        return f"{limit_bytes // 1024} KiB"
    return f"{limit_bytes} bytes"


def _effective_limit(path: str, default_limit: int) -> int | None:
    normalized = path.rstrip("/") or "/"
    if normalized in EXEMPT_REQUEST_BODY_PATHS:
        return None
    route_min = _ROUTE_MIN_BODY_BYTES.get(normalized)
    if route_min is not None:
        return max(default_limit, route_min)
    return default_limit


def _parse_content_length(scope: Scope) -> int | None:
    for key, value in scope.get("headers") or ():
        if key.lower() != b"content-length":
            continue
        try:
            parsed = int(value.decode("ascii").strip())
        except (UnicodeDecodeError, ValueError):
            return None
        return parsed if parsed >= 0 else None
    return None


class RequestBodyTooLargeError(Exception):
    """请求体流式计数超过上限时抛出的内部信号。"""


class RequestBodyLimitMiddleware:
    """纯 ASGI 请求体上限中间件：Content-Length 预检 + 流式字节计数。"""

    def __init__(self, asgi_app: ASGIApp) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        limit = _effective_limit(path, resolve_max_request_body_bytes())
        if limit is None:
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(scope)

        async def send_too_large() -> None:
            body = json.dumps(
                {
                    "detail": f"Request body too large (max {format_body_size_limit(limit)})",
                    "request_id": request_id,
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"x-request-id", request_id.encode("ascii")),
                        (b"connection", b"close"),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                    "more_body": False,
                }
            )

        content_length = _parse_content_length(scope)
        if content_length is not None and content_length > limit:
            await send_too_large()
            return

        received_bytes = 0
        response_started = False
        too_large = False

        async def limited_receive() -> Message:
            nonlocal received_bytes, too_large
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > limit:
                    too_large = True
                    raise RequestBodyTooLargeError()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestBodyTooLargeError:
            pass
        if too_large and not response_started:
            await send_too_large()
