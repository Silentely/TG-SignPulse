"""SEC-2 导出/模板分享/导入插件凭据（secret_token、webhook_url）脱敏回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backend.services.config_mixins import (
    _drop_masked_secret_fields,
    _scrub_export_secrets,
)
from backend.services.sign_task_templates import export_template_payload


def _webhook_pusher_task_config() -> dict:
    return {
        "name": "webhook_task",
        "account_name": "acc1",
        "sign_at": "0 8 * * *",
        "chats": [
            {
                "chat_id": -100123456,
                "actions": [
                    {
                        "action": 9,
                        "plugin_name": "webhook_pusher",
                        "params": {
                            "webhook_url": "https://user:superpass@hooks.example.com/notify?token=query-secret-999",
                            "secret_token": "bearer-secret-token-xyz",
                            "custom_message": "daily sign ok",
                        },
                    },
                    {
                        "action": 9,
                        "plugin_name": "webhook_pusher",
                        "params": {
                            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/feishu-hook-secret-abc",
                            "secret_token": "feishu-bearer-987",
                        },
                    },
                ],
            }
        ],
    }


@pytest.fixture
def seeded_webhook_service(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    from backend.core import config as config_module
    from backend.services.config import get_config_service

    config_module.get_settings.cache_clear()
    svc = get_config_service()
    svc.save_sign_config("webhook_task", _webhook_pusher_task_config())
    return svc


def test_scrub_export_secrets_redacts_nested_webhook_pusher_params():
    scrubbed = _scrub_export_secrets(_webhook_pusher_task_config())
    dumped = json.dumps(scrubbed, ensure_ascii=False)
    for leaked in (
        "superpass",
        "query-secret-999",
        "bearer-secret-token-xyz",
        "feishu-hook-secret-abc",
        "feishu-bearer-987",
    ):
        assert leaked not in dumped

    p0 = scrubbed["chats"][0]["actions"][0]["params"]
    assert p0["secret_token"] == "***MASKED***"
    assert "***:***@hooks.example.com" in p0["webhook_url"]
    assert "token=***MASKED***" in p0["webhook_url"]
    assert p0["custom_message"] == "daily sign ok"

    p1 = scrubbed["chats"][0]["actions"][1]["params"]
    assert p1["secret_token"] == "***MASKED***"
    assert p1["webhook_url"].endswith("/***MASKED***")


def test_single_task_and_full_export_redact_webhook_pusher(seeded_webhook_service):
    single = seeded_webhook_service.export_sign_task(
        "webhook_task", account_name="acc1"
    )
    assert single is not None
    full = seeded_webhook_service.export_all_configs()
    for payload in (single, full):
        for leaked in (
            "superpass",
            "query-secret-999",
            "bearer-secret-token-xyz",
            "feishu-hook-secret-abc",
            "feishu-bearer-987",
        ):
            assert leaked not in payload


def test_template_share_export_strips_secret_token_and_webhook_url():
    template = {
        "name": "webhook_tpl",
        "description": "tpl",
        "fields": {
            "sign_at": "0 8 * * *",
            "chats": _webhook_pusher_task_config()["chats"],
        },
    }
    exported = export_template_payload(template)
    dumped = json.dumps(exported, ensure_ascii=False)
    for leaked in (
        "superpass",
        "query-secret-999",
        "bearer-secret-token-xyz",
        "feishu-hook-secret-abc",
        "feishu-bearer-987",
    ):
        assert leaked not in dumped
    p0 = exported["fields"]["chats"][0]["actions"][0]["params"]
    assert "secret_token" not in p0
    assert "webhook_url" not in p0
    assert p0["custom_message"] == "daily sign ok"


def test_drop_masked_secret_fields_drops_masked_webhook_pusher_fields():
    scrubbed = _scrub_export_secrets(_webhook_pusher_task_config())
    cleaned = _drop_masked_secret_fields(scrubbed)
    p0 = cleaned["chats"][0]["actions"][0]["params"]
    assert "secret_token" not in p0
    assert "webhook_url" not in p0
    assert p0["custom_message"] == "daily sign ok"

    p1 = cleaned["chats"][0]["actions"][1]["params"]
    assert "secret_token" not in p1
    assert "webhook_url" not in p1


def test_import_single_and_all_do_not_persist_masked_webhook_credentials(
    seeded_webhook_service,
):
    single = seeded_webhook_service.export_sign_task(
        "webhook_task", account_name="acc1"
    )
    assert single is not None
    ok = seeded_webhook_service.import_sign_task(
        single, task_name="webhook_task", account_name="acc1"
    )
    assert ok is True
    stored = seeded_webhook_service.get_sign_config("webhook_task", account_name="acc1")
    dumped = json.dumps(stored, ensure_ascii=False)
    assert "***MASKED***" not in dumped
    p0 = stored["chats"][0]["actions"][0]["params"]
    assert "secret_token" not in p0
    assert "webhook_url" not in p0
    assert p0["custom_message"] == "daily sign ok"
