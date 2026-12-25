"""ConfigService 领域 Mixin（从 config.py 拆分）。

按配置领域划分：签到任务/导出导入、AI 配置、全局设置、Telegram 凭据。
共享的 JSON 读写、路径解析与单例组装仍留在 config.py。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.services.global_settings_secrets import (
    GLOBAL_SETTINGS_SECRET_FIELDS,
    build_global_settings_disk_payload,
    decrypt_global_settings_fields,
    encrypt_plaintext_global_settings_fields,
)
from backend.services.sign_task_config_inspect import validate_chats_regex_safety
from backend.utils.atomic_io import path_write_lock
from backend.utils.cache import TTLCache
from backend.utils.names import validate_storage_name
from backend.utils.storage import (
    clear_data_dir_override,
    is_writable_dir,
    load_data_dir_override,
    save_data_dir_override,
)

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


class SignTaskConfigMixin:
    """签到/监控任务配置文件 CRUD 与导入导出。"""

    def list_monitor_tasks(self) -> List[str]:
        """获取所有监控任务名称列表"""
        tasks = []

        if self.monitors_dir.exists():
            for task_dir in self.monitors_dir.iterdir():
                if task_dir.is_dir():
                    config_file = task_dir / "config.json"
                    if config_file.exists():
                        tasks.append(task_dir.name)

        return sorted(tasks)

    def _find_sign_task_dirs(self, task_name: str) -> List[Path]:
        matches = []
        if not self.signs_dir.exists():
            return matches

        # 1. 旧版结构: signs/task
        direct_dir = self.signs_dir / task_name
        if (direct_dir / "config.json").exists():
            matches.append(direct_dir)

        # 2. 新版结构: signs/account/task
        for acc_dir in self.signs_dir.iterdir():
            if acc_dir.is_dir():
                nested_task_dir = acc_dir / task_name
                if (nested_task_dir / "config.json").exists():
                    matches.append(nested_task_dir)

        return matches

    def get_sign_config(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Optional[Dict]:
        """
        获取签到任务配置

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            配置字典，如果不存在则返回 None
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            task_dir = self.signs_dir / account_name / task_name
            config_file = task_dir / "config.json"
            if not config_file.exists():
                return None
        else:
            matches = self._find_sign_task_dirs(task_name)
            if not matches:
                return None
            if len(matches) > 1:
                raise ValueError(
                    f"任务 {task_name} 存在于多个账号中，请指定 account_name"
                )
            task_dir = matches[0]
            config_file = task_dir / "config.json"

        return self._read_json_file(config_file)

    def save_sign_config(self, task_name: str, config: Dict) -> bool:
        """
        保存签到任务配置

        Args:
            task_name: 任务名称
            config: 配置字典

        Returns:
            是否成功保存
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        account_name = config.get("account_name", "")

        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            # 使用新版结构: signs/account/task
            task_dir = self.signs_dir / account_name / task_name
        else:
            # 兼容旧版或无账号: signs/task
            task_dir = self.signs_dir / task_name

        task_dir.mkdir(parents=True, exist_ok=True)
        config_file = task_dir / "config.json"

        return self._write_json_file(config_file, config)

    def delete_sign_config(
        self, task_name: str, account_name: Optional[str] = None
    ) -> bool:
        """
        删除签到任务配置

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            是否成功删除
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            task_dir = self.signs_dir / account_name / task_name
            if not task_dir.exists():
                return False
        else:
            matches = self._find_sign_task_dirs(task_name)
            if not matches:
                return False
            if len(matches) > 1:
                raise ValueError(
                    f"任务 {task_name} 存在于多个账号中，请指定 account_name"
                )
            task_dir = matches[0]

        try:
            # 删除配置文件
            config_file = task_dir / "config.json"
            if config_file.exists():
                config_file.unlink()

            # 删除签到记录文件
            record_file = task_dir / "sign_record.json"
            if record_file.exists():
                record_file.unlink()

            # 删除目录
            # 注意：如果是嵌套结构，这里只删除了任务目录，没有删除可能变空的账号目录
            # 这通常是可以接受的，或者我们可以检查父目录是否为空并删除
            import shutil

            shutil.rmtree(task_dir)

            return True
        except OSError:
            return False

    def export_sign_task(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Optional[str]:
        """
        导出签到任务配置为 JSON 字符串

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            JSON 字符串，如果任务不存在则返回 None
        """
        config = self.get_sign_config(task_name, account_name=account_name)

        if config is None:
            return None

        config = dict(config)
        config.pop("last_run", None)
        # Keep exported payload account-agnostic for cross-account imports.
        config.pop("account_name", None)

        # 添加元数据
        export_data = {
            "task_name": task_name,
            "task_type": "sign",
            "config": config,
        }

        # 递归脱敏：任务配置内的推送凭据（Bark 密钥 / 自定义 URL 内嵌凭据）同样
        # 不得随导出外泄；与全量导出口径一致
        return json.dumps(
            _scrub_export_secrets(export_data), ensure_ascii=False, indent=2
        )

    def import_sign_task(
        self,
        json_str: str,
        task_name: Optional[str] = None,
        account_name: Optional[str] = None,
    ) -> bool:
        """
        导入签到任务配置

        Args:
            json_str: JSON 字符串
            task_name: 新任务名称（可选，如果不提供则使用原名称）
            account_name: 新账号名称（可选，如果不提供则使用原名称）

        Returns:
            是否成功导入
        """
        return (
            self.import_named_sign_task(json_str, task_name, account_name) is not None
        )

    def import_named_sign_task(
        self,
        json_str: str,
        task_name: Optional[str] = None,
        account_name: Optional[str] = None,
    ) -> Optional[str]:
        """导入签到任务，返回规范化后的落盘名称或 None。"""
        try:
            data = json.loads(json_str)

            # 验证数据格式
            if "config" not in data:
                return None

            # 确定任务名称
            final_task_name = validate_storage_name(
                task_name or data.get("task_name", "imported_task"),
                field_name="task_name",
            )

            config = data["config"]
            if account_name:
                account_name = validate_storage_name(
                    account_name, field_name="account_name"
                )
                config["account_name"] = account_name

            # 脱敏占位不得作为真实凭据落盘：见到 ***MASKED*** 即丢弃该字段
            config = _drop_masked_secret_fields(config)

            # 导入同样要过正则安全判据，避免把灾难性回溯正则从导出文件带回
            chats = config.get("chats")
            if isinstance(chats, list):
                validate_chats_regex_safety(chats)

            saved = self.save_sign_config(final_task_name, config)
            return final_task_name if saved else None

        # ValueError（非法任务名 / 账号名 / 高风险正则）不在此处吞掉，
        # 向上抛给路由层转成带具体原因的 400
        except (json.JSONDecodeError, KeyError):
            return None

    # 导出脱敏占位；导入时若见到则跳过密钥写入，避免覆盖真实密钥
    AI_KEY_MASK = _EXPORT_MASK
    SECRET_MASKS = frozenset({AI_KEY_MASK, "***", "MASKED", "REDACTED", "***MASKED***"})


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


class ConfigExportMixin:
    """全量配置导出/导入。"""

    def export_all_configs(self) -> str:
        """
        导出业务配置（任务 / 监控 / 设置）。

        不含 sessions、数据库、执行历史。
        AI api_key / WebDAV 密码 / Bot Token 默认脱敏。
        """
        all_configs: Dict[str, Any] = {
            "_meta": {
                "format": "tg-signpulse-config-export",
                "version": 1,
                "includes": ["signs", "monitors", "settings"],
                "excludes": [
                    "sessions",
                    "db.sqlite",
                    "history",
                    "account_login_state",
                ],
                "notes": [
                    "配置迁移用：可导入；不含 Telegram 登录会话。",
                    "AI api_key / WebDAV 密码 / Bot Token 已脱敏；导入时不会用占位符覆盖现有密钥。",
                    "整机恢复请用面板「完整数据备份」tar.gz + 手动解压覆盖 data/。",
                ],
            },
            "signs": {},
            "monitors": {},
            "settings": {},
        }

        # 导出所有签到任务
        if self.signs_dir.exists():
            # 1. 扫描顶层 (旧版)
            for path in self.signs_dir.iterdir():
                if path.is_dir() and (path / "config.json").exists():
                    config = self._read_json_file(path / "config.json")
                    if config is not None:
                        config.pop("last_run", None)
                        key = path.name
                        if key in all_configs["signs"]:
                            key = f"{key}_{config.get('account_name', 'default')}"
                        all_configs["signs"][key] = config

                # 2. 扫描账号层
                if path.is_dir():
                    for task_dir in path.iterdir():
                        if task_dir.is_dir() and (task_dir / "config.json").exists():
                            config = self._read_json_file(task_dir / "config.json")
                            if config is not None:
                                config.pop("last_run", None)
                                key = f"{task_dir.name}_{path.name}"
                                account_name = config.get("account_name")
                                if account_name:
                                    key = f"{config.get('name', task_dir.name)}@{account_name}"
                                else:
                                    key = config.get("name", task_dir.name)

                                if key in all_configs["signs"]:
                                    import uuid

                                    key = f"{key}_{str(uuid.uuid4())[:8]}"

                                all_configs["signs"][key] = config

        # 导出所有监控任务
        for task_name in self.list_monitor_tasks():
            config_file = self.monitors_dir / task_name / "config.json"
            config = self._read_json_file(config_file)
            if config is not None:
                config.pop("last_run", None)
                all_configs["monitors"][task_name] = config

        # 导出设置 — 敏感字段脱敏
        ai_config = self.get_ai_config()
        if ai_config:
            ai_config = dict(ai_config)
            # 导出不对外暴露解密失败内部标记
            ai_config.pop("api_key_decrypt_failed", None)
            if ai_config.get("api_key"):
                ai_config["api_key"] = self.AI_KEY_MASK
                all_configs["_meta"]["ai_api_key_masked"] = True
            elif ai_config.get("api_key") is None:
                # 解密失败或空 key：导出侧用脱敏占位，避免把 None 误当可导入明文
                raw_file = self._read_json_file(self._get_ai_config_file()) or {}
                if raw_file.get("api_key"):
                    ai_config["api_key"] = self.AI_KEY_MASK
                    all_configs["_meta"]["ai_api_key_masked"] = True

        global_settings = dict(self.get_global_settings())
        # 来源是派生观测值；开关只在文件显式配置时导出，
        # 避免导入时把环境变量/默认推导值固化成文件值。
        gate_source = global_settings.pop("allow_community_plugins_source", None)
        if gate_source != "file":
            global_settings.pop("allow_community_plugins", None)
        if global_settings.get("webdav_password"):
            global_settings["webdav_password"] = self.AI_KEY_MASK
            all_configs["_meta"]["webdav_password_masked"] = True
        if global_settings.get("telegram_bot_token"):
            global_settings["telegram_bot_token"] = self.AI_KEY_MASK
            all_configs["_meta"]["telegram_bot_token_masked"] = True

        all_configs["settings"] = {
            "global": global_settings,
            "ai": ai_config,
            "telegram": self.get_telegram_config(),
        }

        # 收尾统一过一遍递归脱敏：四个文档化密钥已逐键替换（见上），
        # 这里补齐任务/监控配置内的推送凭据与转发回调鉴权头
        return json.dumps(
            _scrub_export_secrets(all_configs), ensure_ascii=False, indent=2
        )

    def import_all_configs(
        self, json_str: str, overwrite: bool = False
    ) -> Dict[str, Any]:
        """
        导入所有配置。

        根节点必须为对象；signs/monitors/settings 非 dict 时记入 errors 并按空处理。
        """
        result: Dict[str, Any] = {
            "signs_imported": 0,
            "signs_skipped": 0,
            "monitors_imported": 0,
            "monitors_skipped": 0,
            "settings_imported": 0,
            "settings_skipped": 0,
            "errors": [],
            "warnings": [],
        }

        try:
            data = json.loads(json_str)
            if not isinstance(data, dict):
                result["errors"].append("配置根节点必须是对象")
                result["message"] = "导入失败：根节点无效"
                return result

            signs = data.get("signs") or {}
            monitors = data.get("monitors") or {}
            if not isinstance(signs, dict):
                result["errors"].append("signs 字段格式无效")
                signs = {}
            if not isinstance(monitors, dict):
                result["errors"].append("monitors 字段格式无效")
                monitors = {}

            # 导入签到任务
            for key, config in signs.items():
                if not isinstance(config, dict):
                    result["errors"].append(
                        f"Failed to import sign task (invalid entry): {key}"
                    )
                    continue
                task_name = config.get("name")
                if not task_name:
                    task_name = key.split("@")[0]

                if not overwrite:
                    account_name = config.get("account_name")
                    exists = False
                    if account_name:
                        if (self.signs_dir / account_name / task_name).exists():
                            exists = True
                    else:
                        if (self.signs_dir / task_name).exists():
                            exists = True

                    if exists:
                        result["signs_skipped"] += 1
                        continue

                # 脱敏占位不得作为真实凭据落盘：见到 ***MASKED*** 即丢弃该字段
                config = _drop_masked_secret_fields(config)

                try:
                    if self.save_sign_config(task_name, config):
                        result["signs_imported"] += 1
                    else:
                        result["errors"].append(
                            f"Failed to import sign task: {task_name}"
                        )
                except ValueError as exc:
                    # 非法任务/账号名（save_sign_config 内部校验）不中断整体导入
                    result["errors"].append(
                        f"Failed to import sign task {task_name}: {exc}"
                    )

            # 导入监控任务
            for task_name, config in monitors.items():
                if not isinstance(config, dict):
                    result["errors"].append(
                        f"Failed to import monitor task (invalid entry): {task_name}"
                    )
                    continue
                try:
                    safe_name = validate_storage_name(
                        str(task_name), field_name="monitor task name"
                    )
                except ValueError as exc:
                    result["errors"].append(
                        f"Failed to import monitor task (invalid name): {task_name}: {exc}"
                    )
                    continue
                task_dir = self.monitors_dir / safe_name
                config_file = task_dir / "config.json"

                if not overwrite and config_file.exists():
                    result["monitors_skipped"] += 1
                    continue

                # 同签到任务：脱敏占位不得作为真实凭据落盘
                config = _drop_masked_secret_fields(config)

                task_dir.mkdir(parents=True, exist_ok=True)
                if self._write_json_file(config_file, config):
                    result["monitors_imported"] += 1
                else:
                    result["errors"].append(
                        f"Failed to import monitor task: {task_name}"
                    )

            # 导入设置
            settings_data = data.get("settings", {})

            if "global" in settings_data:
                try:
                    gs = dict(settings_data["global"] or {})
                    # 导出侧所有敏感字段统一经过同一套规则；导入时丢弃占位符，
                    # 避免新增密钥字段后再次出现“导出脱敏、导入回写占位符”。
                    masked_before = set(gs)
                    gs = _drop_masked_secret_fields(gs)
                    for secret_key in masked_before - set(gs):
                        result["warnings"].append(
                            f"{secret_key} is masked in export; kept existing"
                        )
                    if self.save_global_settings(gs):
                        result["settings_imported"] += 1
                    else:
                        result["errors"].append("Failed to import global settings")
                except Exception as e:
                    result["errors"].append(f"Failed to import global settings: {e}")

            # AI 配置：脱敏占位符不得覆盖现有密钥
            if "ai" in settings_data and settings_data["ai"]:
                try:
                    ai_conf = settings_data["ai"]
                    raw_key = str(ai_conf.get("api_key") or "").strip()
                    if not raw_key:
                        result["settings_skipped"] += 1
                        result["warnings"].append("AI config skipped: empty api_key")
                    elif raw_key in self.SECRET_MASKS:
                        result["settings_skipped"] += 1
                        result["warnings"].append(
                            "AI api_key is masked in export; kept existing key on server"
                        )
                        # 仍可更新 base_url / model（保留现有 key）
                        existing = self.get_ai_config() or {}
                        keep_key = str(existing.get("api_key") or "").strip()
                        if keep_key:
                            if self.save_ai_config(
                                keep_key,
                                ai_conf.get("base_url") or existing.get("base_url"),
                                ai_conf.get("model") or existing.get("model"),
                            ):
                                result["settings_imported"] += 1
                                result["warnings"].append(
                                    "AI base_url/model updated with existing api_key"
                                )
                    else:
                        if self.save_ai_config(
                            raw_key, ai_conf.get("base_url"), ai_conf.get("model")
                        ):
                            result["settings_imported"] += 1
                        else:
                            result["errors"].append("Failed to import AI config")
                except Exception as e:
                    result["errors"].append(f"Failed to import AI config: {e}")

            if "telegram" in settings_data:
                try:
                    tg_conf = settings_data["telegram"]
                    if (
                        tg_conf.get("is_custom")
                        and tg_conf.get("api_id")
                        and tg_conf.get("api_hash")
                    ):
                        if self.save_telegram_config(
                            str(tg_conf["api_id"]), tg_conf["api_hash"]
                        ):
                            result["settings_imported"] += 1
                        else:
                            result["errors"].append("Failed to import Telegram config")
                except Exception as e:
                    result["errors"].append(f"Failed to import Telegram config: {e}")

        except (json.JSONDecodeError, KeyError) as e:
            result["errors"].append(f"Invalid JSON format: {str(e)}")

        return result

    # ============ AI 配置 ============


class AIConfigMixin:
    """AI 配置读写与连通性测试。"""

    def _get_ai_config_file(self) -> Path:
        """获取 AI 配置文件路径"""
        return self.workdir / ".openai_config.json"

    def get_ai_config(self) -> Optional[Dict]:
        """
        获取 AI 配置，优先解密加密的 API Key，兼容旧版明文。

        返回值约定：
        - 整体 None：配置文件不存在或为空
        - api_key 非空字符串：解密后的明文（或旧版明文）
        - api_key 为 None 且 api_key_decrypt_failed=True：磁盘有密文但
          APP_SECRET_KEY 不匹配/损坏，业务路径视为「密钥不可用」
        - 磁盘上仍以 Fernet 密文存储

        Returns:
            配置字典，如果不存在则返回 None
        """
        config_file = self._get_ai_config_file()
        raw = self._read_json_file(config_file)
        if not raw:
            return None

        api_key = raw.get("api_key", "") or ""
        decrypt_failed = False
        if api_key:
            try:
                from tg_signer.security import decrypt_secret

                api_key = decrypt_secret(api_key) or ""
            except Exception as exc:
                _logger.warning(
                    "AI API Key 解密失败（可能 APP_SECRET_KEY 不匹配），"
                    "密钥不可用于外发；仅更新 model/base_url 时将保留磁盘密文: %s",
                    exc,
                )
                api_key = None
                decrypt_failed = True

        fallback_raw = raw.get("fallback_providers")
        fallback_providers: list[dict] = []
        if isinstance(fallback_raw, list):
            from tg_signer.security import decrypt_secret as _decrypt_secret

            for entry in fallback_raw:
                if not isinstance(entry, dict):
                    continue
                entry = dict(entry)
                enc_key = entry.get("api_key")
                if enc_key:
                    try:
                        entry["api_key"] = _decrypt_secret(enc_key) or ""
                    except Exception as exc:
                        # 单个备用密钥损坏不应拖垮整份配置
                        _logger.warning(
                            "备用 AI 节点密钥解密失败，跳过该节点 (%s): %s",
                            entry.get("base_url"),
                            exc,
                        )
                        continue
                fallback_providers.append(entry)

        provider = raw.get("provider")
        cf_account_id = raw.get("cloudflare_account_id")
        base_url = raw.get("base_url")
        model = raw.get("model")

        # 存量配置自适应识别（读时识别 CF URL / 模型自动转新格式，旧配置不失效）
        if not provider:
            if base_url:
                cf_match = re.search(
                    r"^https://api\.cloudflare\.com/client/v4/accounts/([a-fA-F0-9]{32})/ai(?:/|$)",
                    str(base_url).strip(),
                )
                if cf_match:
                    provider = "cloudflare"
                    if not cf_account_id:
                        cf_account_id = cf_match.group(1)
            if not provider and model and str(model).strip().startswith("@cf/"):
                provider = "cloudflare"
            if not provider:
                provider = "openai"

        if provider == "cloudflare" and not base_url and cf_account_id:
            base_url = (
                f"https://api.cloudflare.com/client/v4/accounts/{cf_account_id}/ai"
            )

        return {
            "api_key": api_key,
            "base_url": base_url,
            "model": model,
            "api_key_decrypt_failed": decrypt_failed,
            "fallback_providers": fallback_providers,
            "provider": provider,
            "cloudflare_account_id": cf_account_id,
            "allow_private_endpoints": bool(raw.get("allow_private_endpoints", False)),
        }

    @staticmethod
    def _is_masked_secret_placeholder(value: Optional[str]) -> bool:
        text = (value or "").strip()
        if not text:
            return False
        return "****" in text or text.endswith("***")

    def save_ai_config(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        fallback_providers: Optional[list[dict]] = None,
        provider: Optional[str] = None,
        cloudflare_account_id: Optional[str] = None,
        allow_private_endpoints: Optional[bool] = None,
    ) -> bool:
        """
        保存 AI 配置，API Key 使用 Fernet 加密存储

        Args:
            api_key: API Key / Token
            base_url: API Base URL（可选）
            model: 模型名称（可选）
            fallback_providers: 备用节点列表（可选）
            provider: 提供商类型（openai / openai_responses / anthropic / gemini / cloudflare）
            cloudflare_account_id: Cloudflare Account ID（32 位 hex）
            allow_private_endpoints: 是否允许内网/本地 AI 网关（默认 False）

        Returns:
            是否成功保存
        """
        from tg_signer.ai_protocols import (
            VALID_AI_PROVIDERS,
            normalize_ai_base_url,
            validate_ai_endpoint_url,
        )

        existing = self.get_ai_config() or {}
        existing_provider = existing.get("provider") or "openai"
        target_provider = (provider or existing_provider).strip().lower()

        if target_provider not in VALID_AI_PROVIDERS:
            raise ValueError(
                f"不支持的 AI 提供商类型: {target_provider}，"
                f"仅支持 {', '.join(sorted(VALID_AI_PROVIDERS))}"
            )

        effective_allow_private = (
            bool(allow_private_endpoints)
            if allow_private_endpoints is not None
            else bool(existing.get("allow_private_endpoints", False))
        )

        target_cf_id = cloudflare_account_id
        if target_provider == "cloudflare":
            if target_cf_id is not None:
                target_cf_id = str(target_cf_id).strip()
            if not target_cf_id:
                target_cf_id = existing.get("cloudflare_account_id")
            if target_cf_id and not re.fullmatch(r"[a-fA-F0-9]{32}", target_cf_id):
                raise ValueError("Cloudflare Account ID 必须为 32 位十六进制字符串")
            if not target_cf_id:
                raise ValueError("Cloudflare 提供商必须配置 32 位 Account ID")
            # P1: 目标为 cloudflare 时，必须严格以 target_cf_id 为准重建 base_url，
            # 丢弃外部残留的旧端点（如旧 OpenAI URL），防止 Token 错发
            base_url = (
                f"https://api.cloudflare.com/client/v4/accounts/{target_cf_id}/ai"
            )
            if not model:
                model = (
                    existing.get("model") or "@cf/meta/llama-3.2-11b-vision-instruct"
                )
        else:
            if existing_provider != target_provider:
                # 切换非 Cloudflare 提供商时，若残留为 CF 端点则置空
                if not base_url or "api.cloudflare.com" in str(base_url):
                    base_url = None

        if base_url:
            validate_ai_endpoint_url(
                str(base_url).strip(), allow_private=effective_allow_private
            )
        for entry in fallback_providers or []:
            entry_base = entry.get("base_url") if isinstance(entry, dict) else None
            if entry_base and "****" not in str(entry_base):
                validate_ai_endpoint_url(
                    str(entry_base).strip(), allow_private=effective_allow_private
                )

        raw_api_key = (api_key or "").strip()
        normalized_api_key = (
            "" if self._is_masked_secret_placeholder(raw_api_key) else raw_api_key
        )

        # D1 校验：切换 provider 时强制要求重新提供 key，禁止静默复用旧 provider 密钥
        if (
            existing
            and existing.get("api_key")
            and existing_provider != target_provider
            and not normalized_api_key
        ):
            raise ValueError(
                f"切换 AI 提供商（{existing_provider} -> {target_provider}）必须重新提供对应的 API Key/Token，禁止复用旧密钥"
            )

        # D1 扩展守卫：同 provider 内修改规范化后的 base_url 且未提供新 api_key 时拒绝沿用旧密钥
        if (
            existing
            and (existing.get("api_key") or existing.get("api_key_decrypt_failed"))
            and existing_provider == target_provider
            and target_provider != "cloudflare"
        ):
            old_norm_url = normalize_ai_base_url(existing.get("base_url"))
            new_norm_url = normalize_ai_base_url(base_url)
            if old_norm_url != new_norm_url and not normalized_api_key:
                raise ValueError(
                    "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                    "修改 AI Base URL 后必须重新填写 API Key，禁止将旧密钥发送到新端点"
                )

        final_api_key = normalized_api_key or (existing.get("api_key") or "")

        config_file = self._get_ai_config_file()
        existing_raw = self._read_json_file(config_file) or {}
        raw_disk_key = str(existing_raw.get("api_key") or "").strip()

        # 解密失败且本次未提供新 key：仅在 provider 未变更时保留磁盘密文
        keep_ciphertext = (
            existing_provider == target_provider
            and not normalized_api_key
            and not final_api_key
            and bool(existing.get("api_key_decrypt_failed"))
            and bool(raw_disk_key)
        )
        if not final_api_key and not keep_ciphertext:
            raise ValueError("API Key 不能为空")

        existing_raw["provider"] = target_provider
        existing_raw["allow_private_endpoints"] = effective_allow_private
        if target_provider == "cloudflare":
            if target_cf_id:
                existing_raw["cloudflare_account_id"] = target_cf_id
        else:
            existing_raw.pop("cloudflare_account_id", None)

        if keep_ciphertext:
            # 密文保持不动，仅写元数据字段
            existing_raw["base_url"] = base_url if base_url else None
            existing_raw["model"] = model if model else None
            if fallback_providers is not None:
                existing_raw["fallback_providers"] = self._encode_encrypted_fallbacks(
                    fallback_providers, existing_raw.get("fallback_providers")
                )
            return self._write_json_file(config_file, existing_raw)

        # 使用 Fernet 加密，但存储为 api_key 字段以兼容 OpenAIConfigManager
        try:
            from tg_signer.security import encrypt_secret

            existing_raw["api_key"] = encrypt_secret(str(final_api_key))
        except Exception as exc:
            _logger.error("AI API Key 加密失败，拒绝保存明文: %s", exc)
            raise ValueError("API Key 加密失败，请检查 APP_SECRET_KEY 配置") from exc

        existing_raw["base_url"] = base_url if base_url else None
        existing_raw["model"] = model if model else None
        if fallback_providers is not None:
            existing_raw["fallback_providers"] = self._encode_encrypted_fallbacks(
                fallback_providers, existing_raw.get("fallback_providers")
            )

        return self._write_json_file(config_file, existing_raw)

    @staticmethod
    def _encode_encrypted_fallbacks(
        fallback_providers: Optional[list[dict]],
        existing_raw: Optional[list[dict]] = None,
    ) -> Optional[list[dict]]:
        """把备用节点明文密钥加密为 Fernet 密文；空列表表示清空。

        api_key 留空时按 (base_url, model) 复用磁盘上已有的密文，
        以支持前端"留空表示不修改该节点密钥"的编辑体验。
        """
        if not fallback_providers:
            return None
        from tg_signer.ai_protocols import normalize_ai_base_url
        from tg_signer.security import encrypt_secret

        reused: dict[tuple, str] = {}
        reused_by_id: dict[str, dict] = {}
        for old in existing_raw or []:
            if not isinstance(old, dict):
                continue
            norm_old_url = normalize_ai_base_url(old.get("base_url"))
            key = (norm_old_url, old.get("model"))
            if old.get("api_key"):
                reused[key] = old["api_key"]
                reused_by_id[
                    old.get("id")
                    or fallback_provider_id(old.get("base_url"), old.get("model"))
                ] = old

        encoded: list[dict] = []
        for entry in fallback_providers:
            if not isinstance(entry, dict):
                continue
            raw_key = str(entry.get("api_key") or "").strip()
            api_key = (
                "" if AIConfigMixin._is_masked_secret_placeholder(raw_key) else raw_key
            )
            if api_key:
                ciphertext = encrypt_secret(api_key)
                old = reused_by_id.get(str(entry.get("id") or ""))
            else:
                old = reused_by_id.get(str(entry.get("id") or ""))
                incoming_url = str(entry.get("base_url") or "")
                old_norm_url = normalize_ai_base_url(old.get("base_url")) if old else ""
                inc_norm_url = normalize_ai_base_url(incoming_url)
                if old and ("****" in incoming_url or inc_norm_url == old_norm_url):
                    entry = {
                        **entry,
                        "base_url": old.get("base_url"),
                    }
                    ciphertext = old.get("api_key")
                elif old:
                    raise ValueError(
                        "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                        "备用 AI 节点 URL 已修改，请重新填写该节点的 API Key"
                    )
                else:
                    ciphertext = reused.get((inc_norm_url, entry.get("model")))
            if not ciphertext:
                continue
            encoded_item: dict[str, Any] = {
                "id": entry.get("id")
                or fallback_provider_id(entry.get("base_url"), entry.get("model")),
                "base_url": entry.get("base_url"),
                "model": entry.get("model"),
                "api_key": ciphertext,
            }
            resolved_provider = entry.get("provider") or (
                old.get("provider") if isinstance(old, dict) else None
            )
            if resolved_provider:
                encoded_item["provider"] = str(resolved_provider).strip().lower()
            encoded.append(encoded_item)
        return encoded

    def delete_ai_config(self) -> bool:
        """
        删除 AI 配置

        Returns:
            是否成功删除
        """
        config_file = self._get_ai_config_file()

        if not config_file.exists():
            return True

        try:
            config_file.unlink()
            return True
        except OSError:
            return False

    async def test_ai_connection(self) -> Dict:
        """
        测试 AI 连接。

        使用 get_ai_config() 拿到的明文 API Key 发起请求；
        不得把磁盘上的 Fernet 密文直接传给 OpenAI。
        """
        import time

        started_at = time.monotonic()
        config = self.get_ai_config()

        if not config:
            return {
                "success": False,
                "message": "未配置 AI API Key",
                "latency_ms": 0,
                "error_summary": "未配置 AI API Key",
            }

        api_key = (config.get("api_key") or "").strip()
        base_url = config.get("base_url")
        provider = (config.get("provider") or "openai").strip().lower()
        allow_private = bool(config.get("allow_private_endpoints", False))
        all_secrets = [api_key] + [
            str(p.get("api_key") or "").strip()
            for p in (config.get("fallback_providers") or [])
            if isinstance(p, dict) and p.get("api_key")
        ]
        from tg_signer.ai_protocols import (
            NATIVE_HTTP_AI_PROVIDERS,
            sanitize_ai_error,
            validate_ai_endpoint_url,
        )
        from tg_signer.ai_tools import (
            DEFAULT_MODEL,
            is_token_param_rejection_error,
            prefers_max_completion_tokens,
        )

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started_at) * 1000))

        def _sanitize_res(res: Dict[str, Any]) -> Dict[str, Any]:
            if not isinstance(res, dict):
                return res
            sanitized: Dict[str, Any] = {}
            for k, v in res.items():
                if isinstance(v, str):
                    sanitized[k] = sanitize_ai_error(
                        v, secrets=all_secrets, max_length=600
                    )
                elif isinstance(v, dict):
                    sanitized[k] = _sanitize_res(v)
                elif isinstance(v, list):
                    sanitized[k] = [
                        sanitize_ai_error(x, secrets=all_secrets, max_length=600)
                        if isinstance(x, str)
                        else x
                        for x in v
                    ]
                else:
                    sanitized[k] = v
            return sanitized

        model = config.get("model") or DEFAULT_MODEL

        if not api_key:
            return _sanitize_res(
                {
                    "success": False,
                    "message": "API Key 为空或解密失败",
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "API Key 为空或解密失败",
                }
            )

        # 防御：若仍是密文格式，说明解密链路异常，拒绝外发
        from tg_signer.security import is_encrypted_secret

        if is_encrypted_secret(api_key):
            return _sanitize_res(
                {
                    "success": False,
                    "message": "API Key 解密失败，请检查 APP_SECRET_KEY 后重新保存",
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "API Key 解密失败",
                }
            )

        if base_url:
            try:
                validate_ai_endpoint_url(
                    str(base_url).strip(), allow_private=allow_private
                )
            except ValueError as ve:
                safe_err = sanitize_ai_error(ve, secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"AI Base URL 不安全或格式无效: {safe_err}",
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_err,
                    }
                )

        if provider in NATIVE_HTTP_AI_PROVIDERS:
            try:
                from tg_signer.ai_failover import AIProviderManager, ProviderConfig

                manager = AIProviderManager(total_deadline=20.0)
                provider_cfg = ProviderConfig(
                    id=f"test-{provider}",
                    base_url=str(base_url or ""),
                    api_key=api_key,
                    model=model,
                    timeout=18.0,
                    provider_type=provider,
                    allow_private=allow_private,
                )
                result = await manager.dispatch_request(
                    payload={
                        "model": model,
                        "messages": [
                            {"role": "user", "content": "Say 'test ok' in 2 words"}
                        ],
                        "max_tokens": 64,
                    },
                    providers=[provider_cfg],
                    abort_on_config_error=True,
                )
                content = (
                    result.get("choices", [{}])[0].get("message", {}).get("content", "")
                )
                return _sanitize_res(
                    {
                        "success": True,
                        "message": f"连接成功！模型响应: {content}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": None,
                    }
                )
            except Exception as e:
                safe_msg = sanitize_ai_error(e, secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"连接失败: {safe_msg}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_msg,
                    }
                )

        from tg_signer.ai_tools import is_cloudflare_vision

        if is_cloudflare_vision(model=model, base_url=base_url, provider=provider):
            try:
                from tg_signer.ai_tools import AITools

                ai_tools = AITools(
                    {"api_key": api_key, "base_url": base_url, "model": model}
                )
                # 连通性探测必须走和生产完全同一条视觉请求代码路径（使用合法 1x1 PNG）
                answer = await ai_tools._cloudflare_vision_query(
                    TINY_1X1_PNG,
                    "Say test ok in 2 words",
                    model=model,
                    max_tokens=64,
                )
                if not answer or not isinstance(answer, str) or not answer.strip():
                    return _sanitize_res(
                        {
                            "success": False,
                            "message": "连接失败: Cloudflare 响应中未包含有效 answer",
                            "model_used": model,
                            "latency_ms": _elapsed_ms(),
                            "error_summary": "Cloudflare 响应中未包含有效 answer",
                        }
                    )
                return _sanitize_res(
                    {
                        "success": True,
                        "message": f"连接成功！Cloudflare 响应: {answer.strip()}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": None,
                    }
                )
            except Exception as e:
                err_parts = [str(e)]
                curr = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
                while curr is not None:
                    if str(curr):
                        err_parts.append(str(curr))
                    curr = getattr(curr, "__cause__", None) or getattr(
                        curr, "__context__", None
                    )
                safe_msg = sanitize_ai_error(" | ".join(err_parts), secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"连接失败: {safe_msg}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_msg,
                    }
                )

        try:
            from openai import AsyncOpenAI

            from tg_signer.version import get_user_agent

            client = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                default_headers={"User-Agent": get_user_agent("SettingsTest")},
            )

            # 发送测试请求，自适应兼容新模型（如 gpt-5 / o 系列废弃 max_tokens 改用 max_completion_tokens）
            token_key = (
                "max_completion_tokens"
                if prefers_max_completion_tokens(model)
                else "max_tokens"
            )
            # 推理模型的 max_completion_tokens 包含 reasoning tokens，给 64 以免被思考过程耗尽产生空响应
            test_tokens = 64 if token_key == "max_completion_tokens" else 10
            request_kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": "Say 'test ok' in 2 words"}],
                token_key: test_tokens,
            }

            try:
                response = await client.chat.completions.create(**request_kwargs)
            except Exception as e:
                token_reject = is_token_param_rejection_error(e)
                if token_reject:
                    alt_token_key = (
                        "max_completion_tokens"
                        if token_reject == "max_tokens"
                        else "max_tokens"
                    )
                    request_kwargs.pop(token_reject, None)
                    request_kwargs[alt_token_key] = (
                        64 if alt_token_key == "max_completion_tokens" else 10
                    )
                    response = await client.chat.completions.create(**request_kwargs)
                else:
                    raise

            return _sanitize_res(
                {
                    "success": True,
                    "message": f"连接成功！模型响应: {response.choices[0].message.content}",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": None,
                }
            )

        except ImportError:
            return _sanitize_res(
                {
                    "success": False,
                    "message": "未安装 openai 库，请运行: pip install openai",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "未安装 openai 库",
                }
            )
        except Exception as e:
            err_parts = [str(e)]
            curr = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
            while curr is not None:
                if str(curr):
                    err_parts.append(str(curr))
                curr = getattr(curr, "__cause__", None) or getattr(
                    curr, "__context__", None
                )
            safe_msg = sanitize_ai_error(" | ".join(err_parts), secrets=all_secrets)
            return _sanitize_res(
                {
                    "success": False,
                    "message": f"连接失败: {safe_msg}",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": safe_msg,
                }
            )

    # ============ 全局设置 ============


class GlobalSettingsMixin:
    """全局设置读写与导入预览。"""

    def _global_settings_cache(self) -> TTLCache:
        """全局设置 TTL 缓存（惰性初始化，避免 Mixin 无 __init__ 时失效）。"""
        cache = getattr(self, "_gs_cache", None)
        if cache is None:
            cache = TTLCache(maxsize=2, ttl=GLOBAL_SETTINGS_CACHE_TTL)
            self._gs_cache = cache
        return cache

    def invalidate_global_settings_cache(self) -> None:
        """丢弃全局设置读取缓存，供需要读取磁盘最新值的调用方使用。"""
        self._global_settings_cache().delete(str(self._get_global_settings_file()))

    def _get_global_settings_file(self) -> Path:
        """获取全局设置文件路径"""
        return self.workdir / ".global_settings.json"

    def get_global_settings(self) -> Dict:
        """
        获取全局设置（敏感字段返回解密后的明文）。

        Returns:
            设置字典
        """
        config_file = self._get_global_settings_file()
        cached = self._global_settings_cache().get(str(config_file))
        if cached is not None:
            return cached

        raw_file = self._read_json_file(config_file)
        if not isinstance(raw_file, dict):
            raw_file = {}
        settings, needs_migration = self._build_global_settings(raw_file)
        self._global_settings_cache().set(str(config_file), settings)
        if needs_migration:
            # 旧明文敏感字段透明迁移为密文；写失败不影响本次读取
            self._migrate_global_settings_file(config_file)
        return settings

    def _build_global_settings(
        self, raw_file: Dict[str, Any]
    ) -> tuple[Dict[str, Any], bool]:
        """根据磁盘原始 JSON 构造内存设置（敏感字段解密为明文）。"""
        override_data_dir = load_data_dir_override()
        default_settings = {
            "sign_interval": None,  # None 表示使用随机 1-120 秒
            "log_retention_days": 7,
            "data_dir": str(override_data_dir) if override_data_dir else None,
            "global_proxy": None,
            "tg_global_concurrency": None,  # None 表示使用动态默认 min(cpu_count, 5)
            "device_keepalive_enabled": True,
            "device_keepalive_interval_days": 30,
            "telegram_bot_notify_enabled": False,
            "telegram_bot_login_notify_enabled": False,
            "telegram_bot_task_failure_enabled": True,
            "telegram_bot_task_success_enabled": False,
            "telegram_bot_quiet_hours_enabled": False,
            "telegram_bot_quiet_hours_start": "23:00",
            "telegram_bot_quiet_hours_end": "07:00",
            "telegram_bot_token": None,
            "telegram_bot_chat_id": None,
            "telegram_bot_message_thread_id": None,
            # ChatOps 默认关闭：开启需显式配置管理员 chat_id 与发送者 user_id 白名单
            "telegram_bot_chatops_enabled": False,
            "telegram_bot_admin_user_ids": None,
            "sign_task_execution_timeout": None,
            "sign_task_reply_timeout": None,
            "sign_task_retry_keywords": None,
            "sign_task_retry_interval": None,
            "sign_task_retry_max_attempts": None,
            "sign_task_account_cooldown": None,
            "sign_task_flow_retry_attempts": None,
            "sign_task_history_max_age_days": None,
            "ai_vision_timeout": None,
            "ai_vision_retry_attempts": None,
            "ai_vision_reasoning_effort": None,
            "auto_backup_enabled": False,
            "auto_backup_interval_hours": 24,
            "auto_backup_keep": 3,
            "webdav_url": None,
            "webdav_username": None,
            "webdav_password": None,
            "webdav_remote_dir": "tg-signpulse-backups",
            "webdav_skip_ssl_verify": False,
            "webdav_allow_private": False,
            "require_proxy_for_telegram": False,
            "backup_target": "auto",
            "allow_community_plugins": False,
        }

        file_settings, needs_migration, _ = decrypt_global_settings_fields(raw_file)
        settings = dict(default_settings)
        settings.update(file_settings)
        # 彻底移除遗留废弃的 s3_* 历史字段
        for s3_k in [k for k in list(settings.keys()) if k.startswith("s3_")]:
            settings.pop(s3_k, None)
        # 社区插件开关优先级：设置文件显式键 > 环境变量 > 默认 false。
        # source 仅用于观测，不落盘（save_global_settings 会剔除）。
        if "allow_community_plugins" in file_settings:
            settings["allow_community_plugins"] = _coerce_community_gate(
                file_settings["allow_community_plugins"]
            )
            settings["allow_community_plugins_source"] = "file"
        else:
            env_gate = _env_allow_community_plugins()
            if env_gate is None:
                settings["allow_community_plugins"] = False
                settings["allow_community_plugins_source"] = "default"
            else:
                settings["allow_community_plugins"] = env_gate
                settings["allow_community_plugins_source"] = "env"
        # 时区：文件值优先，否则回退环境/核心配置（静默时段等依赖）
        if not settings.get("timezone"):
            try:
                settings["timezone"] = get_settings().timezone
            except Exception:
                settings.setdefault("timezone", "Asia/Hong_Kong")
        return settings, needs_migration

    def _migrate_global_settings_file(self, config_file: Path) -> None:
        """将旧明文敏感字段原子迁移为密文（0600）；失败仅告警不阻塞读取。"""
        try:
            with path_write_lock(config_file):
                latest = self._read_json_file(config_file)
                if not isinstance(latest, dict):
                    return
                encrypted = encrypt_plaintext_global_settings_fields(latest)
                if encrypted == latest:
                    return
                if not self._write_json_file(config_file, encrypted):
                    _logger.warning(
                        "全局设置明文敏感字段迁移加密写盘失败，将在下次读取重试"
                    )
        except Exception as exc:
            _logger.warning(
                "全局设置明文敏感字段迁移加密失败（不影响读取）: %s",
                type(exc).__name__,
            )

    def get_global_proxy(self) -> Optional[str]:
        """读取全局代理（global_proxy），未配置返回 None。

        统一入口：各模块需要"账号代理优先、全局兜底"时先取此值，
        避免直接散落 ``get_global_settings().get("global_proxy")`` 魔法键。
        """
        return self.get_global_settings().get("global_proxy")

    def require_proxy_for_telegram(self) -> bool:
        """是否要求 Telegram 连接必须使用代理（全局硬熔断）。"""
        return bool(self.get_global_settings().get("require_proxy_for_telegram", False))

    def save_global_settings(self, settings: Dict) -> bool:
        """
        保存全局设置

        Args:
            settings: 设置字典

        Returns:
            是否成功保存
        """
        settings = normalize_global_settings(settings)
        # 来源字段是只读观测值，任何调用方（含配置导入）都不得把它写回磁盘
        settings.pop("allow_community_plugins_source", None)
        # 掩码占位表示保持现有凭据：不得把占位符当真实密钥加密落盘
        for secret_field in GLOBAL_SETTINGS_SECRET_FIELDS:
            if secret_field in settings and _is_masked_secret_value(
                settings[secret_field]
            ):
                settings.pop(secret_field)
        config_file = self._get_global_settings_file()
        # 保存前丢弃读取缓存并直接读取磁盘快照，避免用外部编辑前的旧快照覆盖
        self.invalidate_global_settings_cache()
        raw_disk = self._read_json_file(config_file)
        if not isinstance(raw_disk, dict):
            raw_disk = {}
        merged, _ = self._build_global_settings(raw_disk)
        merged = dict(merged)
        # source 是只读观测字段，不写盘
        gate_source = merged.pop("allow_community_plugins_source", None)
        posted_gate = "allow_community_plugins" in settings
        merged.update(settings)
        # 文件从未显式保存该键时，不把 env/默认推导值固化进设置文件，
        # 保证「文件 > 环境变量 > 默认」的优先级不会因保存其他字段而被隐式改写。
        if not posted_gate and gate_source != "file":
            merged.pop("allow_community_plugins", None)
        # 彻底清除历史 s3_* 字段，确保不会写回磁盘
        for k in [k for k in list(merged.keys()) if k.startswith("s3_")]:
            merged.pop(k, None)

        # 校验时区格式（防止导入配置等绕过路由层校验）
        tz_value = merged.get("timezone")
        if tz_value:
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(str(tz_value))
            except Exception:
                raise ValueError(f"无效的时区: {tz_value}")

        data_dir_value = merged.get("data_dir")
        if isinstance(data_dir_value, str):
            data_dir_value = data_dir_value.strip()
        if data_dir_value:
            resolved = Path(str(data_dir_value)).expanduser()
            resolved.mkdir(parents=True, exist_ok=True)
            if not is_writable_dir(resolved):
                raise ValueError(f"数据路径不可写: {resolved}")
            save_data_dir_override(resolved)
            merged["data_dir"] = str(resolved)
        elif data_dir_value is None or data_dir_value == "":
            clear_data_dir_override()
            merged["data_dir"] = None

        try:
            disk_payload = build_global_settings_disk_payload(
                merged=merged,
                incoming=settings,
                raw_disk=raw_disk,
            )
        except Exception as exc:
            # 加密失败时拒绝写盘，避免把敏感明文落盘
            _logger.error(
                "全局设置敏感字段加密失败，拒绝写入明文: %s", type(exc).__name__
            )
            return False

        if not self._write_json_file(config_file, disk_payload):
            return False

        # 写盘成功后失效缓存，保证后续读取拿到最新值
        self._global_settings_cache().delete(str(config_file))

        # Apply concurrency change at runtime
        concurrency_val = merged.get("tg_global_concurrency")
        if concurrency_val is not None:
            try:
                from backend.utils.tg_session import update_global_semaphore

                update_global_semaphore(int(concurrency_val))
            except Exception as exc:
                # 已写盘成功但运行时未生效，必须可观测，避免面板显示与运行不一致
                _logger.warning(
                    "应用 tg_global_concurrency=%s 到运行时信号量失败: %s",
                    concurrency_val,
                    exc,
                )

        # 同步高级参数到环境变量，供 tg_signer 等仍读 env 的路径使用
        apply_global_settings_to_env(merged)

        # 社区插件开关被显式写入时立即重建注册表，让停用/恢复当场生效；
        # 其余调用方只写各自字段，不会误触发重载。
        if posted_gate:
            try:
                from backend.services.plugins import reload_plugins_registry

                reload_plugins_registry()
            except Exception as exc:
                _logger.warning("社区插件开关变更后重载插件失败: %s", exc)

        return True

    def preview_import_all(self, json_str: str) -> Dict[str, Any]:
        """预览导入内容，不写盘。"""
        errors: List[str] = []
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            return {
                "signs_count": 0,
                "monitors_count": 0,
                "settings_keys": [],
                "conflicts": [],
                "errors": [str(e)],
            }
        if not isinstance(data, dict):
            return {
                "signs_count": 0,
                "monitors_count": 0,
                "settings_keys": [],
                "conflicts": [],
                "errors": ["配置根节点必须是对象"],
            }

        signs = data.get("signs") or {}
        monitors = data.get("monitors") or {}
        settings_data = data.get("settings") or {}
        if not isinstance(signs, dict):
            signs = {}
            errors.append("signs 字段格式无效")
        if not isinstance(monitors, dict):
            monitors = {}
            errors.append("monitors 字段格式无效")
        if not isinstance(settings_data, dict):
            settings_data = {}

        conflicts: List[str] = []
        for key, config in signs.items():
            task_name = ""
            account_name = None
            if isinstance(config, dict):
                task_name = str(config.get("name") or key.split("@")[0])
                account_name = config.get("account_name")
            else:
                task_name = str(key.split("@")[0])
            exists = False
            if account_name:
                exists = (self.signs_dir / str(account_name) / task_name).exists()
            else:
                exists = (self.signs_dir / task_name).exists() or bool(
                    self._find_sign_task_dirs(task_name)
                )
            if exists:
                conflicts.append(f"sign:{task_name}")

        for task_name in monitors:
            if (self.monitors_dir / str(task_name) / "config.json").exists():
                conflicts.append(f"monitor:{task_name}")

        settings_keys: List[str] = []
        for section in ("global", "ai", "telegram"):
            if section in settings_data and settings_data[section]:
                settings_keys.append(section)

        return {
            "signs_count": len(signs),
            "monitors_count": len(monitors),
            "settings_keys": settings_keys,
            "conflicts": conflicts,
            "errors": errors,
        }

    # ============ Telegram API 配置 ============

    # 默认的 Telegram API 凭证
    # 说明：这是上游 tg-signer 项目内置的【公开默认凭据】，面向所有用户的兜底值，
    # 并非本项目的私有密钥泄露；保留它是为了未配置自有凭据的用户可直接使用。
    # 共享凭据的 API 限额为所有使用者共用，建议用户通过 TG_API_ID/TG_API_HASH
    # 环境变量或面板设置项配置从 my.telegram.org 申请的自有凭据。
    DEFAULT_TG_API_ID = "611335"
    DEFAULT_TG_API_HASH = "d524b414d21f4d37f08684c1df41ac9c"


class TelegramConfigMixin:
    """Telegram API 凭据配置。"""

    def _get_telegram_config_file(self) -> Path:
        """获取 Telegram API 配置文件路径"""
        return self.workdir / ".telegram_api.json"

    def get_telegram_config(self) -> Dict:
        """
        获取 Telegram API 配置

        Returns:
            配置字典，包含 api_id, api_hash, is_custom (是否为自定义配置)、
            configured (面板是否写入了配置)、configured_api_id / configured_api_hash
            （面板原始值，可能为单边，供凭据解析器 fail-closed 判定）。
        """
        config_file = self._get_telegram_config_file()

        default_config = {
            "api_id": self.DEFAULT_TG_API_ID,
            "api_hash": self.DEFAULT_TG_API_HASH,
            "is_custom": False,
            "configured": False,
            "configured_api_id": None,
            "configured_api_hash": None,
        }

        config = self._read_json_file(config_file)
        if not isinstance(config, dict):
            _warn_default_tg_credentials_once()
            return default_config

        raw_id = config.get("api_id")
        raw_hash = config.get("api_hash")
        configured_id = str(raw_id).strip() if raw_id not in (None, "") else ""
        configured_hash = str(raw_hash).strip() if raw_hash not in (None, "") else ""

        # 面板完整配置：直接使用面板值
        if configured_id and configured_hash:
            return {
                "api_id": configured_id,
                "api_hash": configured_hash,
                "is_custom": True,
                "configured": True,
                "configured_api_id": configured_id,
                "configured_api_hash": configured_hash,
            }

        # 面板单边配置：保留原始值并标记 configured，解析器会据此 fail-closed，
        # 绝不把单边面板值与环境变量/内置默认值拼接。
        if configured_id or configured_hash:
            _warn_default_tg_credentials_once()
            return {
                **default_config,
                "configured": True,
                "configured_api_id": configured_id or None,
                "configured_api_hash": configured_hash or None,
            }

        _warn_default_tg_credentials_once()
        return default_config

    def save_telegram_config(self, api_id: str, api_hash: str) -> bool:
        """
        保存 Telegram API 配置

        Args:
            api_id: Telegram API ID
            api_hash: Telegram API Hash

        Returns:
            是否成功保存
        """
        config = {
            "api_id": api_id,
            "api_hash": api_hash,
        }

        config_file = self._get_telegram_config_file()

        return self._write_json_file(config_file, config)

    def reset_telegram_config(self) -> bool:
        """
        重置 Telegram API 配置（恢复默认）

        Returns:
            是否成功重置
        """
        config_file = self._get_telegram_config_file()

        if not config_file.exists():
            return True

        try:
            config_file.unlink()
            return True
        except OSError:
            return False
