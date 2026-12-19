from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.testclient import TestClient

from backend.core.body_limit import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    format_body_size_limit,
    resolve_max_request_body_bytes,
)
from backend.core.security_headers import (
    CONTENT_SECURITY_POLICY,
    SecurityHeadersMiddleware,
)

EXPECTED_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; "
    "connect-src 'self' ws: wss:; worker-src 'self'; "
    "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; "
    "object-src 'none'"
)


def _http_scope(
    path: str = "/",
    *,
    method: str = "GET",
    scheme: str = "http",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "scheme": scheme,
        "http_version": "1.1",
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "state": {},
    }


def _run_asgi(app, scope, receive=None, sent=None):
    sent = sent if sent is not None else []

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(message):
        sent.append(message)

    asyncio.run(app(scope, receive or _receive, _send))
    return sent


class _ResponseApp:
    def __init__(self, headers: list[tuple[bytes, bytes]] | None = None):
        self.headers = headers or []
        self.called = False
        self.last_scope = None

    async def __call__(self, scope, receive, send):
        self.called = True
        self.last_scope = scope
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": list(self.headers),
            }
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})


def test_security_headers_applied_and_request_id_generated():
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner)

    sent = _run_asgi(middleware, _http_scope("/healthz"))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert headers[b"x-frame-options"] == b"DENY"
    assert headers[b"referrer-policy"] == b"same-origin"
    assert headers[b"permissions-policy"] == (
        b"camera=(), microphone=(), geolocation=(), "
        b"publickey-credentials-get=(self), publickey-credentials-create=(self)"
    )
    assert headers[b"cross-origin-opener-policy"] == b"same-origin"
    assert headers[b"content-security-policy"] == CONTENT_SECURITY_POLICY
    assert len(headers[b"x-request-id"]) == 32
    assert inner.last_scope["state"]["request_id"] == headers[b"x-request-id"].decode()
    assert b"cache-control" not in headers
    assert b"strict-transport-security" not in headers


def test_security_headers_reuse_valid_request_id_and_drop_duplicates():
    inner = _ResponseApp(headers=[(b"X-Request-ID", b"inner-id")])
    middleware = SecurityHeadersMiddleware(inner)
    scope = _http_scope(
        "/api/ping",
        headers=[(b"x-request-id", b"client-req_123")],
    )

    sent = _run_asgi(middleware, scope)
    request_ids = [
        value for key, value in sent[0]["headers"] if key.lower() == b"x-request-id"
    ]
    assert request_ids == [b"client-req_123"]
    assert scope["state"]["request_id"] == "client-req_123"
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"cache-control"] == b"no-store, private"


def test_security_headers_invalid_request_id_is_replaced():
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner)
    scope = _http_scope(headers=[(b"x-request-id", b"bad\r\nid")])

    sent = _run_asgi(middleware, scope)
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"x-request-id"] != b"bad\r\nid"
    assert scope["state"]["request_id"] == headers[b"x-request-id"].decode()


def test_security_headers_explicit_cache_control_preserved():
    inner = _ResponseApp(headers=[(b"cache-control", b"public, max-age=5")])
    middleware = SecurityHeadersMiddleware(inner)
    sent = _run_asgi(middleware, _http_scope("/api/custom"))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"cache-control"] == b"public, max-age=5"


def test_hsts_only_on_https_or_trusted_https_proxy(monkeypatch):
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner)

    sent = _run_asgi(middleware, _http_scope("/healthz", scheme="https"))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert (
        headers[b"strict-transport-security"] == b"max-age=31536000; includeSubDomains"
    )

    monkeypatch.delenv("APP_TRUST_PROXY_HEADERS", raising=False)
    sent = _run_asgi(
        middleware,
        _http_scope("/healthz", headers=[(b"x-forwarded-proto", b"https")]),
    )
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"strict-transport-security" not in headers

    monkeypatch.setenv("APP_TRUST_PROXY_HEADERS", "true")
    sent = _run_asgi(
        middleware,
        _http_scope("/healthz", headers=[(b"x-forwarded-proto", b"https, http")]),
    )
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"strict-transport-security" in headers

    sent = _run_asgi(
        middleware,
        _http_scope("/healthz", headers=[(b"x-forwarded-proto", b"http")]),
    )
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"strict-transport-security" not in headers


@pytest.mark.parametrize(
    "path", ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"]
)
def test_docs_paths_skip_strict_csp_when_enabled(path):
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner, docs_enabled=True)
    sent = _run_asgi(middleware, _http_scope(path))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"content-security-policy" not in headers
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert b"x-request-id" in headers


def test_docs_paths_keep_csp_when_docs_disabled():
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner, docs_enabled=False)
    sent = _run_asgi(middleware, _http_scope("/docs"))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"content-security-policy"] == CONTENT_SECURITY_POLICY


def test_docs_paths_skip_csp_when_enable_api_docs_env_set(monkeypatch):
    monkeypatch.setenv("ENABLE_API_DOCS", "true")
    inner = _ResponseApp()
    middleware = SecurityHeadersMiddleware(inner, docs_enabled=False)
    sent = _run_asgi(middleware, _http_scope("/docs"))
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert b"content-security-policy" not in headers


def test_non_http_scopes_pass_through_untouched():
    captured = {}

    async def _send(message):
        captured["message"] = message

    async def _receive():
        return {"type": "websocket.connect"}

    class _WsApp:
        async def __call__(self, scope, receive, send):
            captured["scope"] = scope
            captured["receive"] = receive
            captured["send"] = send

    middleware = SecurityHeadersMiddleware(_WsApp())
    scope = {"type": "websocket", "path": "/api/sign-tasks/ws/task", "headers": []}
    asyncio.run(middleware(scope, _receive, _send))
    assert captured["scope"] is scope
    assert captured["receive"] is _receive
    assert captured["send"] is _send
    assert "state" not in scope


def test_security_headers_middleware_on_fastapi_includes_api_and_errors():
    test_app = FastAPI()
    test_app.add_middleware(SecurityHeadersMiddleware)

    @test_app.get("/api/demo")
    def demo(request: Request):
        return {"request_id": request.state.request_id}

    @test_app.get("/api/error")
    def error():
        return JSONResponse({"detail": "x"}, status_code=400)

    client = TestClient(test_app)
    resp = client.get("/api/demo", headers={"X-Request-ID": "req-abc"})
    assert resp.status_code == 200
    assert resp.headers["x-request-id"] == "req-abc"
    assert resp.headers["cache-control"] == "no-store, private"
    assert resp.headers["content-security-policy"] == EXPECTED_CSP
    assert resp.json()["request_id"] == "req-abc"

    err = client.get("/api/error")
    assert err.status_code == 400
    assert err.headers["cache-control"] == "no-store, private"
    assert err.headers["x-content-type-options"] == "nosniff"


def test_body_limit_env_parsing_and_format():
    assert resolve_max_request_body_bytes("") == DEFAULT_MAX_REQUEST_BODY_BYTES
    assert resolve_max_request_body_bytes("invalid") == DEFAULT_MAX_REQUEST_BODY_BYTES
    assert resolve_max_request_body_bytes("1") == 1024
    assert resolve_max_request_body_bytes("8192") == 8192
    assert resolve_max_request_body_bytes(str(1024**4)) == 1024**3
    monkeypatch_value = "16777216"
    assert resolve_max_request_body_bytes(monkeypatch_value) == 16 * 1024 * 1024
    assert format_body_size_limit(4 * 1024 * 1024) == "4 MiB"
    assert format_body_size_limit(2048) == "2 KiB"
    assert format_body_size_limit(123) == "123 bytes"


def test_body_limit_uses_env_override(monkeypatch):
    test_app = FastAPI()
    test_app.add_middleware(RequestBodyLimitMiddleware)

    @test_app.post("/api/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    monkeypatch.setenv("APP_MAX_REQUEST_BODY_BYTES", "1024")
    client = TestClient(test_app)
    ok = client.post("/api/echo", content=b"x" * 1024)
    assert ok.status_code == 200
    assert ok.json() == {"size": 1024}

    too_big = client.post(
        "/api/echo",
        content=b"x" * 1025,
        headers={"X-Request-ID": "limit-req"},
    )
    assert too_big.status_code == 413
    assert too_big.headers["x-request-id"] == "limit-req"
    body = too_big.json()
    assert body["detail"] == "Request body too large (max 1 KiB)"
    assert body["request_id"] == "limit-req"


def test_body_limit_streaming_count_without_content_length(monkeypatch):
    monkeypatch.setenv("APP_MAX_REQUEST_BODY_BYTES", "1024")
    response_started = False

    async def streaming_app(scope, receive, send):
        nonlocal response_started
        while True:
            message = await receive()
            if message.get("type") != "http.request" or not message.get(
                "more_body", False
            ):
                break
        response_started = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = RequestBodyLimitMiddleware(streaming_app)
    scope = _http_scope("/api/upload", method="POST")
    chunks = [
        {"type": "http.request", "body": b"a" * 600, "more_body": True},
        {"type": "http.request", "body": b"b" * 600, "more_body": False},
    ]
    index = 0

    async def receive():
        nonlocal index
        message = chunks[index]
        index += 1
        return message

    sent = []
    asyncio.run(middleware(scope, receive, lambda m: _append(sent, m)))
    assert response_started is False
    assert sent[0]["status"] == 413
    body = json.loads(sent[1]["body"])
    assert body["detail"] == "Request body too large (max 1 KiB)"
    assert body["request_id"] == scope["state"]["request_id"]


async def _append(target: list, message: dict) -> None:
    target.append(message)


def test_body_limit_content_length_precheck_rejects_before_app():
    inner = _ResponseApp()
    middleware = RequestBodyLimitMiddleware(inner)
    scope = _http_scope(
        "/api/upload",
        method="POST",
        headers=[
            (b"content-length", str(8 * 1024 * 1024).encode("ascii")),
            (b"x-request-id", b"precheck-id"),
        ],
    )
    sent = _run_asgi(middleware, scope)
    assert inner.called is False
    assert sent[0]["status"] == 413
    body = json.loads(sent[1]["body"])
    assert body == {
        "detail": "Request body too large (max 4 MiB)",
        "request_id": "precheck-id",
    }


def test_body_limit_exempts_backup_import_and_route_specific_uploads():
    inner = _ResponseApp()
    middleware = RequestBodyLimitMiddleware(inner)

    for path, content_length in (
        ("/api/ops/backup/import", 600 * 1024 * 1024),
        ("/api/accounts/import-session", 50 * 1024 * 1024),
        ("/api/plugins/import-bundle", 10 * 1024 * 1024),
        ("/api/plugins/upload", 2 * 1024 * 1024),
    ):
        scope = _http_scope(
            path,
            method="POST",
            headers=[
                (b"content-length", str(content_length).encode("ascii")),
            ],
        )
        sent = _run_asgi(middleware, scope)
        assert inner.called is True, path
        assert sent[0]["status"] == 200, path

    # 仍受 4 MiB 上限约束的普通上传/JSON 路由
    other_inner = _ResponseApp()
    other_middleware = RequestBodyLimitMiddleware(other_inner)
    scope = _http_scope(
        "/api/config/settings",
        method="POST",
        headers=[(b"content-length", str(5 * 1024 * 1024).encode("ascii"))],
    )
    sent = _run_asgi(other_middleware, scope)
    assert other_inner.called is False
    assert sent[0]["status"] == 413


def test_body_limit_composes_with_security_headers_for_single_request_id(monkeypatch):
    monkeypatch.setenv("APP_MAX_REQUEST_BODY_BYTES", "1024")
    test_app = FastAPI()
    test_app.add_middleware(RequestBodyLimitMiddleware)
    test_app.add_middleware(SecurityHeadersMiddleware)

    @test_app.post("/api/echo")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    client = TestClient(test_app)
    resp = client.post(
        "/api/echo",
        content=b"x" * 2048,
        headers={"X-Request-ID": "composed-id"},
    )
    assert resp.status_code == 413
    assert resp.headers.get_list("x-request-id") == ["composed-id"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.json()["request_id"] == "composed-id"


def test_rate_limit_429_keeps_single_request_id_and_security_headers():
    from backend.core.rate_limit import get_rate_limiter
    from backend.core.rate_limit_middleware import RateLimitMiddleware

    test_app = FastAPI()
    test_app.add_middleware(RateLimitMiddleware, general_rpm=1)
    test_app.add_middleware(SecurityHeadersMiddleware)

    @test_app.get("/api/ping")
    def ping():
        return {"ok": True}

    get_rate_limiter().reset_all()
    try:
        client = TestClient(test_app)
        assert (
            client.get("/api/ping", headers={"X-Request-ID": "first"}).status_code
            == 200
        )
        limited = client.get("/api/ping", headers={"X-Request-ID": "second"})
        assert limited.status_code == 429
        assert limited.headers.get_list("x-request-id") == ["second"]
        assert limited.headers["content-security-policy"] == EXPECTED_CSP
        assert limited.headers["cache-control"] == "no-store, private"
    finally:
        get_rate_limiter().reset_all()


def test_body_limit_replays_under_limit_body_for_app():
    inner_body = {}

    async def app(scope, receive, send):
        message = await receive()
        inner_body["body"] = message["body"]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = RequestBodyLimitMiddleware(app)
    scope = _http_scope("/api/echo", method="POST")

    async def receive():
        return {"type": "http.request", "body": b"hello", "more_body": False}

    sent = _run_asgi(middleware, scope, receive=receive)
    assert inner_body["body"] == b"hello"
    assert sent[0]["status"] == 200


def test_plain_text_response_not_affected_by_api_cache_header():
    test_app = FastAPI()
    test_app.add_middleware(SecurityHeadersMiddleware)

    @test_app.get("/plain")
    def plain():
        return PlainTextResponse("hi")

    resp = TestClient(test_app).get("/plain")
    assert resp.status_code == 200
    assert "cache-control" not in resp.headers
