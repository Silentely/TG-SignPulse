"""AI 配置接口扩展、同 provider 换 Base URL 清密与测试响应兼容性测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from backend.api.routes.config import (
    AIConfigRequest,
    AITestResponse,
    save_ai_config,
)
from backend.api.routes.config import (
    test_ai_connection as run_ai_connection_test,
)
from backend.services.config import ConfigService
from tg_signer.ai_failover import AIProviderManager


@pytest.fixture
def cfg_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConfigService:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    svc = ConfigService()
    svc._workdir = tmp_path
    return svc


def test_save_ai_config_accepts_new_providers_and_preserves_pydantic_v1_validation(
    cfg_service: ConfigService,
):
    # Pydantic v1 parse_obj / dict / ValidationError 校验
    for provider in ("openai", "openai_responses", "anthropic", "gemini", "cloudflare"):
        req = AIConfigRequest.parse_obj(
            {
                "provider": provider,
                "api_key": "sk-valid-key-123456",
                "base_url": "https://api.example.com/v1"
                if provider != "cloudflare"
                else None,
                "model": "test-model",
                "cloudflare_account_id": (
                    "0123456789abcdef0123456789abcdef"
                    if provider == "cloudflare"
                    else None
                ),
            }
        )
        dumped = req.dict()
        assert dumped["provider"] == provider

    with pytest.raises(ValidationError):
        AIConfigRequest.parse_obj({"fallback_providers": "not-a-list"})

    # 非法 provider 由路由拒绝并返回 HTTP 400
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        with pytest.raises(HTTPException) as bad_provider_exc:
            save_ai_config(
                AIConfigRequest(provider="unknown_proto", api_key="sk-123"),
                current_user=object(),  # type: ignore[arg-type]
            )
    assert bad_provider_exc.value.status_code == 400

    # 服务层保存并回读三种新增原生协议
    for provider, url, model in (
        ("openai_responses", "https://api.openai.com/v1", "gpt-5-mini"),
        ("anthropic", "https://api.anthropic.com/v1", "claude-sonnet-4-20250514"),
        (
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta",
            "gemini-2.5-flash",
        ),
    ):
        ok = cfg_service.save_ai_config(
            api_key=f"sk-{provider}-secret-9999",
            base_url=url,
            model=model,
            provider=provider,
        )
        assert ok is True
        saved = cfg_service.get_ai_config()
        assert saved is not None
        assert saved["provider"] == provider
        assert saved["base_url"] == url
        assert saved["model"] == model


def test_same_provider_base_url_change_without_new_key_returns_400_for_primary_and_fallback(
    cfg_service: ConfigService,
):
    assert cfg_service.save_ai_config(
        api_key="sk-primary-old-secret-1111",
        base_url="https://api.openai.com/v1",
        model="gpt-5-nano",
        provider="openai",
        fallback_providers=[
            {
                "id": "fb-1",
                "base_url": "https://backup-a.example.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-fb-old-secret-2222",
            }
        ],
    )

    # 1. 主节点同 provider 修改 base_url 且未提供新 api_key -> HTTP 400 + AI_KEY_REQUIRED_ON_BASE_URL_CHANGE
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        with pytest.raises(HTTPException) as exc_info:
            save_ai_config(
                AIConfigRequest(
                    provider="openai",
                    base_url="https://evil-proxy.example.com/v1",
                    model="gpt-5-nano",
                ),
                current_user=object(),  # type: ignore[arg-type]
            )
    assert exc_info.value.status_code == 400
    assert "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE" in str(exc_info.value.detail)

    # 2. 主节点提交脱敏占位符同样拒绝
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        with pytest.raises(HTTPException) as exc_info:
            save_ai_config(
                AIConfigRequest(
                    provider="openai",
                    base_url="https://evil-proxy.example.com/v1",
                    api_key="sk-p****1111",
                    model="gpt-5-nano",
                ),
                current_user=object(),  # type: ignore[arg-type]
            )
    assert exc_info.value.status_code == 400
    assert "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE" in str(exc_info.value.detail)

    # 3. 备用节点修改 base_url 且未提供新 api_key -> HTTP 400 + AI_KEY_REQUIRED_ON_BASE_URL_CHANGE
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        with pytest.raises(HTTPException) as exc_info:
            save_ai_config(
                AIConfigRequest(
                    provider="openai",
                    base_url="https://api.openai.com/v1",
                    model="gpt-5-nano",
                    fallback_providers=[
                        {
                            "id": "fb-1",
                            "base_url": "https://backup-evil.example.com/v1",
                            "model": "gpt-4o-mini",
                        }
                    ],
                ),
                current_user=object(),  # type: ignore[arg-type]
            )
    assert exc_info.value.status_code == 400
    assert "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE" in str(exc_info.value.detail)


def test_same_provider_equivalent_base_url_trailing_slash_keeps_existing_key(
    cfg_service: ConfigService,
):
    assert cfg_service.save_ai_config(
        api_key="sk-keep-me-12345678",
        base_url="https://api.openai.com/v1",
        model="gpt-5-nano",
        provider="openai",
        fallback_providers=[
            {
                "id": "fb-1",
                "base_url": "https://backup-a.example.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-fb-keep-87654321",
            }
        ],
    )

    # 仅改变大小写和尾斜杠，不提供新 key，应沿用旧密钥
    ok = cfg_service.save_ai_config(
        api_key=None,
        base_url="HTTPS://API.OPENAI.COM/v1/",
        model="gpt-5-mini",
        provider="openai",
        fallback_providers=[
            {
                "id": "fb-1",
                "base_url": "HTTPS://BACKUP-A.EXAMPLE.COM/v1/",
                "model": "gpt-4o-mini",
            }
        ],
    )
    assert ok is True
    saved = cfg_service.get_ai_config()
    assert saved is not None
    assert saved["api_key"] == "sk-keep-me-12345678"
    assert saved["model"] == "gpt-5-mini"
    assert saved["fallback_providers"][0]["api_key"] == "sk-fb-keep-87654321"


@pytest.mark.asyncio
async def test_ai_test_response_keeps_legacy_fields_and_redacts_all_keys(
    cfg_service: ConfigService,
):
    primary_secret = "sk-primary-top-secret-9999"
    fallback_secret = "sk-fallback-top-secret-8888"
    assert cfg_service.save_ai_config(
        api_key=primary_secret,
        base_url="https://api.anthropic.com/v1",
        model="claude-sonnet-4-20250514",
        provider="anthropic",
        fallback_providers=[
            {
                "id": "fb-1",
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-5-nano",
                "api_key": fallback_secret,
            }
        ],
    )

    # 成功场景：向后兼容字段 + latency_ms
    with (
        patch("backend.api.routes.config.get_config_service", return_value=cfg_service),
        patch.object(
            AIProviderManager,
            "dispatch_request",
            new=AsyncMock(
                return_value={
                    "choices": [{"message": {"content": "test ok"}}],
                    "model": "claude-sonnet-4-20250514",
                }
            ),
        ),
    ):
        resp = await run_ai_connection_test(current_user=object())  # type: ignore[arg-type]

    assert isinstance(resp, AITestResponse)
    assert resp.success is True
    assert resp.model_used == "claude-sonnet-4-20250514"
    assert isinstance(resp.latency_ms, int)
    assert resp.latency_ms >= 0
    assert resp.error_summary is None

    # 失败场景：错误中混入主/备全部密钥，必须全部脱敏
    with (
        patch("backend.api.routes.config.get_config_service", return_value=cfg_service),
        patch.object(
            AIProviderManager,
            "dispatch_request",
            new=AsyncMock(
                side_effect=RuntimeError(
                    f"boom primary={primary_secret} fallback={fallback_secret}"
                )
            ),
        ),
    ):
        err_resp = await run_ai_connection_test(current_user=object())  # type: ignore[arg-type]

    assert err_resp.success is False
    assert primary_secret not in err_resp.message
    assert fallback_secret not in err_resp.message
    assert err_resp.error_summary is not None
    assert primary_secret not in err_resp.error_summary
    assert fallback_secret not in err_resp.error_summary
    assert isinstance(err_resp.latency_ms, int)


def test_fallback_provider_type_roundtrips_through_redacted_get_and_save(
    cfg_service: ConfigService,
):
    from backend.services import config_workflows

    assert cfg_service.save_ai_config(
        api_key="sk-primary-openai-1234",
        base_url="https://api.openai.com/v1",
        model="gpt-5-nano",
        provider="openai",
        fallback_providers=[
            {
                "id": "fb-anth",
                "provider": "anthropic",
                "base_url": "https://api.anthropic.com/v1",
                "model": "claude-sonnet-4-20250514",
                "api_key": "sk-ant-fallback-9999",
            }
        ],
    )

    with patch(
        "backend.services.config_workflows.get_config_service", return_value=cfg_service
    ):
        redacted = config_workflows.read_redacted_ai_config()

    assert len(redacted["fallback_providers"]) == 1
    fb_redacted = redacted["fallback_providers"][0]
    assert fb_redacted["provider"] == "anthropic"
    assert "api_key" not in fb_redacted

    # 按前端方式回传（api_key 留空，原样回传 id/provider/base_url/model）
    assert cfg_service.save_ai_config(
        api_key=None,
        base_url=redacted["base_url"],
        model="gpt-5-mini",
        provider=redacted["provider"],
        fallback_providers=[
            {
                "id": fb_redacted["id"],
                "provider": fb_redacted["provider"],
                "base_url": fb_redacted["base_url"],
                "model": fb_redacted["model"],
            }
        ],
    )

    reloaded = cfg_service.get_ai_config()
    assert reloaded is not None
    assert reloaded["fallback_providers"][0]["provider"] == "anthropic"
    assert reloaded["fallback_providers"][0]["api_key"] == "sk-ant-fallback-9999"
