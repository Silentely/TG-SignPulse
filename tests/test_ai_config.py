"""AI 配置加密存储测试 — 覆盖 config.py 的 save/get/export/test 路径"""

from __future__ import annotations

import ipaddress
import json
import socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.config import ConfigService

# 用例中出现的示例域名（custom.api.com / *.example / api.test.com / api.orig.com）
# 在 CI 上不可解析，而 save_ai_config 的 SSRF 校验需要解析主机名
_FAKE_PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def _pin_hostname_dns(monkeypatch):
    """把主机名解析钉死为公网 IP，使用例与外部 DNS 解耦。

    save_ai_config 会调用 validate_public_http_url 做 SSRF 校验，其中包含 DNS 解析：
    CI（普通网络）解析不到示例域名会先抛「无法解析主机」，用例随环境时红时绿。
    这里统一钉死解析结果，localhost 保留回环语义以维持内网拒绝用例的判定。
    """
    real_getaddrinfo = socket.getaddrinfo

    def _pinned_getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str):
            name = host.strip("[]").lower()
            if name in ("localhost", "localhost.localdomain"):
                return real_getaddrinfo("127.0.0.1", *args, **kwargs)
            try:
                ipaddress.ip_address(name)
            except ValueError:
                return [
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        (_FAKE_PUBLIC_IP, 0),
                    )
                ]
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _pinned_getaddrinfo)


class TestSaveAiConfigEncryption:
    """save_ai_config 应使用 Fernet 加密存储 API Key"""

    def test_save_encrypts_api_key(self, isolated_env: Path):
        """保存后磁盘上的 api_key 是 Fernet 密文而非明文"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-12345",
            base_url="https://api.openai.com/v1",
            model="gpt-4o",
        )

        config_file = service.workdir / ".openai_config.json"
        raw = json.loads(config_file.read_text(encoding="utf-8"))

        assert raw["api_key"] != "sk-test-12345", "API Key 不应明文存储"
        assert raw["api_key"].startswith("fernet:"), "应为 Fernet 加密格式"

    def test_save_none_key_raises(self, isolated_env: Path):
        """None API Key 且无已有配置时应抛出 ValueError"""
        service = ConfigService()
        # 确保无已有配置
        config_file = service.workdir / ".openai_config.json"
        if config_file.exists():
            config_file.unlink()
        with pytest.raises(ValueError, match="API Key 不能为空"):
            service.save_ai_config(api_key=None)

    def test_save_preserves_base_url_and_model(self, isolated_env: Path):
        """保存时应保留 base_url 和 model"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test", base_url="https://custom.api.com", model="gpt-4o"
        )

        config_file = service.workdir / ".openai_config.json"
        raw = json.loads(config_file.read_text(encoding="utf-8"))

        assert raw["base_url"] == "https://custom.api.com"
        assert raw["model"] == "gpt-4o"

    def test_save_without_key_preserves_existing(self, isolated_env: Path):
        """不改 base_url 仅更新 model 时沿用已有密钥；修改 base_url 且无新 key 时报错且不改写磁盘"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-original-key", base_url="https://a.example", model="gpt-4o"
        )
        config_file = service.workdir / ".openai_config.json"
        raw_before = config_file.read_text(encoding="utf-8")

        # 仅改 model（base_url 不变）应保留旧密钥
        service.save_ai_config(
            api_key=None, base_url="https://a.example", model="gpt-4o-mini"
        )
        config = service.get_ai_config()
        assert config is not None
        assert config["api_key"] == "sk-original-key"
        assert config["base_url"] == "https://a.example"
        assert config["model"] == "gpt-4o-mini"

        # 修改 base_url 且不提供新 key 必须触发 D1 守卫，且不改写磁盘
        raw_after_model = config_file.read_text(encoding="utf-8")
        assert raw_after_model != raw_before
        with pytest.raises(ValueError, match="AI_KEY_REQUIRED_ON_BASE_URL_CHANGE"):
            service.save_ai_config(
                api_key=None, base_url="https://b.example", model="gpt-4o-mini"
            )
        assert config_file.read_text(encoding="utf-8") == raw_after_model


class TestGetAiConfig:
    """get_ai_config 应正确读取并解密配置"""

    def test_get_returns_none_when_no_config(self, isolated_env: Path):
        """无配置文件时返回 None"""
        service = ConfigService()
        config_file = service.workdir / ".openai_config.json"
        if config_file.exists():
            config_file.unlink()
        assert service.get_ai_config() is None

    def test_get_returns_decrypted_plaintext(self, isolated_env: Path):
        """保存后读取应返回解密明文，磁盘仍为密文"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-abc", base_url="https://api.test.com", model="gpt-4o"
        )

        config = service.get_ai_config()
        assert config is not None
        assert config["base_url"] == "https://api.test.com"
        assert config["model"] == "gpt-4o"
        assert config["api_key"] == "sk-test-abc", "业务路径应拿到明文"

        raw = json.loads(
            (service.workdir / ".openai_config.json").read_text(encoding="utf-8")
        )
        assert raw["api_key"].startswith("fernet:"), "磁盘应为密文"
        assert raw["api_key"] != "sk-test-abc"


class TestAiConfigDecryptFailed:
    """APP_SECRET_KEY 不匹配时的解密失败边界"""

    def test_get_marks_decrypt_failed(self, isolated_env: Path):
        """解密失败时返回 api_key=None 且 api_key_decrypt_failed=True"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-will-break", base_url="https://a.example", model="gpt-4o"
        )
        config_file = service.workdir / ".openai_config.json"
        raw = json.loads(config_file.read_text(encoding="utf-8"))
        assert raw["api_key"].startswith("fernet:")

        with patch(
            "tg_signer.security.decrypt_secret",
            side_effect=Exception("wrong key"),
        ):
            config = service.get_ai_config()

        assert config is not None
        assert config["api_key"] is None
        assert config["api_key_decrypt_failed"] is True
        assert config["base_url"] == "https://a.example"
        assert config["model"] == "gpt-4o"

    def test_save_without_key_keeps_ciphertext_when_decrypt_failed(
        self, isolated_env: Path
    ):
        """解密失败时仅更新 model 应保留磁盘密文；修改 base_url 且无新 key 时报错且不改写磁盘"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-original", base_url="https://a.example", model="gpt-4o"
        )
        config_file = service.workdir / ".openai_config.json"
        cipher_before = json.loads(config_file.read_text(encoding="utf-8"))["api_key"]

        with patch(
            "tg_signer.security.decrypt_secret",
            side_effect=Exception("wrong key"),
        ):
            ok = service.save_ai_config(
                api_key=None, base_url="https://a.example", model="gpt-4o-mini"
            )

        assert ok is True
        raw = json.loads(config_file.read_text(encoding="utf-8"))
        assert raw["api_key"] == cipher_before, "密文应原样保留"
        assert raw["base_url"] == "https://a.example"
        assert raw["model"] == "gpt-4o-mini"

        disk_snapshot = config_file.read_text(encoding="utf-8")
        with patch(
            "tg_signer.security.decrypt_secret",
            side_effect=Exception("wrong key"),
        ):
            with pytest.raises(ValueError, match="AI_KEY_REQUIRED_ON_BASE_URL_CHANGE"):
                service.save_ai_config(
                    api_key=None, base_url="https://b.example", model="gpt-4o-mini"
                )
        assert config_file.read_text(encoding="utf-8") == disk_snapshot

    def test_save_new_key_replaces_after_decrypt_failed(self, isolated_env: Path):
        """解密失败后提供新 Key 应重新加密写入"""
        service = ConfigService()
        service.save_ai_config(api_key="sk-old", model="gpt-4o")
        config_file = service.workdir / ".openai_config.json"
        cipher_before = json.loads(config_file.read_text(encoding="utf-8"))["api_key"]

        with patch(
            "tg_signer.security.decrypt_secret",
            side_effect=Exception("wrong key"),
        ):
            # get 路径失败，但 save 传入新明文
            service.save_ai_config(api_key="sk-new-key", model="gpt-4o-mini")

        raw = json.loads(config_file.read_text(encoding="utf-8"))
        assert raw["api_key"] != cipher_before
        assert raw["api_key"].startswith("fernet:")
        # 正常 SECRET 下应可读出新 key
        stored = service.get_ai_config()
        assert stored is not None
        assert stored["api_key"] == "sk-new-key"
        assert stored.get("api_key_decrypt_failed") is False


class TestTestAiConnection:
    """test_ai_connection 必须使用解密后的明文 Key"""

    @pytest.mark.asyncio
    async def test_uses_decrypted_key_not_ciphertext(self, isolated_env: Path):
        """保存加密 Key 后，测试连接应把明文传给 OpenAI 客户端"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-live-plaintext-key",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
        )

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "test ok"

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        captured: dict = {}

        def _fake_openai(**kwargs):
            captured.update(kwargs)
            return mock_client

        with patch("openai.AsyncOpenAI", side_effect=_fake_openai):
            result = await service.test_ai_connection()

        assert result["success"] is True
        assert captured.get("api_key") == "sk-live-plaintext-key"
        assert not str(captured.get("api_key", "")).startswith("fernet:")

    @pytest.mark.asyncio
    async def test_prefers_max_completion_tokens_for_gpt5(self, isolated_env: Path):
        """配置为 gpt-5 模型时，测试连接应直接使用 max_completion_tokens 参数"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-key",
            model="gpt-5-nano",
        )

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "test ok"

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        with patch("openai.AsyncOpenAI", return_value=mock_client):
            result = await service.test_ai_connection()

        assert result["success"] is True
        mock_client.chat.completions.create.assert_awaited_once()
        kwargs = mock_client.chat.completions.create.call_args.kwargs
        assert "max_completion_tokens" in kwargs
        assert kwargs["max_completion_tokens"] == 64
        assert "max_tokens" not in kwargs

    @pytest.mark.asyncio
    async def test_fallback_to_max_completion_tokens_on_unsupported_param(
        self, isolated_env: Path
    ):
        """当模型返回 max_tokens 不支持时，自动切换为 max_completion_tokens 重试并成功"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-key",
            model="custom-gpt-model",
        )

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "test ok"

        unsupported_err = Exception(
            'Error code: 400 - {"error": {"message": "Unsupported parameter: max_tokens is not supported with this model. Use max_completion_tokens instead.", "param": "max_tokens"}}'
        )

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(
            side_effect=[unsupported_err, mock_response]
        )

        with patch("openai.AsyncOpenAI", return_value=mock_client):
            result = await service.test_ai_connection()

        assert result["success"] is True
        assert mock_client.chat.completions.create.await_count == 2
        first_kwargs = mock_client.chat.completions.create.call_args_list[0].kwargs
        second_kwargs = mock_client.chat.completions.create.call_args_list[1].kwargs
        assert "max_tokens" in first_kwargs
        assert "max_completion_tokens" in second_kwargs

    @pytest.mark.asyncio
    async def test_fallback_to_max_tokens_when_max_completion_tokens_rejected(
        self, isolated_env: Path
    ):
        """当配置为 gpt-5 模型但网关报错要求使用 max_tokens 时，自动反向 fallback 到 max_tokens 重试"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-key",
            model="gpt-5-nano",
        )

        mock_response = MagicMock()
        mock_response.choices = [MagicMock()]
        mock_response.choices[0].message.content = "test ok"

        unsupported_err = Exception(
            'Error code: 400 - {"error": {"message": "Unsupported parameter: max_completion_tokens is not supported with this model. Use max_tokens instead.", "param": "max_completion_tokens"}}'
        )

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(
            side_effect=[unsupported_err, mock_response]
        )

        with patch("openai.AsyncOpenAI", return_value=mock_client):
            result = await service.test_ai_connection()

        assert result["success"] is True
        assert mock_client.chat.completions.create.await_count == 2
        first_kwargs = mock_client.chat.completions.create.call_args_list[0].kwargs
        second_kwargs = mock_client.chat.completions.create.call_args_list[1].kwargs
        assert "max_completion_tokens" in first_kwargs
        assert "max_tokens" in second_kwargs

    @pytest.mark.asyncio
    async def test_unrelated_auth_error_not_retried(self, isolated_env: Path):
        """401 认证等无关错误直接返回失败，不触发 fallback 重发"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-test-key",
            model="gpt-5-nano",
        )

        auth_err = Exception("Error code: 401 - Incorrect API key provided")
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=auth_err)

        with patch("openai.AsyncOpenAI", return_value=mock_client):
            result = await service.test_ai_connection()

        assert result["success"] is False
        assert "401" in result["message"]
        assert mock_client.chat.completions.create.await_count == 1


class TestExportAllConfigs:
    """export_all_configs 应脱敏 AI 配置"""

    def test_export_masks_api_key(self, isolated_env: Path):
        """导出时 AI 配置的 api_key 应被脱敏为 ***MASKED***"""
        service = ConfigService()
        service.save_ai_config(api_key="sk-test-secret", model="gpt-4o")

        exported = json.loads(service.export_all_configs())
        ai_config = exported["settings"]["ai"]

        assert ai_config["api_key"] == "***MASKED***"
        assert ai_config["model"] == "gpt-4o"
        assert exported.get("_meta", {}).get("ai_api_key_masked") is True
        assert "sessions" in exported["_meta"]["excludes"]

    def test_export_handles_no_ai_config(self, isolated_env: Path):
        """无 AI 配置时导出不应报错"""
        service = ConfigService()
        config_file = service.workdir / ".openai_config.json"
        if config_file.exists():
            config_file.unlink()
        exported = json.loads(service.export_all_configs())
        assert exported["settings"]["ai"] is None

    def test_import_skips_masked_api_key(self, isolated_env: Path):
        """导入脱敏密钥不得覆盖服务器已有 api_key，也不得借掩码 Key 修改端点（D1）。"""
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-real-key", base_url="https://api.orig.com", model="gpt-4o"
        )
        payload = {
            "settings": {
                "ai": {
                    "api_key": "***MASKED***",
                    "base_url": "https://api.new.com",
                    "model": "gpt-4o-mini",
                }
            }
        }
        result = service.import_all_configs(json.dumps(payload), overwrite=True)
        assert result["settings_skipped"] >= 1
        assert any("masked" in w.lower() for w in result["warnings"])
        stored = service.get_ai_config()
        assert stored is not None
        assert stored.get("base_url") == "https://api.orig.com"
        assert stored.get("model") == "gpt-4o-mini"
        assert stored.get("api_key") == "sk-real-key"

    def test_export_and_import_reply_ai_and_strip_confirmations(
        self, isolated_env: Path
    ):
        """导出脱敏 reply_ai；导入掩码/不完整启用态跳过；签到导入清除 confirmed_*。"""
        service = ConfigService()
        service.save_ai_config(
            reply_ai={
                "enabled": True,
                "provider": "openai",
                "base_url": "https://user:pass@reply.example/v1?token=secret123",
                "model": "reply-model",
                "api_key": "sk-reply-real-9999",
            }
        )
        exported = json.loads(service.export_all_configs())
        reply_exp = exported["settings"]["ai"]["reply_ai"]
        assert reply_exp["api_key"] == "***MASKED***"
        assert "user:pass" not in reply_exp["base_url"]
        assert "secret123" not in reply_exp["base_url"]
        assert "sk-reply-real-9999" not in json.dumps(exported)
        assert exported["_meta"]["reply_ai_api_key_masked"] is True

        # 导入带掩码/无密钥的启用态 reply_ai 必须跳过，不覆盖现有配置
        res = service.import_all_configs(json.dumps(exported), overwrite=True)
        assert res["settings_skipped"] >= 1
        assert service.get_reply_ai_config()["api_key"] == "sk-reply-real-9999"

        # 业务导入签到任务必须清除 AI_GROUP_REPLY 的确认字段
        task_payload = {
            "signs": {
                "group_task": {
                    "name": "group_task",
                    "chats": [
                        {
                            "chat_id": -100123,
                            "actions": [
                                {
                                    "action": 12,
                                    "reply_requirement": "简短",
                                    "confirmed_provider": "openai",
                                    "confirmed_model": "reply-model",
                                    "confirmed_endpoint_fingerprint": "fp",
                                    "confirmed_chat_id": -100123,
                                }
                            ],
                            "flow": {
                                "steps": [
                                    {
                                        "action_type": "AI_GROUP_REPLY",
                                        "params": {
                                            "reply_requirement": "简短",
                                            "confirmed_provider": "openai",
                                            "confirmed_model": "reply-model",
                                            "confirmed_endpoint_fingerprint": "fp",
                                            "confirmed_chat_id": -100123,
                                        },
                                    }
                                ]
                            },
                        }
                    ],
                }
            }
        }
        service.import_all_configs(json.dumps(task_payload), overwrite=True)
        imported_task = service.get_sign_config("group_task")
        assert imported_task is not None
        chat = imported_task["chats"][0]
        assert "confirmed_endpoint_fingerprint" not in chat["actions"][0]
        assert (
            "confirmed_endpoint_fingerprint" not in chat["flow"]["steps"][0]["params"]
        )

    def test_import_rejects_non_boolean_reply_ai_flags(self, isolated_env: Path):
        """导入非布尔 enabled 或 allow_private_endpoints 必须跳过整段并保持原状。"""
        service = ConfigService()
        service.save_ai_config(
            reply_ai={
                "enabled": True,
                "provider": "openai",
                "base_url": "https://reply.example/v1",
                "model": "reply-model",
                "api_key": "sk-reply-keep-1234",
                "allow_private_endpoints": False,
            }
        )
        for bad_reply in (
            {"enabled": "true", "provider": "openai", "api_key": "sk-other"},
            {
                "enabled": True,
                "provider": "openai",
                "api_key": "sk-other",
                "allow_private_endpoints": "false",
            },
        ):
            res = service.import_all_configs(
                json.dumps({"settings": {"ai": {"reply_ai": bad_reply}}}),
                overwrite=True,
            )
            assert res["settings_skipped"] >= 1
            cur = service.get_reply_ai_config()
            assert cur["enabled"] is True
            assert cur["allow_private_endpoints"] is False
            assert cur["api_key"] == "sk-reply-keep-1234"


class TestImportAllConfigsValidation:
    """import_all_configs 根节点与字段类型校验"""

    def test_reject_non_object_root(self, isolated_env: Path):
        service = ConfigService()
        result = service.import_all_configs(json.dumps([1, 2, 3]), overwrite=True)
        assert result["errors"]
        assert any("根节点" in e for e in result["errors"])
        assert result.get("signs_imported", 0) == 0

    def test_invalid_signs_type_recorded(self, isolated_env: Path):
        service = ConfigService()
        result = service.import_all_configs(
            json.dumps({"signs": "not-a-dict", "monitors": {}}),
            overwrite=True,
        )
        assert any("signs" in e for e in result["errors"])

    def test_preview_rejects_non_object(self, isolated_env: Path):
        service = ConfigService()
        preview = service.preview_import_all(json.dumps("x"))
        assert preview["errors"]


class TestAiConfigSsrfDefense:
    """测试 AI 配置 base_url 的 SSRF 防护（禁止内网、回环、云元数据）"""

    def test_save_ai_config_rejects_private_and_loopback_urls(self, isolated_env: Path):
        service = ConfigService()
        for bad_url in [
            "http://127.0.0.1:8000/v1",
            "http://localhost:11434/v1",
            "http://169.254.169.254/latest/meta-data",
            "http://10.0.0.1/v1",
            "http://192.168.1.1/v1",
        ]:
            with pytest.raises(ValueError):
                service.save_ai_config(api_key="sk-test", base_url=bad_url)

    @pytest.mark.asyncio
    async def test_test_ai_connection_rejects_ssrf_url_without_calling_api(
        self, isolated_env: Path, monkeypatch
    ):
        service = ConfigService()
        monkeypatch.setattr(
            service,
            "get_ai_config",
            lambda: {
                "api_key": "sk-test",
                "base_url": "http://127.0.0.1:9999/v1",
                "model": "gpt-4o",
            },
        )
        called = False

        def fake_openai(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("AsyncOpenAI should NOT be called for SSRF target!")

        with patch("openai.AsyncOpenAI", side_effect=fake_openai):
            result = await service.test_ai_connection()

        assert result["success"] is False
        assert "不安全" in result["message"]
        assert not called


class TestAiFallbackProviders:
    """备用 AI 节点的加密存储、解密读取与密钥复用"""

    def test_fallback_keys_encrypted_at_rest_and_decrypted_on_read(
        self, isolated_env: Path
    ):
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-primary",
            base_url="https://custom.api.com/v1",
            model="m1",
            fallback_providers=[
                {
                    "api_key": "sk-fallback",
                    "base_url": "https://fb.example.com/v1",
                    "model": "m2",
                }
            ],
        )

        raw = json.loads(service._get_ai_config_file().read_text(encoding="utf-8"))
        stored = raw["fallback_providers"]
        assert len(stored) == 1
        # 磁盘上必须是密文
        assert stored[0]["api_key"] != "sk-fallback"
        assert stored[0]["base_url"] == "https://fb.example.com/v1"

        cfg = service.get_ai_config()
        assert cfg is not None
        assert cfg["fallback_providers"][0]["api_key"] == "sk-fallback"
        assert cfg["fallback_providers"][0]["model"] == "m2"

    def test_empty_fallback_key_reuses_existing_ciphertext(self, isolated_env: Path):
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-primary",
            base_url="https://custom.api.com/v1",
            model="m1",
            fallback_providers=[
                {
                    "api_key": "sk-fallback",
                    "base_url": "https://fb.example.com/v1",
                    "model": "m2",
                }
            ],
        )

        # 前端编辑时密钥留空：应沿用磁盘密文，而不是丢弃该节点
        service.save_ai_config(
            api_key="sk-primary",
            base_url="https://custom.api.com/v1",
            model="m1",
            fallback_providers=[
                {"api_key": "", "base_url": "https://fb.example.com/v1", "model": "m2"}
            ],
        )
        cfg = service.get_ai_config()
        assert cfg is not None
        assert cfg["fallback_providers"][0]["api_key"] == "sk-fallback"

    def test_empty_fallback_list_clears_providers(self, isolated_env: Path):
        service = ConfigService()
        service.save_ai_config(
            api_key="sk-primary",
            base_url="https://custom.api.com/v1",
            model="m1",
            fallback_providers=[
                {
                    "api_key": "sk-fallback",
                    "base_url": "https://fb.example.com/v1",
                    "model": "m2",
                }
            ],
        )
        service.save_ai_config(
            api_key="sk-primary",
            base_url="https://custom.api.com/v1",
            model="m1",
            fallback_providers=[],
        )
        cfg = service.get_ai_config()
        assert cfg is not None
        assert not cfg["fallback_providers"]
