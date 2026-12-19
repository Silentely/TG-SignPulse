from __future__ import annotations

import os
import re
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

REQUEST_ID_HEADER = b"x-request-id"
CACHE_CONTROL_HEADER = b"cache-control"
STRICT_TRANSPORT_SECURITY_HEADER = b"strict-transport-security"

CONTENT_SECURITY_POLICY = (
    b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data: blob:; font-src 'self' data:; "
    b"connect-src 'self' ws: wss:; worker-src 'self'; "
    b"frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
    b"object-src 'none'"
)
HSTS_VALUE = b"max-age=31536000; includeSubDomains"
API_CACHE_CONTROL = b"no-store, private"

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (
        b"permissions-policy",
        b"camera=(), microphone=(), geolocation=(), "
        b"publickey-credentials-get=(self), publickey-credentials-create=(self)",
    ),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"content-security-policy", CONTENT_SECURITY_POLICY),
)

_DOCS_PATHS = ("/docs", "/docs/", "/redoc", "/redoc/", "/openapi.json")


def _header_values(scope: Scope, name: bytes) -> list[str]:
    values: list[str] = []
    for key, value in scope.get("headers") or ():
        if key.lower() != name:
            continue
        try:
            values.append(value.decode("latin-1").strip())
        except (UnicodeDecodeError, AttributeError):
            continue
    return values


def resolve_request_id(scope: Scope) -> str:
    """复用合法的入站/已有 request ID，否则生成并写入 scope state。"""
    state = scope.setdefault("state", {})
    existing = state.get("request_id")
    if isinstance(existing, str) and SAFE_REQUEST_ID_RE.match(existing):
        return existing

    for candidate in _header_values(scope, REQUEST_ID_HEADER):
        if SAFE_REQUEST_ID_RE.match(candidate):
            state["request_id"] = candidate
            return candidate

    generated = uuid.uuid4().hex
    state["request_id"] = generated
    return generated


def _env_enabled(name: str) -> bool:
    raw = os.getenv(name, "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def is_https_request(scope: Scope) -> bool:
    if scope.get("scheme") == "https":
        return True
    if not _env_enabled("APP_TRUST_PROXY_HEADERS"):
        return False
    for value in _header_values(scope, b"x-forwarded-proto"):
        if any(part.strip().lower() == "https" for part in value.split(",")):
            return True
    return False


def is_api_path(path: str) -> bool:
    return (
        path == "/api"
        or path.startswith("/api/")
        or path == "/mcp"
        or path.startswith("/mcp/")
    )


def is_docs_path(path: str) -> bool:
    return path in _DOCS_PATHS or path.startswith("/docs/")


class SecurityHeadersMiddleware:
    """纯 ASGI 安全响应头中间件：不缓冲响应体，SSE/WebSocket 不受影响。"""

    def __init__(self, asgi_app: ASGIApp, *, docs_enabled: bool = False) -> None:
        self.app = asgi_app
        self.docs_enabled = docs_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        is_api = is_api_path(path)
        request_id = resolve_request_id(scope)
        request_id_bytes = request_id.encode("ascii")
        https = is_https_request(scope)
        skip_csp = is_docs_path(path) and (
            self.docs_enabled or _env_enabled("ENABLE_API_DOCS")
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in (message.get("headers") or [])
                    if key.lower() != REQUEST_ID_HEADER
                ]
                existing_keys = {key.lower() for key, _ in headers}
                for key, value in SECURITY_HEADERS:
                    if key == b"content-security-policy" and skip_csp:
                        continue
                    if key not in existing_keys:
                        headers.append((key, value))
                if https and STRICT_TRANSPORT_SECURITY_HEADER not in existing_keys:
                    headers.append((STRICT_TRANSPORT_SECURITY_HEADER, HSTS_VALUE))
                headers.append((REQUEST_ID_HEADER, request_id_bytes))
                if is_api and CACHE_CONTROL_HEADER not in existing_keys:
                    headers.append((CACHE_CONTROL_HEADER, API_CACHE_CONTROL))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
