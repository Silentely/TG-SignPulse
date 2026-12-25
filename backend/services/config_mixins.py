"""ConfigService 领域 Mixin 聚合兼容层。

各 Mixin 已按职责拆分为独立模块：
- config_common.py: 共享常量、环境变量同步、全局设置归一化与导出脱敏工具
- config_sign_task.py: SignTaskConfigMixin
- config_export.py: ConfigExportMixin
- config_ai.py: AIConfigMixin
- config_global.py: GlobalSettingsMixin
- config_telegram.py: TelegramConfigMixin

本文件保留全部原符号的 re-export，保证既有导入路径（`from backend.services.config_mixins import ...`）完全兼容。
"""

from __future__ import annotations

from backend.services.config_ai import AIConfigMixin
from backend.services.config_common import (
    _AUTH_HEADERS,
    _BARK_PATH_KEY_RE,
    _DISCORD_PATH_TOKEN_RE,
    _EMBEDDED_CRED_RE,
    _EXPORT_MASK,
    _FEISHU_PATH_TOKEN_RE,
    _GLOBAL_SETTING_INT_CLAMPS,
    _REASONING_EFFORT_VALUES,
    _SECRET_FIELD_NAMES,
    _SECRET_MASKS,
    _SECRET_PATH_KEY_FIELDS,
    _SECRET_PATH_TOKEN_FIELDS,
    _SLACK_PATH_TOKEN_RE,
    _TG_BOT_URL_TOKEN_RE,
    _URL_CREDENTIAL_FIELDS,
    _URL_QUERY_SECRET_FIELDS,
    _URL_QUERY_SECRET_RE,
    GLOBAL_SETTINGS_CACHE_TTL,
    GLOBAL_SETTINGS_ENV_SYNC,
    GLOBAL_SETTINGS_ENV_SYNC_STR,
    TINY_1X1_PNG,
    VALID_1X1_PNG_BASE64,
    _coerce_community_gate,
    _coerce_optional_gate,
    _default_tg_credentials_warned,
    _drop_masked_secret_fields,
    _env_allow_community_plugins,
    _is_masked_secret_value,
    _logger,
    _scrub_bark_url,
    _scrub_export_secrets,
    _scrub_path_token_url,
    _scrub_url_credentials,
    _warn_default_tg_credentials_once,
    apply_global_settings_to_env,
    fallback_provider_id,
    normalize_global_settings,
)
from backend.services.config_export import ConfigExportMixin
from backend.services.config_global import GlobalSettingsMixin
from backend.services.config_sign_task import SignTaskConfigMixin
from backend.services.config_telegram import TelegramConfigMixin

__all__ = [
    "AIConfigMixin",
    "ConfigExportMixin",
    "GLOBAL_SETTINGS_CACHE_TTL",
    "GLOBAL_SETTINGS_ENV_SYNC",
    "GLOBAL_SETTINGS_ENV_SYNC_STR",
    "GlobalSettingsMixin",
    "SignTaskConfigMixin",
    "TINY_1X1_PNG",
    "TelegramConfigMixin",
    "VALID_1X1_PNG_BASE64",
    "_AUTH_HEADERS",
    "_BARK_PATH_KEY_RE",
    "_DISCORD_PATH_TOKEN_RE",
    "_EMBEDDED_CRED_RE",
    "_EXPORT_MASK",
    "_FEISHU_PATH_TOKEN_RE",
    "_GLOBAL_SETTING_INT_CLAMPS",
    "_REASONING_EFFORT_VALUES",
    "_SECRET_FIELD_NAMES",
    "_SECRET_MASKS",
    "_SECRET_PATH_KEY_FIELDS",
    "_SECRET_PATH_TOKEN_FIELDS",
    "_SLACK_PATH_TOKEN_RE",
    "_TG_BOT_URL_TOKEN_RE",
    "_URL_CREDENTIAL_FIELDS",
    "_URL_QUERY_SECRET_FIELDS",
    "_URL_QUERY_SECRET_RE",
    "_coerce_community_gate",
    "_coerce_optional_gate",
    "_default_tg_credentials_warned",
    "_drop_masked_secret_fields",
    "_env_allow_community_plugins",
    "_is_masked_secret_value",
    "_logger",
    "_scrub_bark_url",
    "_scrub_export_secrets",
    "_scrub_path_token_url",
    "_scrub_url_credentials",
    "_warn_default_tg_credentials_once",
    "apply_global_settings_to_env",
    "fallback_provider_id",
    "normalize_global_settings",
]
