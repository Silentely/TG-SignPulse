"""SEC-6 统一中心脱敏模块及 6 大出口同一 fixture 契约回归测试。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from backend.main import global_exception_handler
from backend.services.ops_diagnostics import sanitize_diagnostic_payload
from backend.services.plugins import _sanitize_traceback
from backend.services.run_artifacts import redact_artifact
from tg_signer.core.flow_durable import scrub_snapshot_secrets
from tg_signer.semantic.security import redact_sensitive_text

LEAK_SECRETS = (
    "proxypass123",
    "feishu-secret-hook-999",
    "query-secret-888",
    "my-secret-token-777",
    "bearer-secret-666",
    "cookie-secret-555",
    "AAH_telegram_bot_token_444444444444",
    "1BVtsOHwBuSessionStringSecret3333333333333333333333333",
)


def _secret_fixture_text() -> str:
    return (
        "proxy=socks5://proxyuser:proxypass123@10.0.0.1:1080 "
        "feishu=https://open.feishu.cn/open-apis/bot/v2/hook/feishu-secret-hook-999 "
        "webhook=https://hooks.example.com/notify?token=query-secret-888 "
        "secret_token=my-secret-token-777 "
        "Authorization: Bearer bearer-secret-666 "
        "Cookie: sessionid=cookie-secret-555; theme=dark "
        "bot=123456789:AAH_telegram_bot_token_444444444444 "
        "session_string=1BVtsOHwBuSessionStringSecret3333333333333333333333333"
    )


def _secret_fixture_mapping() -> dict:
    return {
        "proxy": "socks5://proxyuser:proxypass123@10.0.0.1:1080",
        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/feishu-secret-hook-999",
        "callback": "https://hooks.example.com/notify?token=query-secret-888",
        "secret_token": "my-secret-token-777",
        "Authorization": "Bearer bearer-secret-666",
        "Cookie": "sessionid=cookie-secret-555; theme=dark",
        "bot_line": "123456789:AAH_telegram_bot_token_444444444444",
        "session_string": "1BVtsOHwBuSessionStringSecret3333333333333333333333333",
        "detail": _secret_fixture_text(),
    }


def _assert_no_leaks(output: str, label: str) -> None:
    for secret in LEAK_SECRETS:
        assert secret not in output, f"[{label}] leaked secret: {secret}"


def test_central_redact_sensitive_text_blocks_all_fixture_secrets():
    redacted = redact_sensitive_text(_secret_fixture_text())
    _assert_no_leaks(redacted, "redact_sensitive_text")


def test_run_artifacts_redacts_all_fixture_secrets():
    out = redact_artifact(_secret_fixture_mapping())
    _assert_no_leaks(json.dumps(out, ensure_ascii=False), "run_artifacts")


def test_flow_durable_scrub_snapshot_secrets_blocks_all_fixture_secrets():
    out = scrub_snapshot_secrets(_secret_fixture_mapping())
    _assert_no_leaks(json.dumps(out, ensure_ascii=False), "flow_durable")


def test_ops_diagnostics_redacts_all_fixture_secrets():
    out = sanitize_diagnostic_payload(_secret_fixture_text())
    _assert_no_leaks(out, "ops_diagnostics")


def test_plugin_traceback_and_test_response_redact_all_fixture_secrets():
    tb_out = _sanitize_traceback(_secret_fixture_text())
    _assert_no_leaks(tb_out, "plugins._sanitize_traceback")


@pytest.mark.asyncio
async def test_plugin_test_response_error_and_logs_redacted(monkeypatch):
    from backend.services.plugins import PluginService, PluginTestRequest

    svc = PluginService()
    fake_meta = SimpleNamespace(
        name="fake_leak_plugin",
        mode="active",
        description="test",
        source_path=None,
        params_schema=[],
        permissions=[],
        context_version=2,
    )

    async def _boom(self):
        self.ctx.log(f"raw log {_secret_fixture_text()}")
        raise RuntimeError(_secret_fixture_text())

    monkeypatch.setattr(
        "tg_signer.core.plugins.PluginRegistry.get",
        classmethod(
            lambda cls, name: fake_meta if name == "fake_leak_plugin" else None
        ),
    )
    monkeypatch.setattr(
        "tg_signer.core.plugin_host.PluginProcessHost.execute",
        _boom,
    )

    resp = await svc.test_run_plugin(
        "fake_leak_plugin",
        PluginTestRequest(text="hello", params={}),
    )
    assert resp.success is False
    assert resp.error
    assert resp.traceback
    _assert_no_leaks(resp.error, "PluginTestResponse.error")
    _assert_no_leaks(resp.traceback, "PluginTestResponse.traceback")
    _assert_no_leaks("\n".join(resp.logs), "PluginTestResponse.logs")


@pytest.mark.asyncio
async def test_sign_task_runner_service_log_redacts_exception(
    caplog: pytest.LogCaptureFixture,
):
    from backend.services.sign_task_runner import _runner_handle_error

    logs: list[str] = []
    svc = SimpleNamespace(
        _append_active_log=lambda key, msg: logs.append(msg),
        _is_invalid_session_error=lambda exc: False,
    )
    state = {
        "svc": svc,
        "task_key": "acc:task",
        "account_name": "acc",
        "task_name": "task",
        "run_id": "run-123",
    }

    with caplog.at_level(logging.ERROR, logger="backend.sign_tasks"):
        try:
            raise RuntimeError(_secret_fixture_text())
        except RuntimeError as exc:
            await _runner_handle_error(state, exc)

    combined_service_logs = "\n".join(
        rec.getMessage() + "\n" + (rec.exc_text or "") for rec in caplog.records
    )
    assert combined_service_logs.strip()
    _assert_no_leaks(combined_service_logs, "sign_task_runner.service_log")
    _assert_no_leaks("\n".join(logs), "sign_task_runner.active_logs")


@pytest.mark.asyncio
async def test_main_unhandled_exception_log_redacts_secrets(
    caplog: pytest.LogCaptureFixture,
):
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/test-boom",
        "query_string": b"token=query-secret-888",
        "headers": [],
        "client": ("127.0.0.1", 12345),
    }
    request = Request(scope)

    with caplog.at_level(logging.ERROR, logger="backend.exception"):
        try:
            raise RuntimeError(_secret_fixture_text())
        except RuntimeError as exc:
            resp = await global_exception_handler(request, exc)

    assert resp.status_code == 500
    combined = "\n".join(
        rec.getMessage() + "\n" + (rec.exc_text or "") for rec in caplog.records
    )
    assert combined.strip()
    _assert_no_leaks(combined, "backend.main.unhandled_exception")
