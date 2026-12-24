"""全局敏感设置落盘加密测试。

覆盖 `.global_settings.json` 敏感字段的 Fernet 加密落盘、透明读取/迁移、
掩码与清除语义、解密失败降级、导出/导入与备份兼容等契约。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import stat
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from backend.services.config import ConfigService
from backend.services.config_workflows import read_redacted_global_settings
from backend.services.global_settings_secrets import GLOBAL_SETTINGS_SECRET_FIELDS

# 每个敏感字段使用可区分的明文，便于断言磁盘/导出中不残留明文
ALL_SECRETS = {
    "telegram_bot_token": "123456:AA-section-bot-token",
    "webdav_password": "webdav-pass-9876",
    "wecom_webhook_url": (
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=wecom-secret-key"
    ),
    "feishu_webhook_url": (
        "https://open.feishu.cn/open-apis/bot/v2/hook/feishu-secret-key"
    ),
    "dingtalk_webhook_url": (
        "https://oapi.dingtalk.com/robot/send?access_token=ding-secret-key"
    ),
    "discord_webhook_url": (
        "https://discord.com/api/webhooks/1234567890/discord-secret-key"
    ),
    "server_chan_send_key": "SCT-SECRET-KEY-123",
    "bark_url": "https://api.day.app/bark-device-key/title",
    "custom_url": "https://example.com/notify?token=custom-secret-key",
    "apprise_urls": "https://hooks.example.com/notify?token=apprise-secret-key",
    "global_proxy": "socks5://proxy-user:proxy-secret-pass@127.0.0.1:1080",
}

# 明文里可唯一定位各字段的敏感子串
SECRET_NEEDLES = (
    "AA-section-bot-token",
    "webdav-pass-9876",
    "wecom-secret-key",
    "feishu-secret-key",
    "ding-secret-key",
    "discord-secret-key",
    "SCT-SECRET-KEY-123",
    "bark-device-key",
    "custom-secret-key",
    "apprise-secret-key",
    "proxy-secret-pass",
)


def _auth_headers() -> dict:
    from backend.core.auth import create_access_token

    token = create_access_token(
        {"sub": "admin"},
        expires_delta=timedelta(hours=1),
    )
    return {"Authorization": f"Bearer {token}"}


def _raw_file(service: ConfigService) -> Path:
    return Path(service._get_global_settings_file())


def _read_raw(service: ConfigService) -> dict:
    return json.loads(_raw_file(service).read_text(encoding="utf-8"))


class TestGlobalSettingsEncryptionAtRest:
    def test_save_encrypts_all_sensitive_fields(self, isolated_env: Path):
        service = ConfigService()
        assert service.save_global_settings({**ALL_SECRETS, "log_retention_days": 21})

        settings_file = _raw_file(service)
        raw_text = settings_file.read_text(encoding="utf-8")
        raw = json.loads(raw_text)

        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert raw[field].startswith("fernet:"), f"{field} 应以密文落盘"
        for needle in SECRET_NEEDLES:
            assert needle not in raw_text, f"磁盘文件泄露明文: {needle}"
        assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
        assert raw["log_retention_days"] == 21

        stored = service.get_global_settings()
        for field, plaintext in ALL_SECRETS.items():
            assert stored[field] == plaintext, f"{field} 读取应返回明文"
        assert stored["log_retention_days"] == 21
        assert service.get_global_proxy() == ALL_SECRETS["global_proxy"]

        # 缓存保存明文而不是密文
        cached = service._global_settings_cache().get(str(settings_file))
        assert cached["telegram_bot_token"] == ALL_SECRETS["telegram_bot_token"]
        assert not str(cached["webdav_password"]).startswith("fernet:")

    def test_update_unrelated_save_mask_and_clear_semantics(self, isolated_env: Path):
        service = ConfigService()
        assert service.save_global_settings(dict(ALL_SECRETS))
        first_raw = _read_raw(service)
        old_token_cipher = first_raw["telegram_bot_token"]
        old_password_cipher = first_raw["webdav_password"]
        old_wecom_cipher = first_raw["wecom_webhook_url"]

        # 保存无关字段不应改动已有密文，也不得二次加密
        assert service.save_global_settings({"log_retention_days": 30})
        after_unrelated = _read_raw(service)
        assert after_unrelated["telegram_bot_token"] == old_token_cipher
        assert after_unrelated["webdav_password"] == old_password_cipher
        assert after_unrelated["wecom_webhook_url"] == old_wecom_cipher
        assert (
            service.get_global_settings()["telegram_bot_token"]
            == ALL_SECRETS["telegram_bot_token"]
        )

        # 修改：重新加密且可解出新值，不残留旧/新明文
        assert service.save_global_settings({"telegram_bot_token": "999:NEW-TOKEN"})
        modified_raw = _read_raw(service)
        assert modified_raw["telegram_bot_token"] != old_token_cipher
        assert modified_raw["telegram_bot_token"].startswith("fernet:")
        assert "999:NEW-TOKEN" not in _raw_file(service).read_text(encoding="utf-8")
        assert service.get_global_settings()["telegram_bot_token"] == "999:NEW-TOKEN"

        # 掩码占位（整值或路径段）不得覆盖真实凭据
        assert service.save_global_settings(
            {
                "webdav_password": "***MASKED***",
                "telegram_bot_token": "***",
                "wecom_webhook_url": (
                    "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=***MASKED***"
                ),
                "bark_url": "https://api.day.app/***MASKED***/title",
            }
        )
        masked_raw = _read_raw(service)
        assert masked_raw["webdav_password"] == old_password_cipher
        assert masked_raw["telegram_bot_token"] == modified_raw["telegram_bot_token"]
        assert masked_raw["wecom_webhook_url"] == old_wecom_cipher
        assert (
            service.get_global_settings()["wecom_webhook_url"]
            == ALL_SECRETS["wecom_webhook_url"]
        )
        assert service.get_global_settings()["bark_url"] == ALL_SECRETS["bark_url"]

        # 空串保持旧值
        assert service.save_global_settings({"wecom_webhook_url": ""})
        assert _read_raw(service)["wecom_webhook_url"] == old_wecom_cipher

        # None 显式清除（沿用既有归一化语义）
        assert service.save_global_settings(
            {"wecom_webhook_url": None, "global_proxy": None}
        )
        cleared_raw = _read_raw(service)
        assert cleared_raw.get("wecom_webhook_url") is None
        assert cleared_raw.get("global_proxy") is None
        cleared = service.get_global_settings()
        assert cleared["wecom_webhook_url"] is None
        assert cleared["global_proxy"] is None
        assert _read_raw(service)["webdav_password"] == old_password_cipher

    def test_full_snapshot_save_does_not_churn_or_clear_ciphertext(
        self, isolated_env: Path
    ):
        """整份设置回写（含所有 GET 默认键）不得重加密、二次加密或清掉凭据。"""
        service = ConfigService()
        assert service.save_global_settings(dict(ALL_SECRETS))
        before = _read_raw(service)

        full = dict(service.get_global_settings())
        full["log_retention_days"] = 25
        assert service.save_global_settings(full)
        after = _read_raw(service)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert after[field] == before[field], f"{field} 密文不应被改写"
        assert after["log_retention_days"] == 25
        loaded = service.get_global_settings()
        for field, plaintext in ALL_SECRETS.items():
            assert loaded[field] == plaintext

    def test_plaintext_with_fernet_prefix_is_encrypted_not_lost(
        self, isolated_env: Path
    ):
        """碰巧以 fernet: 开头的明文凭据仍须加密，不能原样落盘或读成 None。"""
        tricky = "fernet:my-actual-password"
        service = ConfigService()
        assert service.save_global_settings({"webdav_password": tricky})

        raw = _read_raw(service)
        assert raw["webdav_password"].startswith("fernet:")
        assert raw["webdav_password"] != tricky
        assert tricky not in _raw_file(service).read_text(encoding="utf-8")
        service.invalidate_global_settings_cache()
        assert service.get_global_settings()["webdav_password"] == tricky

    def test_legacy_plaintext_file_migrates_transparently(
        self, isolated_env: Path, monkeypatch
    ):
        service = ConfigService()
        settings_file = _raw_file(service)
        legacy = {
            **ALL_SECRETS,
            "log_retention_days": 9,
            "custom_keep": "unchanged",
        }
        settings_file.write_text(json.dumps(legacy), encoding="utf-8")
        settings_file.chmod(0o644)

        writes = []
        from backend.services import config as config_module

        real_write = config_module.write_json_atomic

        def spy_write(path, data):
            writes.append((Path(path), data))
            real_write(path, data)

        monkeypatch.setattr(config_module, "write_json_atomic", spy_write)

        loaded = service.get_global_settings()
        for field, plaintext in ALL_SECRETS.items():
            assert loaded[field] == plaintext
        assert loaded["log_retention_days"] == 9
        assert loaded["custom_keep"] == "unchanged"

        raw_text = settings_file.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert raw[field].startswith("fernet:")
        for needle in SECRET_NEEDLES:
            assert needle not in raw_text
        assert raw["log_retention_days"] == 9
        assert raw["custom_keep"] == "unchanged"
        assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
        assert writes and writes[-1][0] == settings_file
        # 原子写不应遗留临时文件
        leftovers = list(settings_file.parent.glob(".global_settings.json.tmp-*"))
        assert leftovers == []

    def test_external_plaintext_rewrite_migrates_after_cache_invalidation(
        self, isolated_env: Path
    ):
        service = ConfigService()
        service.save_global_settings({"telegram_bot_token": "111:FIRST"})
        first_cipher = _read_raw(service)["telegram_bot_token"]

        # 模拟外部进程写入旧明文
        _raw_file(service).write_text(
            json.dumps({"telegram_bot_token": "222:EXTERNAL"}),
            encoding="utf-8",
        )
        service.invalidate_global_settings_cache()
        assert service.get_global_settings()["telegram_bot_token"] == "222:EXTERNAL"
        second_raw = _read_raw(service)
        assert second_raw["telegram_bot_token"].startswith("fernet:")
        assert second_raw["telegram_bot_token"] != first_cipher
        assert "222:EXTERNAL" not in _raw_file(service).read_text(encoding="utf-8")

    def test_migration_write_failure_does_not_block_read(
        self, isolated_env: Path, monkeypatch
    ):
        service = ConfigService()
        settings_file = _raw_file(service)
        settings_file.write_text(
            json.dumps({"telegram_bot_token": "333:PLAINTEXT"}),
            encoding="utf-8",
        )

        def fail_write(path, data):
            return False

        monkeypatch.setattr(service, "_write_json_file", fail_write)
        loaded = service.get_global_settings()
        assert loaded["telegram_bot_token"] == "333:PLAINTEXT"
        # 写失败时磁盘仍保留旧明文，等待下次读取重试
        assert "333:PLAINTEXT" in settings_file.read_text(encoding="utf-8")

    def test_encryption_failure_refuses_to_write_plaintext(
        self, isolated_env: Path, monkeypatch
    ):
        def broken_encrypt(value):
            raise RuntimeError("secret key unavailable")

        monkeypatch.setattr(
            "tg_signer.security.encrypt_secret", broken_encrypt, raising=True
        )
        service = ConfigService()
        assert service.save_global_settings({"telegram_bot_token": "444:NOPE"}) is False
        settings_file = _raw_file(service)
        assert not settings_file.exists() or "444:NOPE" not in settings_file.read_text(
            encoding="utf-8"
        )
        assert service.get_global_settings()["telegram_bot_token"] != "444:NOPE"


class TestGlobalSettingsDecryptFailure:
    def test_wrong_key_degrades_to_unconfigured_and_preserves_ciphertext(
        self, isolated_env: Path, monkeypatch, caplog
    ):
        service = ConfigService()
        assert service.save_global_settings(
            {
                **ALL_SECRETS,
                "telegram_bot_notify_enabled": True,
                "telegram_bot_task_success_enabled": True,
                "telegram_bot_chat_id": "100",
                "log_retention_days": 12,
            }
        )
        before = _read_raw(service)
        cipher_snapshot = {f: before[f] for f in GLOBAL_SETTINGS_SECRET_FIELDS}

        monkeypatch.setenv("APP_SECRET_KEY", "a-different-secret-key")
        broken = ConfigService()
        with caplog.at_level(logging.WARNING, logger="backend.config"):
            settings = broken.get_global_settings()

        assert settings["log_retention_days"] == 12
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert settings[field] is None, f"{field} 解密失败应按未配置处理"
        assert "fernet:" not in json.dumps(settings)
        assert any("解密失败" in rec.message for rec in caplog.records)

        # 通知路径不会误发
        from backend.services.push_notifications import (
            dispatch_matrix_notification,
            send_task_success_notification,
        )

        with (
            patch(
                "backend.services.push_notifications.send_wecom_message",
                new_callable=AsyncMock,
            ) as wecom_m,
            patch(
                "backend.services.push_notifications.send_feishu_message",
                new_callable=AsyncMock,
            ) as feishu_m,
            patch(
                "backend.services.push_notifications.send_telegram_bot_message",
                new_callable=AsyncMock,
            ) as bot_m,
        ):
            import asyncio

            asyncio.run(
                dispatch_matrix_notification(
                    settings,
                    title="t",
                    fields=[("a", "b")],
                    channel_ids=["wecom", "feishu"],
                )
            )
            asyncio.run(
                send_task_success_notification(
                    settings, account_name="acc", task_name="task"
                )
            )
        wecom_m.assert_not_awaited()
        feishu_m.assert_not_awaited()
        bot_m.assert_not_awaited()

        # 保存无关字段：不崩溃、保留原密文、不二次加密
        assert broken.save_global_settings({"log_retention_days": 33})
        after = _read_raw(broken)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert after[field] == cipher_snapshot[field], f"{field} 原密文应保留"
        assert after["log_retention_days"] == 33

        # 整份设置回写（含 GET 返回的 None 字段）也不能把无法解密的密文清掉
        full_snapshot = dict(broken.get_global_settings())
        full_snapshot["log_retention_days"] = 34
        assert broken.save_global_settings(full_snapshot)
        after_full = _read_raw(broken)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert after_full[field] == cipher_snapshot[field], (
                f"{field} 整份回写后原密文应保留"
            )
        assert after_full["log_retention_days"] == 34

        # 恢复原密钥后仍可解出原凭据（证明未二次加密）
        monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-0123456789abcdef")
        restored = ConfigService().get_global_settings()
        for field, plaintext in ALL_SECRETS.items():
            assert restored[field] == plaintext

    def test_corrupted_ciphertext_tolerated_and_not_double_encrypted(
        self, isolated_env: Path, caplog
    ):
        service = ConfigService()
        assert service.save_global_settings(dict(ALL_SECRETS))
        raw = _read_raw(service)
        broken_token = "fernet:not-a-valid-fernet-token"
        raw["telegram_bot_token"] = broken_token
        raw["webdav_password"] = "fernet:corrupted"
        _raw_file(service).write_text(json.dumps(raw), encoding="utf-8")
        service.invalidate_global_settings_cache()

        with caplog.at_level(logging.WARNING, logger="backend.config"):
            loaded = service.get_global_settings()
        assert loaded["telegram_bot_token"] is None
        assert loaded["webdav_password"] is None
        assert loaded["wecom_webhook_url"] == ALL_SECRETS["wecom_webhook_url"]
        assert broken_token not in caplog.text
        assert "fernet:corrupted" not in caplog.text

        assert service.save_global_settings({"log_retention_days": 8})
        after = _read_raw(service)
        assert after["telegram_bot_token"] == broken_token
        assert after["webdav_password"] == "fernet:corrupted"

        # 导出不泄露损坏密文或其它明文
        dumped = service.export_all_configs()
        assert broken_token not in dumped
        assert "fernet:" not in dumped


class TestConsumersAndExportImport:
    def test_consumers_read_plaintext_from_encrypted_disk(
        self, isolated_env: Path, monkeypatch
    ):
        service = ConfigService()
        assert service.save_global_settings(
            {
                **ALL_SECRETS,
                "webdav_url": "https://93.184.216.34/dav",
                "webdav_username": "u",
                "telegram_bot_chat_id": "42",
            }
        )
        # 直接使用磁盘密文重建服务实例，确保消费方拿到解密后的明文
        fresh = ConfigService()
        from backend.services import backup_operations, config_workflows

        monkeypatch.setattr("backend.services.config.get_config_service", lambda: fresh)
        monkeypatch.setattr(config_workflows, "get_config_service", lambda: fresh)

        with patch(
            "backend.services.webdav_client.check_webdav_connection",
            return_value={"success": True, "message": "ok", "status_code": 207},
        ) as webdav_m:
            result = backup_operations.check_backup_webdav()
        assert result.success is True
        kw = webdav_m.call_args.kwargs
        assert kw["base_url"] == "https://93.184.216.34/dav"
        assert kw["username"] == "u"
        assert kw["password"] == ALL_SECRETS["webdav_password"]
        assert not kw["password"].startswith("fernet:")

        with patch(
            "backend.services.push_notifications.send_telegram_bot_message",
            new_callable=AsyncMock,
        ) as bot_m:
            import asyncio

            ok, _ = asyncio.run(config_workflows.send_bot_test_notification("测试消息"))
        assert ok is True
        assert bot_m.await_args.kwargs["bot_token"] == ALL_SECRETS["telegram_bot_token"]

        settings = fresh.get_global_settings()
        from backend.services.push_notifications import dispatch_matrix_notification

        with (
            patch(
                "backend.services.push_notifications.send_wecom_message",
                new_callable=AsyncMock,
            ) as wecom_m,
            patch(
                "backend.services.push_notifications.send_feishu_message",
                new_callable=AsyncMock,
            ) as feishu_m,
        ):
            import asyncio

            asyncio.run(
                dispatch_matrix_notification(
                    settings,
                    title="t",
                    fields=[("a", "b")],
                    channel_ids=["wecom", "feishu"],
                )
            )
        assert wecom_m.await_args.args[0] == ALL_SECRETS["wecom_webhook_url"]
        assert feishu_m.await_args.args[0] == ALL_SECRETS["feishu_webhook_url"]

    def test_export_and_redacted_api_never_leak_plaintext_or_ciphertext(
        self, isolated_env: Path, monkeypatch
    ):
        service = ConfigService()
        assert service.save_global_settings(dict(ALL_SECRETS))
        dumped = service.export_all_configs()
        for needle in SECRET_NEEDLES:
            assert needle not in dumped
        assert "fernet:" not in dumped
        exported_global = json.loads(dumped)["settings"]["global"]
        assert exported_global["webdav_password"] == "***MASKED***"
        assert exported_global["telegram_bot_token"] == "***MASKED***"

        from backend.services import config_workflows

        monkeypatch.setattr(config_workflows, "get_config_service", lambda: service)
        redacted = read_redacted_global_settings()
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert redacted[field] is None
            assert redacted[f"{field}_set"] is True
        redacted_dump = json.dumps(redacted)
        for needle in SECRET_NEEDLES:
            assert needle not in redacted_dump
        assert "fernet:" not in redacted_dump

    def test_api_settings_roundtrip_encrypts_disk_and_masks_response(
        self, client, db_session
    ):
        from backend.services.config import get_config_service

        resp = client.post(
            "/api/config/settings",
            json=ALL_SECRETS,
            headers=_auth_headers(),
        )
        assert resp.status_code == 200, resp.text

        service = get_config_service()
        raw_text = _raw_file(service).read_text(encoding="utf-8")
        raw = json.loads(raw_text)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert raw[field].startswith("fernet:")
        for needle in SECRET_NEEDLES:
            assert needle not in raw_text
        assert stat.S_IMODE(_raw_file(service).stat().st_mode) == 0o600

        got = client.get("/api/config/settings", headers=_auth_headers())
        assert got.status_code == 200
        body = got.json()
        body_dump = json.dumps(body)
        for field in GLOBAL_SETTINGS_SECRET_FIELDS:
            assert body.get(field) is None
            assert body.get(f"{field}_set") is True
        for needle in SECRET_NEEDLES:
            assert needle not in body_dump
        assert "fernet:" not in body_dump
        assert (
            service.get_global_settings()["webdav_password"]
            == (ALL_SECRETS["webdav_password"])
        )

    def test_import_encrypts_legacy_plaintext_and_keeps_masked(
        self, isolated_env: Path
    ):
        service = ConfigService()
        legacy_export = {
            "settings": {
                "global": {
                    "telegram_bot_token": "555:LEGACY-IMPORT",
                    "webdav_password": "legacy-import-pass",
                    "wecom_webhook_url": (
                        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=legacy"
                    ),
                    "bark_url": "https://api.day.app/legacy-bark-key",
                    "log_retention_days": 14,
                }
            }
        }
        result = service.import_all_configs(json.dumps(legacy_export))
        assert result["settings_imported"] == 1
        raw_text = _raw_file(service).read_text(encoding="utf-8")
        raw = json.loads(raw_text)
        for field in (
            "telegram_bot_token",
            "webdav_password",
            "wecom_webhook_url",
            "bark_url",
        ):
            assert raw[field].startswith("fernet:")
        for needle in (
            "555:LEGACY-IMPORT",
            "legacy-import-pass",
            "key=legacy",
            "legacy-bark-key",
        ):
            assert needle not in raw_text
        loaded = service.get_global_settings()
        assert loaded["telegram_bot_token"] == "555:LEGACY-IMPORT"
        assert loaded["log_retention_days"] == 14

        old_cipher = raw["webdav_password"]
        masked_import = {
            "settings": {
                "global": {
                    "webdav_password": "***MASKED***",
                    "telegram_bot_token": "***MASKED***",
                    "log_retention_days": 15,
                }
            }
        }
        result2 = service.import_all_configs(json.dumps(masked_import))
        assert result2["settings_imported"] == 1
        assert any("masked" in w for w in result2["warnings"])
        after = _read_raw(service)
        assert after["webdav_password"] == old_cipher
        assert service.get_global_settings()["webdav_password"] == "legacy-import-pass"
        assert (
            service.get_global_settings()["telegram_bot_token"] == "555:LEGACY-IMPORT"
        )
        assert service.get_global_settings()["log_retention_days"] == 15

    def test_backup_manifest_accepts_encrypted_settings_with_matching_key(
        self, isolated_env: Path, monkeypatch
    ):
        from backend.services.backup_manifest import validate_backup_manifest

        data_dir = isolated_env
        service = ConfigService()
        assert service.save_global_settings(
            {"telegram_bot_token": "666:BACKUP-TOKEN", "webdav_password": "backup-pw"}
        )
        with sqlite3.connect(data_dir / "db.sqlite") as conn:
            conn.execute("CREATE TABLE marker(value TEXT)")

        report = validate_backup_manifest(None, data_dir)
        assert report["legacy"] is True

        # 备份里的 .global_settings.json 是密文，换密钥后无法通过校验
        monkeypatch.setenv("APP_SECRET_KEY", "another-backup-key")
        with pytest.raises(ValueError, match="APP_SECRET_KEY"):
            validate_backup_manifest(None, data_dir)
