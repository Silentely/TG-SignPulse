"""B-4 回归测试：config_mixins 拆分模块边界与向后兼容 re-export 验证。"""

from __future__ import annotations

from backend.services import (
    config,
    config_ai,
    config_common,
    config_export,
    config_global,
    config_mixins,
    config_sign_task,
    config_telegram,
)


def test_config_mixins_reexports_match_split_modules():
    """旧导入路径 backend.services.config_mixins 导出的 Mixin 与拆分模块恒等。"""
    assert config_mixins.SignTaskConfigMixin is config_sign_task.SignTaskConfigMixin
    assert config_mixins.ConfigExportMixin is config_export.ConfigExportMixin
    assert config_mixins.AIConfigMixin is config_ai.AIConfigMixin
    assert config_mixins.GlobalSettingsMixin is config_global.GlobalSettingsMixin
    assert config_mixins.TelegramConfigMixin is config_telegram.TelegramConfigMixin


def test_config_mixins_reexports_common_helpers():
    """共享常量与纯函数从 config_common 导出，且在 config_mixins 保持身份一致。"""
    for symbol in (
        "GLOBAL_SETTINGS_CACHE_TTL",
        "GLOBAL_SETTINGS_ENV_SYNC",
        "GLOBAL_SETTINGS_ENV_SYNC_STR",
        "TINY_1X1_PNG",
        "VALID_1X1_PNG_BASE64",
        "_EXPORT_MASK",
        "_SECRET_FIELD_NAMES",
        "_SECRET_MASKS",
        "_drop_masked_secret_fields",
        "_is_masked_secret_value",
        "_scrub_bark_url",
        "_scrub_export_secrets",
        "_scrub_path_token_url",
        "_scrub_url_credentials",
        "apply_global_settings_to_env",
        "fallback_provider_id",
        "normalize_global_settings",
    ):
        assert getattr(config_mixins, symbol) is getattr(config_common, symbol)


def test_config_service_inherits_all_split_mixins():
    """ConfigService 仍组合全部五个拆分后的领域 Mixin。"""
    assert issubclass(config.ConfigService, config_sign_task.SignTaskConfigMixin)
    assert issubclass(config.ConfigService, config_export.ConfigExportMixin)
    assert issubclass(config.ConfigService, config_ai.AIConfigMixin)
    assert issubclass(config.ConfigService, config_global.GlobalSettingsMixin)
    assert issubclass(config.ConfigService, config_telegram.TelegramConfigMixin)
