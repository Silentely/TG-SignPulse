"""
签到历史实时事件总线（进程内）

写路径（_save_run_info → append_index_entry）发布摘要；
SSE `/api/events/sign-history` 订阅后阻塞等待，避免 2s 扫盘/扫索引。

设计约束：
- 单进程有效（与当前 uvicorn 单 worker 部署一致）
- 慢消费者：队列满时丢弃最旧，保证写路径不阻塞
- 无订阅者时 publish 为空操作
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections import defaultdict
from typing import Any, Dict, Optional

logger = logging.getLogger("backend.sign_history_events")

# 每个订阅者队列容量；满则丢最旧
_QUEUE_MAXSIZE = 64

# 进程内 SSE 订阅者全局上限（现网为单人/小团队面板，常驻标签页通常个位数，
# 默认 64 留足余量并防止异常重连风暴无限增长）；可通过 SIGN_HISTORY_MAX_SUBSCRIBERS 覆盖。
HISTORY_SUBSCRIBER_MAX = 64


class HistorySubscriberCapacityError(RuntimeError):
    """Raised when the in-process sign history subscriber registry reaches capacity."""


def get_max_subscribers() -> int:
    raw = os.getenv("SIGN_HISTORY_MAX_SUBSCRIBERS")
    if raw is not None and raw.strip():
        try:
            parsed = int(raw.strip())
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    return HISTORY_SUBSCRIBER_MAX


_lock = threading.Lock()
_subscribers: dict[asyncio.Queue, Optional[asyncio.AbstractEventLoop]] = {}
_dropped_events = 0


def subscribe() -> asyncio.Queue:
    """注册订阅队列（须在事件循环内调用）；超上限时抛出 HistorySubscriberCapacityError。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    max_subs = get_max_subscribers()
    q: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
    with _lock:
        if len(_subscribers) >= max_subs:
            raise HistorySubscriberCapacityError(
                f"history sub capacity exceeded ({max_subs})"
            )
        _subscribers[q] = loop
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    with _lock:
        _subscribers.pop(q, None)
    # 排空，避免悬挂引用
    try:
        while not q.empty():
            q.get_nowait()
    except Exception:
        pass


def _has_sse_bus_subscribers() -> bool:
    """检查统一事件总线是否存在 SSE_EVENT_PUBLISHED 订阅者（无订阅时避免构造事件）。"""
    try:
        from tg_signer.runtime.events import (
            EventLayer,
            IntegrationEventType,
            get_event_bus,
        )

        return get_event_bus().has_subscribers(
            IntegrationEventType.SSE_EVENT_PUBLISHED, layer=EventLayer.INTEGRATION
        )
    except Exception:
        return False


def publish_sign_history(entry: Dict[str, Any]) -> None:
    """
    发布一条历史摘要。可从任意线程/协程调用。

    entry 字段与索引一致：time/created_at, account_name, task_name,
    success, message, failure_category。
    没有匹配的订阅者时跳过摘要构造。
    """
    if not isinstance(entry, dict):
        return

    with _lock:
        subscribers = tuple(_subscribers.items())
    has_bus_subs = _has_sse_bus_subscribers()
    if not subscribers and not has_bus_subs:
        return

    payload = {
        "account_name": str(entry.get("account_name") or ""),
        "task_name": str(entry.get("task_name") or ""),
        "success": bool(entry.get("success", False)),
        "message": str(entry.get("message") or entry.get("bot_message") or ""),
        "created_at": str(entry.get("created_at") or entry.get("time") or ""),
        "failure_category": str(entry.get("failure_category") or ""),
        "time": str(entry.get("time") or entry.get("created_at") or ""),
    }

    if has_bus_subs:
        try:
            from backend.infrastructure.events.bridges import publish_sse_event

            publish_sse_event(
                payload,
                account_id=payload["account_name"] or None,
                task_id=payload["task_name"] or None,
                run_id=str(entry.get("run_id") or "") or None,
            )
        except Exception as exc:
            logger.debug("发布 SSE 事件至统一事件总线失败: %s", exc)

    if not subscribers:
        return

    def _deliver(queues: list[asyncio.Queue]) -> None:
        global _dropped_events
        with _lock:
            for q in queues:
                if q not in _subscribers:
                    continue
                if q.full():
                    q.get_nowait()
                    _dropped_events += 1
                q.put_nowait(payload)

    by_loop: dict[Optional[asyncio.AbstractEventLoop], list[asyncio.Queue]] = (
        defaultdict(list)
    )
    for q, loop in subscribers:
        by_loop[loop].append(q)
    for loop, queues in by_loop.items():
        if loop is None:
            _deliver(queues)
        elif loop.is_running():
            try:
                loop.call_soon_threadsafe(_deliver, queues)
            except RuntimeError:
                # 订阅方已关闭事件循环。
                continue


def subscriber_count() -> int:
    with _lock:
        return len(_subscribers)


def delivery_snapshot() -> dict[str, int]:
    max_subs = get_max_subscribers()
    with _lock:
        return {
            "subscribers": len(_subscribers),
            "max_subscribers": max_subs,
            "backlog": sum(q.qsize() for q in _subscribers),
            "dropped_events": _dropped_events,
        }


def reset_for_tests() -> None:
    """测试用：清空所有订阅。"""
    global _dropped_events
    with _lock:
        qs = list(_subscribers)
        _subscribers.clear()
        _dropped_events = 0
    for q in qs:
        try:
            while not q.empty():
                q.get_nowait()
        except Exception:
            pass
