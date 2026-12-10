"""运行时可改设置解析：global_settings 优先，环境变量兜底。"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from tg_signer.reply_settings import (
    DEFAULT_RETRY_KEYWORDS as DEFAULT_RETRY_KEYWORDS,
)
from tg_signer.reply_settings import (
    parse_retry_keywords,
)
from tg_signer.utils import clamp


def _global_settings() -> Dict[str, Any]:
    try:
        from backend.services.config import get_config_service

        return get_config_service().get_global_settings() or {}
    except Exception:
        return {}


def resolve_int_setting(
    global_cfg: Dict[str, Any],
    key: str,
    env_name: str,
    default: int,
    *,
    min_v: Optional[int] = None,
    max_v: Optional[int] = None,
) -> int:
    """解析整数配置：面板 global 优先，其次环境变量，最后默认值。"""
    if not isinstance(global_cfg, dict):
        global_cfg = {}
    if min_v is not None and max_v is not None and min_v > max_v:
        min_v, max_v = max_v, min_v
    raw: Any = None
    if (
        key in global_cfg
        and global_cfg[key] is not None
        and str(global_cfg[key]).strip() != ""
    ):
        raw = global_cfg[key]
    else:
        env_raw = os.getenv(env_name)
        if env_raw is not None and str(env_raw).strip() != "":
            raw = env_raw
        else:
            raw = default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    if min_v is not None:
        value = max(min_v, value)
    if max_v is not None:
        value = min(max_v, value)
    return value


def get_execution_timeout() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_execution_timeout",
        "SIGN_TASK_EXECUTION_TIMEOUT",
        300,
        min_v=30,
        max_v=3600,
    )


def get_reply_timeout() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_reply_timeout",
        "SIGN_TASK_REPLY_TIMEOUT",
        90,
        min_v=30,
        max_v=3600,
    )


def get_retry_interval() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_retry_interval",
        "SIGN_TASK_RETRY_INTERVAL",
        10,
        min_v=1,
        max_v=300,
    )


def get_retry_max_attempts() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_retry_max_attempts",
        "SIGN_TASK_RETRY_MAX_ATTEMPTS",
        3,
        min_v=0,
        max_v=10,
    )


def get_retry_keywords() -> list[str]:
    cfg = _global_settings()
    raw = cfg.get("sign_task_retry_keywords")
    if raw is None or str(raw).strip() == "":
        env_raw = os.getenv("SIGN_TASK_RETRY_KEYWORDS")
        raw = env_raw if env_raw is not None and str(env_raw).strip() != "" else None
    return parse_retry_keywords(raw)


def get_account_cooldown() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_account_cooldown",
        "SIGN_TASK_ACCOUNT_COOLDOWN",
        5,
        min_v=0,
        max_v=600,
    )


def get_flow_retry_attempts() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_flow_retry_attempts",
        "SIGN_TASK_FLOW_RETRY_ATTEMPTS",
        1,
        min_v=1,
        max_v=10,
    )


def get_history_max_age_days() -> int:
    return resolve_int_setting(
        _global_settings(),
        "sign_task_history_max_age_days",
        "SIGN_TASK_HISTORY_MAX_AGE_DAYS",
        3,
        min_v=1,
        max_v=90,
    )


def get_sign_interval_seconds() -> Optional[int]:
    """返回签到账号间隔秒数；None 表示使用随机间隔。"""
    cfg = _global_settings()
    raw = cfg.get("sign_interval")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return clamp(value, 0, 3600)


def _parse_bool_setting(value: Any, *, default: bool) -> bool:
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
    return default


def get_durable_execution_enabled() -> bool:
    """是否在持久执行队列 Worker 上启用持久检查点 / UNCERTAIN 恢复（默认开启）。

    面板全局设置 ``durable_execution_enabled`` 优先；未配置时读取
    ``APP_DURABLE_EXECUTION_ENABLED``，仍为空则默认开启。关闭或 durable 初始化
    失败时，Worker 自动回退原有 ``run_task_with_logs`` 直接执行链路。
    """
    cfg = _global_settings()
    if isinstance(cfg, dict):
        raw = cfg.get("durable_execution_enabled")
        if raw is not None and str(raw).strip() != "":
            return _parse_bool_setting(raw, default=True)
    env_raw = os.getenv("APP_DURABLE_EXECUTION_ENABLED")
    if env_raw is not None and str(env_raw).strip() != "":
        return _parse_bool_setting(env_raw, default=True)
    return True


def get_gateway_enabled() -> bool:
    """是否让默认执行路径经统一 Telegram Gateway（默认开启）。

    面板全局设置 ``gateway_enabled`` 优先；未配置时读取
    ``APP_GATEWAY_ENABLED``，仍为空则默认开启。关闭或 Gateway 初始化/绑定
    失败时，签到与关键词监听自动回退既有 ``client.py`` 引用计数直连链路。
    """
    cfg = _global_settings()
    if isinstance(cfg, dict):
        raw = cfg.get("gateway_enabled")
        if raw is not None and str(raw).strip() != "":
            return _parse_bool_setting(raw, default=True)
    env_raw = os.getenv("APP_GATEWAY_ENABLED")
    if env_raw is not None and str(env_raw).strip() != "":
        return _parse_bool_setting(env_raw, default=True)
    return True


def get_execution_queue_enabled() -> bool:
    """是否启用持久执行队列（默认开启）。

    面板全局设置 ``execution_queue_enabled`` 优先；未配置时读取
    ``APP_EXECUTION_QUEUE_ENABLED``，仍为空则默认开启。该开关只影响
    调度触发是否先入队，关闭/Worker 不可用时自动回退原有 APScheduler
    直接执行链路。
    """
    cfg = _global_settings()
    if isinstance(cfg, dict):
        raw = cfg.get("execution_queue_enabled")
        if raw is not None and str(raw).strip() != "":
            return _parse_bool_setting(raw, default=True)
    env_raw = os.getenv("APP_EXECUTION_QUEUE_ENABLED")
    if env_raw is not None and str(env_raw).strip() != "":
        return _parse_bool_setting(env_raw, default=True)
    return True
