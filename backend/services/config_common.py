"""ConfigService 共享常量与纯函数工具（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
from typing import Any, Dict, Optional

_logger = logging.getLogger("backend.config")


def fallback_provider_id(base_url: Any, model: Any) -> str:
    """Return a stable opaque identity for a fallback endpoint."""
    raw = f"{str(base_url or '').strip()}\0{str(model or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# 全局设置短 TTL 缓存：关键词命中/通知等热路径每次调用都读盘全量 JSON，
# 2 秒窗口内复用，保存路径显式失效，兼顾响应实时性与磁盘 I/O
GLOBAL_SETTINGS_CACHE_TTL = 2.0

VALID_1X1_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
TINY_1X1_PNG = base64.b64decode(VALID_1X1_PNG_BASE64)

# 面板全局设置键 → 环境变量名：保存时与启动时统一回灌，
# 供 tg_signer 等仍读 env 的路径（AI_VISION_*、SIGN_TASK_*）使用
GLOBAL_SETTINGS_ENV_SYNC = {
    "allow_community_plugins": "PLUGINS_ALLOW_COMMUNITY",
    "sign_task_execution_timeout": "SIGN_TASK_EXECUTION_TIMEOUT",
    "sign_task_reply_timeout": "SIGN_TASK_REPLY_TIMEOUT",
    "sign_task_retry_interval": "SIGN_TASK_RETRY_INTERVAL",
    "sign_task_retry_max_attempts": "SIGN_TASK_RETRY_MAX_ATTEMPTS",
    "sign_task_account_cooldown": "SIGN_TASK_ACCOUNT_COOLDOWN",
    "sign_task_flow_retry_attempts": "SIGN_TASK_FLOW_RETRY_ATTEMPTS",
    "sign_task_history_max_age_days": "SIGN_TASK_HISTORY_MAX_AGE_DAYS",
    "ai_vision_timeout": "AI_VISION_TIMEOUT",
    "ai_vision_retry_attempts": "AI_VISION_RETRY_ATTEMPTS",
}

# 字符串型全局设置键 → 环境变量名：小写透传，None/空值表示清除该 env
# （区别于整数值的"空值保留已有 env"：思考度由面板全权管理，重置即关闭透传）
GLOBAL_SETTINGS_ENV_SYNC_STR = {
    "ai_vision_reasoning_effort": "AI_VISION_REASONING_EFFORT",
    "sign_task_retry_keywords": "SIGN_TASK_RETRY_KEYWORDS",
}

# reasoning_effort 合法取值（商汤 SenseNova 等文档：low/medium/high/none）
_REASONING_EFFORT_VALUES = frozenset({"low", "medium", "high", "none"})


def _env_allow_community_plugins() -> Optional[bool]:
    """读取环境变量的显式授权；未设置返回 None，用于区分「未配置」与「显式关闭」。"""
    raw = os.getenv("PLUGINS_ALLOW_COMMUNITY")
    if raw is None:
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _coerce_community_gate(value: Any) -> bool:
    """兼容历史配置中可能出现的字符串布尔值。"""
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _coerce_optional_gate(value: Any) -> Optional[bool]:
    """归一化默认开启的布尔开关；无法识别的值返回 None（等同未设置）。

    与运行时解析保持一致：非法/空值不落成 False，避免导入脏值静默关闭
    默认开启的队列/Gateway；运行时对非法值回退默认 True。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return None


def apply_global_settings_to_env(merged: Dict[str, Any]) -> None:
    """将面板全局设置回灌到环境变量，供 tg_signer 等仍读 env 的路径使用。

    保存时与进程启动时都会调用，保证面板配置在重启后依然生效
    （env_sync 若仅发生在保存路径，重启后会静默回退到默认值）。
    """
    logger = _logger
    # execution_engine 是 tg_signer core 需要的全局路由设置，通过环境变量跨层传递，
    # 避免 core 反向 import backend.services.config。
    if "execution_engine" in merged:
        raw_engine = merged.get("execution_engine")
        engine = str(raw_engine or "").strip().lower()
        if engine in {"v3", "v4"}:
            os.environ["USE_PULSEFLOW_ENGINE"] = engine
            os.environ["PULSEFLOW_ENGINE_SOURCE"] = "settings"
        else:
            os.environ.pop("USE_PULSEFLOW_ENGINE", None)
            os.environ.pop("PULSEFLOW_ENGINE_SOURCE", None)

    # 持久执行队列开关：面板保存后回灌环境变量，便于运行时/运维脚本统一读取。
    # 未出现在 merged 中时保留显式环境变量，避免默认值覆盖运维回退开关。
    for gate_key, env_key in (
        ("execution_queue_enabled", "APP_EXECUTION_QUEUE_ENABLED"),
        ("gateway_enabled", "APP_GATEWAY_ENABLED"),
    ):
        if gate_key not in merged:
            continue
        gate_value = _coerce_optional_gate(merged.get(gate_key))
        if gate_value is not None:
            os.environ[env_key] = "true" if gate_value else "false"

    for gkey, ekey in GLOBAL_SETTINGS_ENV_SYNC.items():
        val = merged.get(gkey)
        if val is None or str(val).strip() == "":
            continue
        if gkey == "allow_community_plugins":
            # 关闭态等同未设置：不回灌 false，避免把默认值伪装成「环境变量来源」
            if bool(val):
                os.environ[ekey] = "true"
            else:
                os.environ.pop(ekey, None)
            continue
        try:
            os.environ[ekey] = str(int(val))
        except (TypeError, ValueError):
            logger.debug("跳过无效 env 同步 %s=%r", ekey, val)

    for gkey, ekey in GLOBAL_SETTINGS_ENV_SYNC_STR.items():
        val = merged.get(gkey)
        if (
            val is None
            or (isinstance(val, str) and str(val).strip() == "")
            or (isinstance(val, list) and not val)
        ):
            os.environ.pop(ekey, None)
            continue
        if gkey == "ai_vision_reasoning_effort":
            value = str(val).strip().lower()
            if value in _REASONING_EFFORT_VALUES:
                os.environ[ekey] = value
            else:
                logger.debug("跳过无效 env 同步 %s=%r", ekey, val)
                os.environ.pop(ekey, None)
        elif gkey == "sign_task_retry_keywords":
            if isinstance(val, list):
                os.environ[ekey] = ",".join(
                    str(k).strip() for k in val if str(k).strip()
                )
            else:
                os.environ[ekey] = str(val).strip()
        else:
            os.environ[ekey] = str(val).strip()


# 进程内仅告警一次：避免每次读取 telegram 配置都刷日志
_default_tg_credentials_warned = False


def _warn_default_tg_credentials_once() -> None:
    """正在使用内置公开默认 TG API 凭据时发出一次性 warning。"""
    global _default_tg_credentials_warned
    if _default_tg_credentials_warned:
        return
    _default_tg_credentials_warned = True
    _logger.warning(
        "正在使用上游 tg-signer 的公开默认 Telegram API 凭据；"
        "建议通过 TG_API_ID/TG_API_HASH 环境变量或设置页配置自有凭据"
    )


# 全局设置数值钳制表：字段名 -> (下限, 上限)；值为 None 的字段保持 None
_GLOBAL_SETTING_INT_CLAMPS = {
    "device_keepalive_interval_days": (1, 170),
    "sign_task_execution_timeout": (30, 3600),
    "sign_task_reply_timeout": (30, 3600),
    "sign_task_retry_interval": (1, 300),
    "sign_task_retry_max_attempts": (0, 10),
    "sign_task_account_cooldown": (0, 600),
    "sign_task_flow_retry_attempts": (1, 10),
    "sign_task_history_max_age_days": (1, 90),
    "ai_vision_timeout": (3, 120),
    "ai_vision_retry_attempts": (1, 8),
    "auto_backup_interval_hours": (1, 168),
    "auto_backup_keep": (1, 30),
}


def normalize_global_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    """钳制/归一化全局设置字段（路由层 fields_set 过滤后透传，服务层统一钳制）。

    - 数值字段按既定范围钳制，None 允许的字段保持 None
    - telegram_bot_token/webdav_password 空串表示不修改（移除键保留旧值）
    - webdav_url/webdav_username/webdav_remote_dir 去首尾空白并兜底默认值
    """
    normalized = dict(settings)

    if "allow_community_plugins" in normalized:
        value = normalized["allow_community_plugins"]
        if isinstance(value, str):
            normalized["allow_community_plugins"] = value.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        else:
            normalized["allow_community_plugins"] = bool(value)

    for gate_key in ("execution_queue_enabled", "gateway_enabled"):
        if gate_key not in normalized:
            continue
        gate_value = _coerce_optional_gate(normalized.get(gate_key))
        if gate_value is None:
            # 空值/非法值等同未设置：回退环境变量/默认开启，避免导入脏值
            # 静默关闭默认开启的队列或 Gateway。
            normalized.pop(gate_key, None)
        else:
            normalized[gate_key] = gate_value

    for key, (low, high) in _GLOBAL_SETTING_INT_CLAMPS.items():
        if key in normalized:
            value = normalized[key]
            normalized[key] = None if value is None else max(low, min(int(value), high))

    # 思考度：小写归一，空值清空（None），非法值忽略保留旧值
    if "ai_vision_reasoning_effort" in normalized:
        raw = normalized["ai_vision_reasoning_effort"]
        if raw is None or str(raw).strip() == "":
            normalized["ai_vision_reasoning_effort"] = None
        else:
            value = str(raw).strip().lower()
            if value in _REASONING_EFFORT_VALUES:
                normalized["ai_vision_reasoning_effort"] = value
            else:
                _logger.debug("忽略非法 ai_vision_reasoning_effort=%r", raw)
                normalized.pop("ai_vision_reasoning_effort")

    # Token 空串不修改；非空去空白（与原路由行为一致）
    if "telegram_bot_token" in normalized:
        tok = normalized["telegram_bot_token"]
        if tok is None or str(tok).strip() == "":
            normalized.pop("telegram_bot_token")
        else:
            normalized["telegram_bot_token"] = str(tok).strip()

    # WebDAV 密码：空串不修改；保留原值（不去空白，避免改动密码本身）
    if "webdav_password" in normalized:
        pwd = normalized["webdav_password"]
        if pwd is None or str(pwd).strip() == "":
            normalized.pop("webdav_password")
        else:
            normalized["webdav_password"] = str(pwd)

    if "execution_engine" in normalized:
        raw_eng = normalized["execution_engine"]
        if raw_eng is None or str(raw_eng).strip() == "":
            normalized["execution_engine"] = "v4"
        else:
            val_eng = str(raw_eng).strip().lower()
            normalized["execution_engine"] = (
                val_eng if val_eng in {"v4", "v3"} else "v4"
            )

    if "webdav_skip_ssl_verify" in normalized:
        val = normalized["webdav_skip_ssl_verify"]
        normalized["webdav_skip_ssl_verify"] = bool(val) if val is not None else False

    allow_private_explicit = "webdav_allow_private" in normalized
    if allow_private_explicit:
        normalized["webdav_allow_private"] = bool(normalized["webdav_allow_private"])

    # WebDAV 地址/用户名：去空白，空值归一为 None
    for key in ("webdav_url", "webdav_username"):
        if key in normalized:
            stripped = (normalized[key] or "").strip()
            normalized[key] = stripped or None

    # WebDAV 地址公网校验：保存即拒绝内网/元数据端点（若开启跳过 SSL 校验则允许内网）
    if normalized.get("webdav_url"):
        from backend.services.webdav_client import validate_webdav_url

        try:
            allow_private = bool(normalized.get("webdav_allow_private"))
            normalized["webdav_url"] = validate_webdav_url(
                normalized["webdav_url"], allow_private=allow_private
            )
        except ValueError as exc:
            # Before the private-address policy was split from TLS verification,
            # existing NAS configurations used skip_ssl_verify as their only
            # opt-in. Preserve those deployments once, unless the caller has
            # explicitly supplied the new private-address flag.
            if not allow_private_explicit and bool(
                normalized.get("webdav_skip_ssl_verify")
            ):
                normalized["webdav_allow_private"] = True
                normalized["webdav_url"] = validate_webdav_url(
                    normalized["webdav_url"], allow_private=True
                )
            else:
                raise ValueError(f"WebDAV 地址不被允许: {exc}") from exc

    # 全局代理：None 表示显式清除，空串表示不修改，非空则去空白后写入。
    if "global_proxy" in normalized:
        proxy = normalized["global_proxy"]
        if proxy is None:
            normalized["global_proxy"] = None
        elif str(proxy).strip() == "":
            normalized.pop("global_proxy")
        else:
            normalized["global_proxy"] = str(proxy).strip()

    # WebDAV 目录：去空白，空值回落默认目录
    if "webdav_remote_dir" in normalized:
        stripped = (normalized["webdav_remote_dir"] or "").strip()
        normalized["webdav_remote_dir"] = stripped or "tg-signpulse-backups"

    # 移除废弃的 s3_* 字段，避免遗留脏数据
    for s3_k in [k for k in normalized if k.startswith("s3_")]:
        normalized.pop(s3_k, None)

    if "require_proxy_for_telegram" in normalized:
        val = normalized["require_proxy_for_telegram"]
        normalized["require_proxy_for_telegram"] = (
            bool(val) if val is not None else False
        )

    # 推送矩阵 Webhook 与密钥：None 表示清除，空串表示保持原值，非空则去空白写入
    for key in (
        "wecom_webhook_url",
        "feishu_webhook_url",
        "dingtalk_webhook_url",
        "discord_webhook_url",
        "server_chan_send_key",
        "bark_url",
        "custom_url",
    ):
        if key in normalized:
            raw_v = normalized[key]
            if raw_v is None:
                normalized[key] = None
            elif str(raw_v).strip() == "":
                normalized.pop(key)
            else:
                normalized[key] = str(raw_v).strip()

    # Apprise 多行 URL 列表：None 表示清除，空串表示保持原值，非空按行归一化并限制上限 20 条
    if "apprise_urls" in normalized:
        raw_apprise = normalized["apprise_urls"]
        if raw_apprise is None:
            normalized["apprise_urls"] = None
        else:
            lines = [
                line.strip() for line in str(raw_apprise).splitlines() if line.strip()
            ]
            if not lines:
                normalized.pop("apprise_urls")
            elif len(lines) > 20:
                raise ValueError("Apprise URL 数量不能超过 20 条")
            else:
                normalized["apprise_urls"] = "\n".join(lines)

    if "backup_target" in normalized:
        target_val = str(normalized["backup_target"] or "").strip().lower()
        if target_val in {"auto", "webdav"}:
            normalized["backup_target"] = target_val
        else:
            normalized["backup_target"] = "auto"

    return normalized


# 导出脱敏占位符：导入侧 SECRET_MASKS 以此识别「不要用占位符覆盖真实密钥」，
# 与 SignTaskConfigMixin.AI_KEY_MASK 同源，保证导出写入与导入跳过口径一致
_EXPORT_MASK = "***MASKED***"
_SECRET_MASKS = frozenset({_EXPORT_MASK, "***", "MASKED", "REDACTED"})


# 导出即整值脱敏的字段名（小写比较）：推送凭据、AI/WebDAV 密钥、插件密钥等
_SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "api_hash",
        "configured_api_hash",
        "custom_api_hash",
        "webdav_password",
        "telegram_bot_token",
        "bot_token",
        "server_chan_send_key",
        "apprise_urls",
        "secret_token",
        "access_token",
        "auth_token",
        "token",
        "secret",
        "password",
        "passwd",
        "session_string",
    }
)

# URL 型字段：设备密钥/令牌位于路径首段，只替换该段，保留其余可读结构
_SECRET_PATH_KEY_FIELDS = frozenset({"bark_url"})

# Webhook 型字段：令牌位于固定路径段，导出时保留服务商 URL 结构但替换令牌。
_SECRET_PATH_TOKEN_FIELDS = frozenset({"feishu_webhook_url", "discord_webhook_url"})

# Webhook 型字段：令牌位于 query 参数，导出时替换参数值。
_URL_QUERY_SECRET_FIELDS = frozenset({"wecom_webhook_url", "dingtalk_webhook_url"})

# URL 型字段：脱敏 userinfo 内嵌凭据、query 凭据与常见 Webhook 路径令牌
_URL_CREDENTIAL_FIELDS = frozenset(
    {
        "custom_url",
        "url",
        "callback_url",
        "global_proxy",
        "webhook_url",
        "proxy",
        "proxy_url",
        "apprise_url",
    }
)

# 鉴权类响应头：整值脱敏，防止外部转发回调把令牌带出
_AUTH_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "apikey",
        "x-auth-token",
        "auth-token",
        "x-access-token",
        "access-token",
        "x-token",
        "cookie",
    }
)

# URL userinfo 内嵌凭据
_EMBEDDED_CRED_RE = re.compile(r"(?<=://)[^/@\s]+:[^/@\s]+@")
_URL_QUERY_SECRET_RE = re.compile(
    r"([?&](?:key|token|access_token|sendkey|secret)=)[^&#\s]+",
    re.IGNORECASE,
)
_FEISHU_PATH_TOKEN_RE = re.compile(
    r"(https?://[^/]+/open-apis/bot/v2/hook/)[^/?#\s]+",
    re.IGNORECASE,
)
_DISCORD_PATH_TOKEN_RE = re.compile(
    r"(https?://[^/]+/api/webhooks/\d+/)[^/?#\s]+",
    re.IGNORECASE,
)
_SLACK_PATH_TOKEN_RE = re.compile(
    r"(https?://hooks\.slack\.com/services/[^/?#\s]+/[^/?#\s]+/)[^/?#\s]+",
    re.IGNORECASE,
)
_TG_BOT_URL_TOKEN_RE = re.compile(
    r"(https?://api\.telegram\.org/bot)\d+:[A-Za-z0-9_-]+",
    re.IGNORECASE,
)

# Bark 设备密钥：scheme://host/<KEY>/... 的首段路径
_BARK_PATH_KEY_RE = re.compile(r"^(https?://[^/]+/)([^/]+)(/.*)?$", re.IGNORECASE)


def _scrub_bark_url(value: Any) -> Any:
    """Bark 设备密钥位于 URL 首段路径，按段替换保留其余结构。"""
    if not isinstance(value, str) or not value.strip():
        return value
    match = _BARK_PATH_KEY_RE.match(value.strip())
    if not match:
        return _EMBEDDED_CRED_RE.sub("***@", value)
    return f"{match.group(1)}{_EXPORT_MASK}{match.group(3) or ''}"


def _scrub_url_credentials(value: Any) -> Any:
    """脱敏 URL 中 userinfo、query 凭据与常见 Webhook 路径令牌。"""
    if not isinstance(value, str) or not value.strip():
        return value
    scrubbed = _EMBEDDED_CRED_RE.sub("***:***@", value)
    scrubbed = _scrub_path_token_url(scrubbed)
    return _URL_QUERY_SECRET_RE.sub(rf"\g<1>{_EXPORT_MASK}", scrubbed)


def _scrub_path_token_url(value: Any) -> Any:
    """替换 Feishu/Discord/Slack/Telegram Bot Webhook URL 中的路径令牌。"""
    if not isinstance(value, str) or not value.strip():
        return value
    scrubbed = _FEISHU_PATH_TOKEN_RE.sub(rf"\g<1>{_EXPORT_MASK}", value.strip())
    scrubbed = _DISCORD_PATH_TOKEN_RE.sub(rf"\g<1>{_EXPORT_MASK}", scrubbed)
    scrubbed = _SLACK_PATH_TOKEN_RE.sub(rf"\g<1>{_EXPORT_MASK}", scrubbed)
    return _TG_BOT_URL_TOKEN_RE.sub(rf"\g<1>{_EXPORT_MASK}", scrubbed)


def _is_masked_secret_value(value: Any) -> bool:
    """值是否为导出脱敏占位符（整值型或路径段型）。"""
    if not isinstance(value, str) or not value.strip():
        return False
    text = value.strip()
    if text in _SECRET_MASKS or _EXPORT_MASK in text:
        return True
    # 路径段脱敏：https://api.day.app/***MASKED***/title
    return any(
        f"/{mask}/" in text
        or text.endswith(f"/{mask}")
        or f"{mask}:{mask}@" in text
        or f"{mask}@" in text
        or f"={mask}" in text
        for mask in _SECRET_MASKS
    )


def _drop_masked_secret_fields(node: Any) -> Any:
    """递归移除值为脱敏占位符的密钥字段，避免导入时用占位符覆盖真实凭据。

    与 _scrub_export_secrets 对称：导出脱敏了哪些字段，导入就把哪些字段的
    占位值丢弃（该键整体移除，保留调用方已有的真实值）。
    """
    if isinstance(node, dict):
        cleaned: Dict[str, Any] = {}
        for key, value in node.items():
            name = str(key).strip().lower()
            if (
                name in _SECRET_FIELD_NAMES
                or name in _SECRET_PATH_KEY_FIELDS
                or name in _SECRET_PATH_TOKEN_FIELDS
                or name in _URL_QUERY_SECRET_FIELDS
                or name in _AUTH_HEADERS
                or name in _URL_CREDENTIAL_FIELDS
            ) and _is_masked_secret_value(value):
                continue
            cleaned[key] = _drop_masked_secret_fields(value)
        return cleaned
    if isinstance(node, list):
        return [_drop_masked_secret_fields(item) for item in node]
    return node


def _scrub_export_secrets(node: Any) -> Any:
    """递归脱敏导出载荷中的凭据字段（纯函数，可单独测试）。

    覆盖导出侧此前只处理四个顶层密钥、漏掉任务/监控配置内推送凭据的问题：
    Bark 设备密钥、自定义推送 URL 内嵌凭据、Server 酱 sendkey、
    外部转发回调的鉴权响应头。字段名不区分大小写。
    """
    if isinstance(node, dict):
        scrubbed: Dict[str, Any] = {}
        for key, value in node.items():
            name = str(key).strip().lower()
            if isinstance(value, str) and value.strip() and name in _AUTH_HEADERS:
                scrubbed[key] = _EXPORT_MASK
            elif name in _SECRET_PATH_KEY_FIELDS:
                scrubbed[key] = _scrub_bark_url(value)
            elif name in _SECRET_PATH_TOKEN_FIELDS:
                scrubbed[key] = _scrub_path_token_url(value)
            elif name in _URL_QUERY_SECRET_FIELDS:
                scrubbed[key] = _scrub_url_credentials(value)
            elif name in _URL_CREDENTIAL_FIELDS:
                scrubbed[key] = _scrub_url_credentials(value)
            elif name in _SECRET_FIELD_NAMES:
                scrubbed[key] = (
                    _EXPORT_MASK
                    if (isinstance(value, str) and value.strip())
                    else value
                )
            else:
                scrubbed[key] = _scrub_export_secrets(value)
        return scrubbed
    if isinstance(node, list):
        return [_scrub_export_secrets(item) for item in node]
    return node
