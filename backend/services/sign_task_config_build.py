"""
签到配置字典构造、存储字段读取与账号引用改名

从 SignTaskService create/update/rename 路径抽离的纯函数。
"""

from __future__ import annotations

from math import isfinite
from typing import Any, Dict, List, Mapping, MutableMapping, Optional

from backend.services.notification_channels import normalize_channel_ids
from tg_signer.semantic.models import config_revision

# 共享默认值：build_sign_task_config 与 resolve_update_field_values 统一引用，
# 避免两处默认值漂移。
_DEFAULT_TASK_FIELDS: Dict[str, Any] = {
    "random_seconds": 0,
    "jitter_seconds": 0,
    "sign_interval": 1,
    "execution_mode": "fixed",
    "range_start": "",
    "range_end": "",
    "notify_on_failure": True,
    "notify_on_success": True,
    "notify_channel_ids": [],
    "retry_count": 3,
    "enabled": True,
    "sign_at": "08:00",
    "chats": [],
    "tags": [],
    "adaptive_schedule_enabled": False,
    "adaptive_schedule_patterns": [],
    "adaptive_schedule_padding_seconds": 30,
    "next_task_on_success": "",
    "next_task_delay_seconds": 2,
    "execution_engine": None,
    "template_id": "",
    "metric_rules": [],
}

MAX_TASK_TAGS = 20


def _normalize_execution_engine(value: Optional[str]) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    normalized = str(value).strip().lower()
    if normalized not in {"v3", "v4"}:
        raise ValueError("execution_engine must be either 'v3' or 'v4'")
    return normalized


MAX_TASK_TAG_LENGTH = 50
MAX_TASK_TAGS_TOTAL_LENGTH = 500


def _normalize_metric_rules(raw: Any) -> List[Dict[str, Any]]:
    """数值抽取规则：空配置表示使用内置通用规则（运行时再展开）。"""
    if not isinstance(raw, list) or not raw:
        return []
    cleaned: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        pattern = str(item.get("pattern") or "").strip()
        if not key or not pattern:
            continue
        try:
            rank = int(item.get("rank") or 0)
        except (TypeError, ValueError, OverflowError):
            rank = 0
        cleaned.append(
            {
                "key": key,
                "pattern": pattern,
                "unit": str(item.get("unit") or "").strip(),
                "source": str(item.get("source") or "reply").strip() or "reply",
                "rank": rank,
            }
        )
    return cleaned


def normalize_task_tags(tags: Optional[List[str]]) -> List[str]:
    """清洗并限制任务标签，统一保护 API、服务和文件写入路径。"""
    if tags is None:
        return []
    if len(tags) > MAX_TASK_TAGS:
        raise ValueError(f"任务标签最多允许 {MAX_TASK_TAGS} 个")
    result: List[str] = []
    total_length = 0
    for raw in tags:
        value = str(raw or "").strip()
        if not value:
            continue
        if len(value) > MAX_TASK_TAG_LENGTH:
            raise ValueError(f"单个任务标签最多允许 {MAX_TASK_TAG_LENGTH} 个字符")
        if value not in result:
            result.append(value)
            total_length += len(value)
    if total_length > MAX_TASK_TAGS_TOTAL_LENGTH:
        raise ValueError(f"任务标签总长度最多允许 {MAX_TASK_TAGS_TOTAL_LENGTH} 个字符")
    return result


def _parse_stored_number(
    field: str,
    value: Any,
    number_type: type[int] | type[float],
    *,
    empty_default: int | None = None,
) -> int | float:
    if empty_default is not None and (value is None or value == "" or value == 0):
        return empty_default
    try:
        number = number_type(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} 必须是有效数字") from exc
    if isinstance(number, float) and not isfinite(number):
        raise ValueError(f"{field} 必须是有限数字")
    return number


def normalize_stored_task_fields(config: Dict[str, Any]) -> Dict[str, Any]:
    """读取磁盘任务的配置字段，供正常读取与模板写前检查共用。

    返回的键必须覆盖全部持久化的可编辑字段：读取路径（``get_task`` /
    ``list_tasks``）与更新合并基线（``update_task`` 的 ``existing``）都以此为准，
    漏掉字段会让接口读不到、并在下一次更新时被默认值覆盖写回。
    """
    delay = config.get("next_task_delay_seconds")
    return {
        "sign_at": config.get("sign_at", ""),
        "chats": config.get("chats", []),
        "random_seconds": config.get("random_seconds", 0),
        "jitter_seconds": _parse_stored_number(
            "jitter_seconds", config.get("jitter_seconds"), int, empty_default=0
        ),
        "sign_interval": config.get("sign_interval", 1),
        "enabled": config.get("enabled", True),
        "execution_mode": config.get("execution_mode", "fixed"),
        "range_start": config.get("range_start", ""),
        "range_end": config.get("range_end", ""),
        "notify_on_failure": config.get("notify_on_failure", True),
        "notify_on_success": config.get("notify_on_success", True),
        "notify_channel_ids": normalize_channel_ids(config.get("notify_channel_ids")),
        "task_group_id": str(config.get("task_group_id") or ""),
        "template_id": str(config.get("template_id") or "").strip(),
        "retry_count": _parse_stored_number(
            "retry_count", config.get("retry_count", 3), int
        ),
        "tags": list(
            dict.fromkeys(
                str(tag).strip()
                for tag in (config.get("tags") or [])
                if str(tag).strip()
            )
        ),
        "adaptive_schedule_enabled": bool(
            config.get("adaptive_schedule_enabled", False)
        ),
        "adaptive_schedule_patterns": list(
            config.get("adaptive_schedule_patterns") or []
        ),
        "adaptive_schedule_padding_seconds": _parse_stored_number(
            "adaptive_schedule_padding_seconds",
            config.get("adaptive_schedule_padding_seconds"),
            int,
            empty_default=30,
        ),
        "next_task_on_success": str(config.get("next_task_on_success") or "").strip(),
        "next_task_delay_seconds": _parse_stored_number(
            "next_task_delay_seconds", delay if delay is not None else 2.0, float
        ),
        "revision": config_revision(config),
        "execution_engine": config.get("execution_engine"),
        "metric_rules": _normalize_metric_rules(config.get("metric_rules")),
    }


def build_sign_task_config(
    *,
    account_name: str,
    account_names: List[str],
    task_group_id: str = "",
    sign_at: str = _DEFAULT_TASK_FIELDS["sign_at"],
    random_seconds: int = _DEFAULT_TASK_FIELDS["random_seconds"],
    jitter_seconds: int = _DEFAULT_TASK_FIELDS["jitter_seconds"],
    sign_interval: int = _DEFAULT_TASK_FIELDS["sign_interval"],
    chats: List[Dict[str, Any]] = _DEFAULT_TASK_FIELDS["chats"],
    execution_mode: str = _DEFAULT_TASK_FIELDS["execution_mode"],
    range_start: str = _DEFAULT_TASK_FIELDS["range_start"],
    range_end: str = _DEFAULT_TASK_FIELDS["range_end"],
    notify_on_failure: bool = _DEFAULT_TASK_FIELDS["notify_on_failure"],
    notify_on_success: bool = _DEFAULT_TASK_FIELDS["notify_on_success"],
    notify_channel_ids: Optional[List[str]] = None,
    retry_count: int = _DEFAULT_TASK_FIELDS["retry_count"],
    enabled: bool = _DEFAULT_TASK_FIELDS["enabled"],
    tags: Optional[List[str]] = None,
    adaptive_schedule_enabled: bool = _DEFAULT_TASK_FIELDS["adaptive_schedule_enabled"],
    adaptive_schedule_patterns: Optional[List[str]] = None,
    adaptive_schedule_padding_seconds: int = _DEFAULT_TASK_FIELDS[
        "adaptive_schedule_padding_seconds"
    ],
    next_task_on_success: Optional[str] = None,
    next_task_delay_seconds: Optional[float] = None,
    execution_engine: Optional[str] = None,
    template_id: str = "",
    metric_rules: Optional[List[Dict[str, Any]]] = None,
    last_run: Any = None,
    version: int = 4,
) -> Dict[str, Any]:
    """构造写入 config.json 的标准任务配置。"""
    config: Dict[str, Any] = {
        "_version": version,
        "task_group_id": task_group_id or "",
        "account_name": account_name,
        "account_names": list(account_names),
        "sign_at": sign_at,
        "random_seconds": random_seconds,
        "jitter_seconds": jitter_seconds,
        "sign_interval": sign_interval,
        "chats": chats,
        "execution_mode": execution_mode,
        "range_start": range_start,
        "range_end": range_end,
        "notify_on_failure": notify_on_failure,
        "notify_on_success": notify_on_success,
        "notify_channel_ids": normalize_channel_ids(notify_channel_ids),
        "retry_count": retry_count,
        "enabled": enabled,
        "tags": normalize_task_tags(tags),
        "adaptive_schedule_enabled": bool(adaptive_schedule_enabled),
        "adaptive_schedule_patterns": list(adaptive_schedule_patterns or []),
        "adaptive_schedule_padding_seconds": int(adaptive_schedule_padding_seconds),
        "next_task_on_success": str(next_task_on_success or "").strip(),
        "next_task_delay_seconds": float(next_task_delay_seconds)
        if next_task_delay_seconds is not None
        else 2.0,
        "execution_engine": _normalize_execution_engine(execution_engine),
        "template_id": str(template_id or "").strip(),
        "metric_rules": _normalize_metric_rules(metric_rules),
    }
    if last_run is not None:
        config["last_run"] = last_run
    return config


def resolve_update_field_values(
    existing: Mapping[str, Any],
    *,
    sign_at: Optional[str] = None,
    chats: Optional[List[Dict[str, Any]]] = None,
    random_seconds: Optional[int] = None,
    jitter_seconds: Optional[int] = None,
    sign_interval: Optional[int] = None,
    execution_mode: Optional[str] = None,
    range_start: Optional[str] = None,
    range_end: Optional[str] = None,
    notify_on_failure: Optional[bool] = None,
    notify_on_success: Optional[bool] = None,
    notify_channel_ids: Optional[List[str]] = None,
    retry_count: Optional[int] = None,
    enabled: Optional[bool] = None,
    tags: Optional[List[str]] = None,
    adaptive_schedule_enabled: Optional[bool] = None,
    adaptive_schedule_patterns: Optional[List[str]] = None,
    adaptive_schedule_padding_seconds: Optional[int] = None,
    next_task_on_success: Optional[str] = None,
    next_task_delay_seconds: Optional[float] = None,
    execution_engine: Optional[str] = None,
    template_id: Optional[str] = None,
    metric_rules: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """合并更新入参与既有配置，返回下一版字段值。"""
    return {
        "sign_at": sign_at
        if sign_at is not None
        else str(existing.get("sign_at") or _DEFAULT_TASK_FIELDS["sign_at"]),
        "random_seconds": random_seconds
        if random_seconds is not None
        else int(
            existing.get("random_seconds", _DEFAULT_TASK_FIELDS["random_seconds"])
        ),
        "jitter_seconds": int(jitter_seconds)
        if jitter_seconds is not None
        else int(
            existing.get("jitter_seconds", _DEFAULT_TASK_FIELDS["jitter_seconds"]) or 0
        ),
        "sign_interval": sign_interval
        if sign_interval is not None
        else int(existing.get("sign_interval", _DEFAULT_TASK_FIELDS["sign_interval"])),
        "chats": chats
        if chats is not None
        else list(existing.get("chats") or _DEFAULT_TASK_FIELDS["chats"]),
        "execution_mode": execution_mode
        if execution_mode is not None
        else str(
            existing.get("execution_mode", _DEFAULT_TASK_FIELDS["execution_mode"])
        ),
        "range_start": range_start
        if range_start is not None
        else str(existing.get("range_start", _DEFAULT_TASK_FIELDS["range_start"])),
        "range_end": range_end
        if range_end is not None
        else str(existing.get("range_end", _DEFAULT_TASK_FIELDS["range_end"])),
        "notify_on_failure": notify_on_failure
        if notify_on_failure is not None
        else bool(
            existing.get("notify_on_failure", _DEFAULT_TASK_FIELDS["notify_on_failure"])
        ),
        "notify_on_success": notify_on_success
        if notify_on_success is not None
        else bool(
            existing.get("notify_on_success", _DEFAULT_TASK_FIELDS["notify_on_success"])
        ),
        "notify_channel_ids": normalize_channel_ids(
            notify_channel_ids
            if notify_channel_ids is not None
            else existing.get(
                "notify_channel_ids", _DEFAULT_TASK_FIELDS["notify_channel_ids"]
            )
        ),
        "enabled": enabled
        if enabled is not None
        else bool(existing.get("enabled", _DEFAULT_TASK_FIELDS["enabled"])),
        "retry_count": retry_count
        if retry_count is not None
        else int(existing.get("retry_count", _DEFAULT_TASK_FIELDS["retry_count"])),
        "tags": normalize_task_tags(
            tags
            if tags is not None
            else existing.get("tags") or _DEFAULT_TASK_FIELDS["tags"]
        ),
        "adaptive_schedule_enabled": bool(
            existing.get(
                "adaptive_schedule_enabled",
                _DEFAULT_TASK_FIELDS["adaptive_schedule_enabled"],
            )
        )
        if adaptive_schedule_enabled is None
        else bool(adaptive_schedule_enabled),
        "adaptive_schedule_patterns": list(
            existing.get(
                "adaptive_schedule_patterns",
                _DEFAULT_TASK_FIELDS["adaptive_schedule_patterns"],
            )
            or []
        )
        if adaptive_schedule_patterns is None
        else list(adaptive_schedule_patterns),
        "adaptive_schedule_padding_seconds": int(
            existing.get(
                "adaptive_schedule_padding_seconds",
                _DEFAULT_TASK_FIELDS["adaptive_schedule_padding_seconds"],
            )
        )
        if adaptive_schedule_padding_seconds is None
        else int(adaptive_schedule_padding_seconds),
        "next_task_on_success": str(
            next_task_on_success
            if next_task_on_success is not None
            else existing.get("next_task_on_success", "")
        ).strip(),
        "next_task_delay_seconds": float(
            next_task_delay_seconds
            if next_task_delay_seconds is not None
            else existing.get("next_task_delay_seconds", 2.0)
        ),
        "execution_engine": (
            _normalize_execution_engine(execution_engine)
            if execution_engine is not None
            else _normalize_execution_engine(existing.get("execution_engine"))
        ),
        "template_id": str(
            template_id
            if template_id is not None
            else existing.get("template_id", _DEFAULT_TASK_FIELDS["template_id"])
        ).strip(),
        "metric_rules": _normalize_metric_rules(
            metric_rules
            if metric_rules is not None
            else existing.get("metric_rules", _DEFAULT_TASK_FIELDS["metric_rules"])
        ),
    }


def next_task_group_id(existing_group_id: str, account_count: int) -> str:
    """多账号保留或生成 group id；单账号清空。"""
    import uuid

    current = str(existing_group_id or "").strip()
    if account_count > 1:
        return current or uuid.uuid4().hex
    return ""


def apply_account_rename_to_config(
    config: MutableMapping[str, Any],
    old_account_name: str,
    new_account_name: str,
) -> bool:
    """
    就地改写 config 中的账号引用。
    返回是否有变更。
    """
    if not isinstance(config, MutableMapping):
        return False
    changed = False
    if str(config.get("account_name") or "").strip() == old_account_name:
        config["account_name"] = new_account_name
        changed = True

    account_names = config.get("account_names")
    if isinstance(account_names, list):
        next_names: List[str] = []
        for item in account_names:
            current_name = str(item or "").strip()
            if not current_name:
                continue
            if current_name == old_account_name:
                current_name = new_account_name
            if current_name not in next_names:
                next_names.append(current_name)
        if next_names != account_names:
            config["account_names"] = next_names
            changed = True
    return changed


def resolve_schedule_plan(
    execution_mode: str,
    *,
    sign_at: str = "08:00",
    range_start: str = "",
) -> Dict[str, Any]:
    """根据执行模式决定是否调度及 cron 触发表达式。"""
    mode = str(execution_mode or "fixed")
    should_schedule = mode != "listen"
    if mode == "range":
        trigger = str(range_start or sign_at or "08:00")
    else:
        trigger = str(sign_at or "08:00")
    return {
        "should_schedule": should_schedule,
        "trigger_cron": trigger,
        "execution_mode": mode,
    }


def removed_accounts_diff(
    existing_accounts: List[str],
    target_accounts: List[str],
) -> List[str]:
    """计算更新后需要移除的账号列表（保持 existing 顺序）。"""
    target_set = set(target_accounts)
    return [a for a in existing_accounts if a not in target_set]


def last_run_map_from_related(
    related_tasks: List[Mapping[str, Any]],
) -> Dict[str, Any]:
    """从 related task infos 提取 account_name -> last_run。"""
    out: Dict[str, Any] = {}
    for task in related_tasks:
        if not isinstance(task, Mapping):
            continue
        acc = str(task.get("account_name") or "")
        out[acc] = task.get("last_run")
    return out


def create_task_group_id(account_count: int) -> str:
    """新建任务：多账号生成 group id，单账号为空。"""
    import uuid

    return uuid.uuid4().hex if account_count > 1 else ""


def pick_task_write_response(
    related: List[Dict[str, Any]],
    *,
    target_accounts: List[str],
    aggregate_fn,
    get_task_fn,
    not_found_message: str,
) -> Dict[str, Any]:
    """
    create/update 写盘后的统一响应：多账号聚合，否则取首账号任务。
    aggregate_fn(related) -> list; get_task_fn(name, account) -> dict|None
    此处 name 由 related[0] 或调用方在 get_task_fn 闭包中绑定。
    """
    if len(target_accounts) > 1:
        grouped = aggregate_fn(related)
        if grouped:
            return grouped[0]
    if not target_accounts:
        raise ValueError(not_found_message)
    task = get_task_fn(target_accounts[0])
    if task is None:
        raise ValueError(not_found_message)
    return task
