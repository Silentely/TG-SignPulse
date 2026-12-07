"""Shared parsing and safety checks for keyword rules."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from tg_signer.utils import is_unsafe_keyword_regex


def parse_keywords(value: Any, *, split_commas: bool = True) -> List[str]:
    if isinstance(value, list):
        raw_items = value
    elif split_commas:
        raw_items = re.split(r"[\n,]+", str(value or ""))
    else:
        raw_items = str(value or "").splitlines()
    return [str(item).strip() for item in raw_items if str(item).strip()]


def keyword_split_commas(action: Dict[str, Any]) -> bool:
    return (action.get("match_mode") or "contains").strip() != "regex"


def action_has_unsafe_keyword_regex(action: Optional[Dict[str, Any]]) -> bool:
    """动作内任一正则关键词具有灾难性回溯风险时为 True（非 regex 模式恒为 False）。"""
    if not action:
        return False
    if (action.get("match_mode") or "contains").strip() != "regex":
        return False
    # 与运行时匹配共用切分规则，保留正则量词里的逗号。
    return any(
        is_unsafe_keyword_regex(keyword)
        for keyword in parse_keywords(
            action.get("keywords"), split_commas=keyword_split_commas(action)
        )
    )


def validate_action_regex_safety(action: Optional[Dict[str, Any]]) -> None:
    """配置写入前校验动作内正则关键词，命中灾难性回溯模式时抛 ValueError。

    供签到任务 CRUD / 导入 / 模型校验共用，保证同一判据在写入侧与运行侧一致。
    """
    if not action:
        return
    if (action.get("match_mode") or "contains").strip() != "regex":
        return
    unsafe = [
        keyword
        for keyword in parse_keywords(
            action.get("keywords"), split_commas=keyword_split_commas(action)
        )
        if is_unsafe_keyword_regex(keyword)
    ]
    if unsafe:
        raise ValueError(
            "关键词正则存在灾难性回溯风险（可能导致服务无响应），请避免 "
            "「组内含可变长度且整体被重复」的写法，如 ^(\\w+\\s?)*$："
            + "; ".join(unsafe[:3])
        )
