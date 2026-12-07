"""Shared account status probing policy for synchronous and background requests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence

if TYPE_CHECKING:
    from backend.services.telegram import TelegramService

DEFAULT_TIMEOUT = 8.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 20.0
INTER_DELAY_SECONDS = 0.15


def normalize_unique_account_names(
    raw_names: Optional[Sequence[Any]],
    *,
    fallback_names: Optional[Iterable[Any]] = None,
) -> List[str]:
    """去空白、去重，保持首次出现顺序；raw 为空时用 fallback。"""
    source: Iterable[Any]
    if raw_names:
        source = raw_names
    elif fallback_names is not None:
        source = fallback_names
    else:
        source = []

    names: List[str] = []
    seen: set[str] = set()
    for name in source:
        normalized = str(name or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        names.append(normalized)
    return names


def clamp_status_check_timeout(
    timeout_seconds: Any,
    *,
    default: float = DEFAULT_TIMEOUT,
    minimum: float = MIN_TIMEOUT,
    maximum: float = MAX_TIMEOUT,
) -> float:
    """状态检测单账号超时钳制。"""
    try:
        value = float(timeout_seconds if timeout_seconds is not None else default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def build_status_check_error_item(
    account_name: str, exc: BaseException
) -> Dict[str, Any]:
    """单账号状态检测异常时的统一结果字典。"""
    return {
        "account_name": account_name,
        "ok": False,
        "status": "error",
        "message": str(exc) or "status check failed",
        "code": "STATUS_CHECK_FAILED",
        "checked_at": None,
        "needs_relogin": False,
    }


async def probe_account_status(
    telegram: TelegramService, name: str, timeout_seconds: float
) -> dict[str, Any]:
    """Convert individual Telegram failures into a status item."""
    try:
        return await telegram.check_account_status(
            name, timeout_seconds=timeout_seconds
        )
    except Exception as exc:
        return build_status_check_error_item(name, exc)


async def stream_account_statuses(
    telegram: TelegramService,
    account_names: Sequence[str] | None,
    timeout_seconds: float | None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield ordered status items with a short delay between Telegram probes."""
    fallback = [item.get("name", "") for item in telegram.list_accounts()]
    names = normalize_unique_account_names(account_names, fallback_names=fallback)
    timeout = clamp_status_check_timeout(timeout_seconds)
    for index, name in enumerate(names):
        yield await probe_account_status(telegram, name, timeout)
        if index < len(names) - 1:
            await asyncio.sleep(INTER_DELAY_SECONDS)
