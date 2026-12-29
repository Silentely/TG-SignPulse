"""AI 配置接口扩展、同 provider 换 Base URL 清密与测试响应兼容性测试。"""

from __future__ import annotations

import json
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


@pytest.mark.asyncio
async def test_reply_ai_only_save_d1_and_delete_isolation(
    cfg_service: ConfigService, monkeypatch: pytest.MonkeyPatch
):
    from backend.api.routes.config import (
        AITestRequest,
        ReplyAIConfigRequest,
    )
    from backend.api.routes.config import (
        delete_ai_config as route_delete_ai_config,
    )
    from tg_signer.ai_tools import AITools, OpenAIConfigManager

    # 1. 主 AI 仅由环境变量提供时，仍可独立保存 reply_ai
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-primary-secret-1111")
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        save_ai_config(
            AIConfigRequest(
                reply_ai=ReplyAIConfigRequest(
                    enabled=True,
                    provider="cloudflare",
                    cloudflare_account_id="0123456789abcdef0123456789abcdef",
                    api_key="cf-reply-secret-2222",
                    model="@cf/qwen/qwen3.8-27b",
                )
            ),
            current_user=object(),  # type: ignore[arg-type]
        )
    assert cfg_service.get_ai_config() is None
    reply_saved = cfg_service.get_reply_ai_config()
    assert reply_saved is not None
    assert reply_saved["enabled"] is True
    assert reply_saved["provider"] == "cloudflare"
    assert reply_saved["api_key"] == "cf-reply-secret-2222"

    # 2. D1：Cloudflare 更换 Account ID 且未填新 Token 必须拒绝（即使 enabled=False）
    with pytest.raises(ValueError, match="AI_KEY_REQUIRED_ON_BASE_URL_CHANGE"):
        cfg_service.save_ai_config(
            reply_ai={
                "enabled": False,
                "provider": "cloudflare",
                "cloudflare_account_id": "fedcba9876543210fedcba9876543210",
                "model": "@cf/qwen/qwen3.8-27b",
            }
        )

    # 3. 省略 reply_ai 保存主 AI 时，完整保留磁盘 reply_ai
    assert cfg_service.save_ai_config(
        api_key="sk-disk-primary-3333",
        base_url="https://api.openai.com/v1",
        model="gpt-5-nano",
        provider="openai",
    )
    # D1：回传与默认值等价的 URL 只改模型不应误报
    assert cfg_service.save_ai_config(
        api_key=None,
        base_url="https://api.openai.com/v1/",
        model="gpt-5-mini",
        provider="openai",
    )
    assert cfg_service.get_reply_ai_config()["api_key"] == "cf-reply-secret-2222"

    # 4. target="reply" 对 Cloudflare 走无图纯文本探测（image is None）
    cf_query = AsyncMock(return_value="test ok")
    with (
        patch("backend.api.routes.config.get_config_service", return_value=cfg_service),
        patch(
            "tg_signer.ai_protocols.validate_ai_endpoint_url",
            side_effect=lambda u, **_: u,
        ),
        patch.object(AITools, "_cloudflare_vision_query", cf_query),
    ):
        resp = await run_ai_connection_test(
            request=AITestRequest(target="reply"),
            current_user=object(),  # type: ignore[arg-type]
        )
    assert resp.success is True
    assert cf_query.await_count == 1
    assert cf_query.await_args.args[0] is None

    # 5. 关闭 enabled=False 保留密文，再删除主配置仍保留 reply_ai
    assert cfg_service.save_ai_config(
        reply_ai={"enabled": False, "provider": "cloudflare"}
    )
    assert cfg_service.get_reply_ai_config()["api_key"] == "cf-reply-secret-2222"
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        route_delete_ai_config(target="primary", current_user=object())  # type: ignore[arg-type]
    assert cfg_service.get_ai_config() is None
    assert cfg_service.get_reply_ai_config()["api_key"] == "cf-reply-secret-2222"
    # 删除 reply 后文件完全清空
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        route_delete_ai_config(target="reply", current_user=object())  # type: ignore[arg-type]
    assert not OpenAIConfigManager(cfg_service.workdir).get_config_file().exists()


@pytest.mark.asyncio
async def test_reply_ai_test_fail_closed_and_accepts_empty_body(
    cfg_service: ConfigService, monkeypatch: pytest.MonkeyPatch
):
    from backend.api.routes.config import AITestRequest

    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-primary-secret-9999")
    cfg_path = cfg_service.workdir / ".openai_config.json"
    cfg_path.write_text(
        '{"reply_ai": {"enabled": true, "provider": "openai", "api_key": "plain-not-fernet"}}',
        encoding="utf-8",
    )
    with patch(
        "backend.api.routes.config.get_config_service", return_value=cfg_service
    ):
        resp = await run_ai_connection_test(
            request=AITestRequest(target="reply"),
            current_user=object(),  # type: ignore[arg-type]
        )
    assert resp.success is False
    assert "sk-env-primary-secret-9999" not in resp.message

    # 空 body 默认 target="primary" 保持兼容
    with (
        patch("backend.api.routes.config.get_config_service", return_value=cfg_service),
        patch.object(
            cfg_service,
            "test_ai_connection",
            AsyncMock(return_value={"success": True, "message": "ok"}),
        ) as mocked,
    ):
        ok_resp = await run_ai_connection_test(request=None, current_user=object())  # type: ignore[arg-type]
    assert ok_resp.success is True
    mocked.assert_awaited_once_with(target="primary")


def test_reply_ai_corrupt_metadata_blocks_d1_clear_url_and_enabled_semantics(
    cfg_service: ConfigService,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.routes.config import router as config_router
    from backend.core.auth import get_current_user
    from tg_signer.security import encrypt_secret

    cfg_path = cfg_service.workdir / ".openai_config.json"
    # 1. 元数据损坏（allow_private_endpoints 为字符串）且无新 Key -> D1 阻断，不复用旧密文
    cfg_path.write_text(
        json.dumps(
            {
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "base_url": "https://old.example/v1",
                    "model": "old-model",
                    "allow_private_endpoints": "false",
                    "api_key": encrypt_secret("sk-old-reply"),
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="AI_KEY_REQUIRED_ON_BASE_URL_CHANGE"):
        cfg_service.save_ai_config(
            reply_ai={
                "enabled": True,
                "provider": "openai",
                "base_url": "https://new.example/v1",
                "model": "new-model",
            }
        )

    # 2. 合法保存自定义 URL -> 清空 base_url="" 不带新 Key 被 D1 阻断；带新 Key 清空为 None
    assert cfg_service.save_ai_config(
        reply_ai={
            "enabled": True,
            "provider": "openai",
            "base_url": "https://custom.example/v1",
            "model": "custom-model",
            "api_key": "sk-custom-reply-1111",
            "allow_private_endpoints": False,
        }
    )
    # 局部更新省略 enabled 保留原 True
    assert cfg_service.save_ai_config(reply_ai={"model": "custom-model-v2"})
    assert cfg_service.get_reply_ai_config()["enabled"] is True
    assert cfg_service.get_reply_ai_config()["model"] == "custom-model-v2"

    with pytest.raises(ValueError, match="AI_KEY_REQUIRED_ON_BASE_URL_CHANGE"):
        cfg_service.save_ai_config(
            reply_ai={"enabled": True, "provider": "openai", "base_url": ""}
        )
    assert cfg_service.save_ai_config(
        reply_ai={
            "enabled": True,
            "provider": "openai",
            "base_url": "",
            "api_key": "sk-official-reply-2222",
        }
    )
    assert cfg_service.get_reply_ai_config()["base_url"] is None

    # 3. 首次创建 reply_ai 缺少 enabled -> HTTP 400
    cfg_path.unlink()
    app = FastAPI()
    app.include_router(config_router, prefix="/api/config")
    app.dependency_overrides[get_current_user] = lambda: object()
    with (
        patch("backend.api.routes.config.get_config_service", return_value=cfg_service),
        patch.object(
            cfg_service,
            "test_ai_connection",
            AsyncMock(return_value={"success": True, "message": "ok"}),
        ) as mocked_test,
    ):
        client = TestClient(app)
        bad_create = client.post(
            "/api/config/ai",
            json={"reply_ai": {"provider": "openai", "api_key": "sk-new"}},
        )
        assert bad_create.status_code == 400

        # 真实 HTTP 空 body POST /api/config/ai/test 兼容
        empty_test = client.post("/api/config/ai/test")
        assert empty_test.status_code == 200
        mocked_test.assert_awaited_once_with(target="primary")

        # 4. 损坏 JSON：target=primary 返回 400，target=all 可删除恢复
        cfg_path.write_text("{corrupt-json", encoding="utf-8")
        del_primary = client.delete("/api/config/ai?target=primary")
        assert del_primary.status_code == 400
        assert cfg_path.exists()
        del_all = client.delete("/api/config/ai?target=all")
        assert del_all.status_code == 200
        assert not cfg_path.exists()


def test_save_ai_config_reads_primary_snapshot_inside_lock(
    cfg_service: ConfigService, monkeypatch: pytest.MonkeyPatch
):
    """即使并发方在锁前已轮换主 Key，save_ai_config 也必须使用锁内最新快照而不得写回旧 Key。"""
    import tg_signer.ai_tools as ai_tools_mod
    from tg_signer.security import encrypt_secret

    assert cfg_service.save_ai_config(
        api_key="sk-old-primary-1111",
        base_url="https://api.openai.com/v1",
        model="gpt-5-nano",
        provider="openai",
    )
    orig_update = ai_tools_mod.update_ai_config_file
    rotated = {"done": False}

    def interleaving_update(config_file, updater):
        if not rotated["done"]:
            rotated["done"] = True
            # 在外层进入锁前模拟另一请求已完成主 Key 轮换
            orig_update(
                config_file,
                lambda raw: {
                    **raw,
                    "api_key": encrypt_secret("sk-rotated-primary-2222"),
                },
            )
        return orig_update(config_file, updater)

    monkeypatch.setattr(ai_tools_mod, "update_ai_config_file", interleaving_update)
    assert cfg_service.save_ai_config(
        api_key=None,
        base_url="https://api.openai.com/v1",
        model="gpt-5-mini",
        provider="openai",
    )
    assert cfg_service.get_ai_config()["api_key"] == "sk-rotated-primary-2222"
    assert cfg_service.get_ai_config()["model"] == "gpt-5-mini"
