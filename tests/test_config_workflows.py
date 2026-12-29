"""Configuration application and HTTP contracts."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes.config import router
from backend.core.auth import get_current_user
from backend.services.config import get_config_service


@pytest.fixture
def config_client(isolated_env, monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "OPENAI_FALLBACK_PROVIDERS",
    ):
        monkeypatch.delenv(name, raising=False)
    app = FastAPI()
    app.include_router(router, prefix="/api/config")
    app.dependency_overrides[get_current_user] = lambda: object()
    return TestClient(app)


@pytest.fixture
def task_hooks(monkeypatch):
    from backend import scheduler
    from backend.services import keyword_monitor, sign_tasks

    cache = Mock()
    sync = AsyncMock()
    restart = AsyncMock()
    monkeypatch.setattr(
        sign_tasks,
        "get_sign_task_service",
        lambda: SimpleNamespace(invalidate_tasks_cache=cache),
    )
    monkeypatch.setattr(scheduler, "sync_jobs", sync)
    monkeypatch.setattr(
        keyword_monitor,
        "get_keyword_monitor_service",
        lambda: SimpleNamespace(restart_from_tasks=restart),
    )
    return SimpleNamespace(cache=cache, sync=sync, restart=restart)


def test_import_all_clears_task_cache_once(config_client, task_hooks):
    response = config_client.post(
        "/api/config/import/all",
        json={"config_json": json.dumps({"signs": {"demo": {"chats": []}}})},
    )
    assert response.status_code == 200
    assert response.json() == {
        "signs_imported": 1,
        "signs_skipped": 0,
        "monitors_imported": 0,
        "monitors_skipped": 0,
        "settings_imported": 0,
        "settings_skipped": 0,
        "errors": [],
        "warnings": [],
        "message": "sign tasks imported: 1; scheduler synced",
    }
    task_hooks.cache.assert_called_once_with()
    task_hooks.sync.assert_awaited_once_with()
    task_hooks.restart.assert_awaited_once_with()


def test_import_all_keeps_scheduler_error_http_contract(config_client, task_hooks):
    task_hooks.sync.side_effect = RuntimeError("unavailable")
    response = config_client.post("/api/config/import/all", json={"config_json": "{}"})

    assert response.status_code == 500
    assert response.json() == {"detail": "CONFIG_IMPORT_FAILED"}
    task_hooks.restart.assert_not_awaited()


def test_import_all_preserves_partial_result_messages(config_client, task_hooks):
    task_hooks.restart.side_effect = RuntimeError("monitor restart failure")
    payload = {
        "signs": {
            "valid": {"chats": []},
            "invalid": ["not a task"],
        },
        "settings": {"ai": {"api_key": "MASKED"}},
    }
    response = config_client.post(
        "/api/config/import/all", json={"config_json": json.dumps(payload)}
    )

    assert response.status_code == 200
    result = response.json()
    assert result["errors"] == ["Failed to import sign task (invalid entry): invalid"]
    assert result["warnings"] == [
        "AI api_key is masked in export; kept existing key on server"
    ]
    assert (
        result["message"] == "sign tasks imported: 1; settings skipped: 1; warnings: 1"
    )
    task_hooks.restart.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_settings_change_schedules_sync_without_waiting(
    isolated_env, monkeypatch
):
    from backend import scheduler
    from backend.services.config_workflows import save_global_settings

    synced = asyncio.Event()

    async def sync_jobs():
        synced.set()
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr(scheduler, "sync_jobs", sync_jobs)
    assert save_global_settings({"sign_interval": 91})
    await asyncio.sleep(0)
    assert not synced.is_set()
    assert save_global_settings({"timezone": "UTC"})
    assert not synced.is_set()
    await asyncio.wait_for(synced.wait(), timeout=1)


def test_single_import_and_delete_keep_runtime_sync_contract(config_client, task_hooks):
    response = config_client.post(
        "/api/config/import/sign",
        json={
            "config_json": json.dumps({"config": {"chats": []}}),
            "task_name": " demo ",
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "task_name": "demo",
        "message": "Task demo imported",
    }
    task_hooks.cache.assert_called_once_with()
    task_hooks.sync.assert_awaited_once_with()
    task_hooks.restart.assert_awaited_once_with()

    task_hooks.cache.reset_mock()
    task_hooks.sync.reset_mock()
    task_hooks.restart.reset_mock()
    response = config_client.delete("/api/config/sign/demo")
    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Task demo deleted"}
    task_hooks.cache.assert_called_once_with()
    task_hooks.sync.assert_awaited_once_with()
    task_hooks.restart.assert_not_awaited()
    assert config_client.delete("/api/config/sign/demo").json() == {
        "detail": "TASK_NOT_FOUND",
    }


@pytest.mark.parametrize(
    ("config_json", "expected"),
    [(" ", "CONFIG_JSON_EMPTY"), ("{}", "TASK_CONFIG_INVALID")],
)
def test_invalid_single_import_does_not_sync(
    config_client, task_hooks, config_json, expected
):
    response = config_client.post(
        "/api/config/import/sign", json={"config_json": config_json}
    )
    assert response.status_code == 400
    assert response.json() == {"detail": expected}
    task_hooks.cache.assert_not_called()
    task_hooks.sync.assert_not_awaited()


def test_single_import_does_not_expose_unwritable_path(config_client, monkeypatch):
    service = get_config_service()
    import_checks = Mock(return_value=False)
    from backend.services import config_workflows

    monkeypatch.setattr(config_workflows, "is_writable_dir", import_checks)
    response = config_client.post("/api/config/import/sign", json={"config_json": "{}"})
    assert response.status_code == 503
    assert response.json() == {"detail": "DATA_DIR_NOT_WRITABLE"}
    import_checks.assert_called_once_with(service.signs_dir)


def test_single_import_rejects_unsafe_action_regex(config_client, task_hooks):
    config = {
        "chats": [
            {"actions": [{"action": 8, "match_mode": "regex", "keywords": r"^(a+)+$"}]}
        ]
    }
    response = config_client.post(
        "/api/config/import/sign",
        json={"config_json": json.dumps({"config": config}), "task_name": "unsafe"},
    )

    assert response.status_code == 400
    assert "灾难性回溯风险" in response.json()["detail"]
    assert not (get_config_service().signs_dir / "unsafe").exists()
    task_hooks.cache.assert_not_called()
    task_hooks.sync.assert_not_awaited()


def test_bot_send_failure_redacts_error_details(config_client, monkeypatch):
    from backend.services import push_notifications

    get_config_service().save_global_settings(
        {
            "telegram_bot_token": "123:abc",
            "telegram_bot_chat_id": "42",
            "telegram_bot_message_thread_id": 21,
        }
    )
    send = AsyncMock(side_effect=RuntimeError("must stay private"))
    monkeypatch.setattr(push_notifications, "send_telegram_bot_message", send)
    response = config_client.post("/api/config/bot/test", json={"message": "x" * 4000})

    assert response.status_code == 200
    assert response.json() == {"success": False, "message": "发送失败: RuntimeError"}
    send.assert_awaited_once_with(
        bot_token="123:abc", chat_id="42", text="x" * 3900, message_thread_id=21
    )


def test_settings_hide_secrets_and_keep_presence_flags(config_client):
    response = config_client.post(
        "/api/config/settings",
        json={"telegram_bot_token": "123:abc", "webdav_password": "masked-example"},
    )
    assert response.status_code == 200
    assert response.json() == {"success": True, "message": "Global settings saved"}

    settings = config_client.get("/api/config/settings").json()
    for field in ("telegram_bot_token", "webdav_password"):
        assert settings[field] is None
        assert settings[f"{field}_set"] is True
    assert settings["global_proxy_set"] is False


def test_ai_config_preserves_redacted_provider_shape(config_client, monkeypatch):
    service = get_config_service()
    monkeypatch.setattr(service, "get_ai_config", lambda: None)
    assert config_client.get("/api/config/ai").json()["has_config"] is False

    cf_id = "a" * 28 + "bbbb"
    base_url = f"https://example.test/accounts/{cf_id}/ai"
    dummy_main_key = "u" * 16
    dummy_fallback_key = "v" * 14
    config = {
        "api_key": dummy_main_key,
        "provider": "cloudflare",
        "cloudflare_account_id": cf_id,
        "base_url": base_url,
        "model": "model",
        "fallback_providers": [
            {"base_url": base_url, "model": "fallback", "api_key": dummy_fallback_key},
            {"id": "secondary", "base_url": None, "model": "other"},
        ],
    }
    monkeypatch.setattr(service, "get_ai_config", lambda: config)
    response = config_client.get("/api/config/ai")
    assert response.status_code == 200
    assert cf_id not in response.text
    assert dummy_main_key not in response.text
    assert dummy_fallback_key not in response.text

    from tg_signer.ai_tools import ai_endpoint_fingerprint

    settings = response.json()
    assert settings["endpoint_fingerprint"] == ai_endpoint_fingerprint(config)
    assert settings["endpoint_fingerprint"] != ai_endpoint_fingerprint(settings)
    assert settings["cloudflare_account_id_masked"] == "aaaa" + "*" * 24 + "bbbb"
    assert settings["base_url"] == "https://example.test/accounts/aaaa****bbbb/ai"
    assert settings["fallback_providers"][0]["base_url"] == settings["base_url"]
    assert (
        settings["fallback_providers"][0]["api_key_masked"] == "vvvv" + "*" * 6 + "vvvv"
    )
    assert settings["fallback_providers"][1]["api_key_masked"] is None


@pytest.mark.parametrize("with_disk_config", [False, True])
def test_ai_config_uses_effective_environment_endpoint(
    config_client, monkeypatch, tmp_path, with_disk_config
):
    from tg_signer.ai_tools import OpenAIConfigManager
    from tg_signer.core.ai_group_reply import confirmation_matches

    disk_config = {
        "api_key": "disk-secret",
        "provider": "cloudflare",
        "base_url": "https://disk.example/v1",
        "model": "disk-model",
    }
    monkeypatch.setattr(
        get_config_service(),
        "get_ai_config",
        lambda: disk_config if with_disk_config else None,
    )
    env_key = "environment-secret-key"
    monkeypatch.setenv("OPENAI_API_KEY", env_key)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env.example/v1?tenant=active")
    monkeypatch.setenv("OPENAI_MODEL", "environment-model")
    monkeypatch.setenv(
        "OPENAI_FALLBACK_PROVIDERS",
        json.dumps(
            [{"base_url": "https://fallback.example/v1", "api_key": "shortkey"}]
        ),
    )
    response = config_client.get("/api/config/ai")
    assert response.status_code == 200
    settings = response.json()
    assert settings["has_config"]
    assert settings["provider"] == "openai"
    assert settings["model"] == "environment-model"
    assert settings["base_url"] == "https://env.example/v1?tenant=active"
    assert settings["api_key_masked"] == "envi" + "*" * (len(env_key) - 8) + "-key"
    assert env_key not in response.text
    assert "shortkey" not in response.text
    assert settings["fallback_providers"][0]["api_key_masked"] == "****"
    assert "disk-secret" not in response.text
    assert confirmation_matches(
        OpenAIConfigManager(tmp_path).load_config(),
        -100123,
        confirmed_provider=settings["provider"],
        confirmed_model=settings["model"],
        confirmed_endpoint_fingerprint=settings["endpoint_fingerprint"],
        confirmed_chat_id=-100123,
    )


def test_ai_config_reports_effective_defaults(config_client, monkeypatch):
    from tg_signer.ai_tools import DEFAULT_MODEL, ai_endpoint_fingerprint

    monkeypatch.setattr(
        get_config_service(), "get_ai_config", lambda: {"api_key": "disk-secret"}
    )
    settings = config_client.get("/api/config/ai").json()
    assert settings["provider"] == "openai"
    assert settings["model"] == DEFAULT_MODEL
    assert settings["base_url"] == "https://api.openai.com/v1"
    assert settings["endpoint_fingerprint"] == ai_endpoint_fingerprint(settings)
    assert settings["effective_reply_ai"]["source"] == "primary"
    assert (
        settings["effective_reply_ai"]["endpoint_fingerprint"]
        == settings["endpoint_fingerprint"]
    )


def test_env_primary_and_disk_reply_ai_fail_closed(config_client, monkeypatch):
    from tg_signer.security import encrypt_secret

    service = get_config_service()
    cfg_path = service.workdir / ".openai_config.json"
    monkeypatch.setenv("OPENAI_API_KEY", "env-primary-secret-1234")
    monkeypatch.setenv("OPENAI_MODEL", "env-vision-model")

    # 1. 磁盘 reply_ai 启用且有效时，GET 同时展示 env 主 AI 和独立生效的 reply AI
    cfg_path.write_text(
        json.dumps(
            {
                "api_key": "fernet:default:corrupt-primary-key",
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "base_url": "https://user:pass@reply.example/v1?api_key=leak&tenant=1",
                    "model": "reply-model",
                    "api_key": encrypt_secret("reply-secret-5678"),
                    "allow_private_endpoints": False,
                },
            }
        ),
        encoding="utf-8",
    )
    resp = config_client.get("/api/config/ai")
    assert resp.status_code == 200
    data = resp.json()
    assert data["primary_source"] == "env"
    assert data["model"] == "env-vision-model"
    assert data["reply_ai"]["enabled"] is True
    assert data["reply_ai"]["has_config"] is True
    assert "user:pass" not in resp.text
    assert "api_key=leak" not in resp.text
    assert "reply-secret-5678" not in resp.text
    assert data["effective_reply_ai"]["source"] == "reply"
    assert data["effective_reply_ai"]["has_config"] is True
    assert data["effective_reply_ai"]["model"] == "reply-model"
    assert data["effective_reply_ai"]["endpoint_fingerprint"]

    # 2. reply_ai enabled 非布尔值 / 明文 Key / 文件损坏均 Fail-Closed（绝不回退 env）
    for raw_text in (
        json.dumps({"reply_ai": {"enabled": "true"}}),
        json.dumps(
            {
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "api_key": "sk-plaintext-not-allowed",
                }
            }
        ),
        "{broken-json",
    ):
        cfg_path.write_text(raw_text, encoding="utf-8")
        from tg_signer.ai_tools import invalidate_ai_config_cache

        invalidate_ai_config_cache(cfg_path)
        bad = config_client.get("/api/config/ai").json()
        assert bad["effective_reply_ai"]["source"] == "reply"
        assert bad["effective_reply_ai"]["has_config"] is False
        assert bad["effective_reply_ai"]["endpoint_fingerprint"] == ""


def test_telegram_panel_keeps_saved_hash_and_masks_it_on_read(config_client):
    response = config_client.post("/api/config/telegram", json={"api_id": "23456"})
    assert response.status_code == 400
    assert response.json() == {"detail": "API_CREDENTIALS_PAIR_REQUIRED"}

    response = config_client.post(
        "/api/config/telegram", json={"api_id": "invalid", "api_hash": "example-hash"}
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "API_ID_INVALID"}

    response = config_client.post(
        "/api/config/telegram", json={"api_id": "23456", "api_hash": "example-hash"}
    )
    assert response.status_code == 200
    credentials = config_client.get("/api/config/telegram").json()
    assert credentials["api_hash"] == "exam****hash"
    assert credentials["has_api_hash"] is True

    response = config_client.post(
        "/api/config/telegram",
        json={"api_id": "23456", "api_hash": credentials["api_hash"]},
    )
    assert response.status_code == 200
    assert (
        get_config_service().get_telegram_config()["configured_api_hash"]
        == "example-hash"
    )


def test_keyword_safety_respects_match_mode_and_regex_commas():
    from backend.utils.keyword_patterns import (
        action_has_unsafe_keyword_regex,
        validate_action_regex_safety,
    )

    assert action_has_unsafe_keyword_regex(None) is False
    validate_action_regex_safety(None)
    validate_action_regex_safety({"match_mode": "contains", "keywords": ["^(a+)+$"]})
    validate_action_regex_safety({"match_mode": "regex", "keywords": "^a{1,2}$"})
    with pytest.raises(ValueError, match="灾难性回溯风险"):
        validate_action_regex_safety(
            {"match_mode": "regex", "keywords": ["^a{1,2}$", "^(a+)+$"]}
        )
