from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import AsyncGenerator, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from backend.core.auth import get_current_user
from backend.models.user import User
from backend.services import sign_history_events as history_events
from backend.services.stream_tickets import (
    PURPOSE_SIGN_HISTORY_SSE,
    PURPOSE_TASK_RUN_WS,
    TICKET_TTL_SECONDS,
    get_stream_ticket_store,
)

router = APIRouter()
_logger = logging.getLogger("backend.events")

# SSE 推送参数（语义见各使用处）：
# 冷启动种子：索引最近条数，仅作去重种子不重复推送历史
SSE_SEED_LIMIT = 30
# 低频兜底扫描：防止跨线程 publish 丢失或启动竞态，间隔与每次取数
SSE_FALLBACK_SCAN_INTERVAL = 30.0
SSE_FALLBACK_SCAN_LIMIT = 20
# 事件队列等待超时（秒）：超时后进入兜底扫描/心跳分支
SSE_QUEUE_WAIT_TIMEOUT = 5.0
# 去重集合上限：超过后截断保留较新 key（内存受控）
SSE_DEDUPE_MAX = 500
SSE_DEDUPE_KEEP = 300
# 无事件时的 keep-alive 心跳间隔（秒）
SSE_HEARTBEAT_INTERVAL = 15


def _consume_stream_ticket(ticket: Optional[str]) -> User:
    """兑换 SSE 接入票据，返回对应已认证用户。

    票据一次性：兑换后立即作废，重复使用同一 URL 会得到 401。
    """
    if not ticket or not str(ticket).strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )
    principal = get_stream_ticket_store().consume(
        str(ticket).strip(), PURPOSE_SIGN_HISTORY_SSE
    )
    if principal is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid ticket",
        )
    # 票据已确认归属，此处构造轻量 User 占位供后续逻辑引用
    user = User()
    user.id = principal.user_id
    user.username = principal.username
    return user


@router.post("/ticket")
async def issue_stream_ticket(
    purpose: str = Body(..., embed=True),
    resource: str = Body("", embed=True),
    current_user: User = Depends(get_current_user),
) -> dict:
    """签发流接入票据（换取后用于 SSE / WebSocket 连接）。

    长效 JWT 只走 Authorization 头；查询串里放的是一张 60 秒有效、一次性、
    绑定用途与资源的随机票据，避免 URL 落入日志后长期可用。
    """
    if purpose not in (PURPOSE_SIGN_HISTORY_SSE, PURPOSE_TASK_RUN_WS):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported ticket purpose",
        )
    ticket = get_stream_ticket_store().issue(
        user_id=int(current_user.id),
        username=str(current_user.username),
        purpose=purpose,
        resource=resource,
    )
    return {"ticket": ticket, "purpose": purpose, "expires_in": int(TICKET_TTL_SECONDS)}


def _sign_log_sse_bytes(item: dict) -> bytes:
    created = item.get("created_at") or item.get("time")
    payload = {
        "account_name": item.get("account_name"),
        "task_name": item.get("task_name"),
        "success": bool(item.get("success")),
        "message": item.get("bot_message") or item.get("message") or "",
        "created_at": created,
        "failure_category": item.get("failure_category"),
    }
    if "workflow_path" in item:
        payload["workflow_path"] = item.get("workflow_path")
    data = f"event: sign_log\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    return data.encode("utf-8")


def _entry_dedupe_key(item: dict) -> str:
    return (
        f"{item.get('account_name')}|{item.get('task_name')}|"
        f"{item.get('created_at') or item.get('time')}|{item.get('success')}"
    )


def _read_recent_sign_history(limit: int) -> list[dict]:
    from backend.services.sign_tasks import get_sign_task_service

    return get_sign_task_service().get_recent_history_logs(limit=limit)


async def _sign_history_event_stream(
    queue: Optional[asyncio.Queue] = None,
) -> AsyncGenerator[bytes, None]:
    """
    签到历史 SSE：优先订阅进程内事件总线；冷启动用索引种子；
    长时间无事件时用心跳 + 低频索引兜底（防 publish 丢失）。
    """
    # 去重集合用 dict 保留插入序（Python 3.7+）：截断时保留的是真正的最近 key，
    # 用 set 的话尾部截取是无序的，长时间运行后可能漏推或重复推
    last_seen: dict[str, bool] = {}
    last_heartbeat = time.monotonic()
    last_fallback_scan = 0.0
    fallback_interval = SSE_FALLBACK_SCAN_INTERVAL  # 兜底扫索引间隔（秒）

    q = queue if queue is not None else history_events.subscribe()
    try:
        # 在发送 ready 之前订阅，确保客户端收到 ready 后发布的事件进入队列。
        try:
            seed = await asyncio.to_thread(_read_recent_sign_history, SSE_SEED_LIMIT)
            for item in seed:
                last_seen[_entry_dedupe_key(item)] = True
        except Exception as exc:
            _logger.debug("签到历史 SSE 种子加载失败: %s", exc, exc_info=True)

        yield b"event: ready\ndata: {}\n\n"
        last_heartbeat = time.monotonic()
        while True:
            try:
                item = await asyncio.wait_for(q.get(), timeout=SSE_QUEUE_WAIT_TIMEOUT)
            except asyncio.TimeoutError:
                item = None

            if item is not None and isinstance(item, dict):
                key = _entry_dedupe_key(item)
                if key not in last_seen:
                    last_seen[key] = True
                    yield _sign_log_sse_bytes(item)
                    last_heartbeat = time.monotonic()

            now = time.monotonic()
            # 低频兜底：防止跨线程 publish 丢失或启动竞态
            if now - last_fallback_scan >= fallback_interval:
                last_fallback_scan = now
                try:
                    entries = await asyncio.to_thread(
                        _read_recent_sign_history, SSE_FALLBACK_SCAN_LIMIT
                    )
                except Exception as exc:
                    _logger.debug("签到历史兜底扫描失败: %s", exc)
                    entries = []
                for entry in reversed(entries):
                    key = _entry_dedupe_key(entry)
                    if key in last_seen:
                        continue
                    last_seen[key] = True
                    yield _sign_log_sse_bytes(entry)
                    last_heartbeat = time.monotonic()
                if len(last_seen) > SSE_DEDUPE_MAX:
                    # 保留最近 SSE_DEDUPE_KEEP 个 key（dict 插入序即到达序）
                    last_seen = dict(list(last_seen.items())[-SSE_DEDUPE_KEEP:])

            if time.monotonic() - last_heartbeat >= SSE_HEARTBEAT_INTERVAL:
                yield b": keep-alive\n\n"
                last_heartbeat = time.monotonic()
    finally:
        if queue is None:
            history_events.unsubscribe(q)


class _SignHistoryResponse(StreamingResponse):
    def __init__(self, queue: asyncio.Queue) -> None:
        self._queue = queue
        self._stream = _sign_history_event_stream(queue=queue)
        super().__init__(
            self._stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 响应头发送失败时，生成器尚未开始，仍须归还订阅名额。
            history_events.unsubscribe(self._queue)
            await self._stream.aclose()


@router.get("/sign-history")
async def sign_history_events(
    ticket: Optional[str] = Query(
        None, description="一次性流接入票据，由 POST /api/events/ticket 签发"
    ),
):
    """
    签到任务历史 SSE 流。

    浏览器 EventSource 无法设置 Authorization，先用 Bearer JWT 调
    `POST /api/events/ticket` 换一次性票据，再以 `?ticket=` 建流。
    票据 60 秒有效且仅可兑换一次，URL 重复使用会返回 401。
    事件：ready / sign_log；注释行 keep-alive。
    """
    # 票据兑换只碰内存字典，无需线程池；保留 _consume_stream_ticket 的同步签名
    _consume_stream_ticket(ticket)

    try:
        q = history_events.subscribe()
    except history_events.HistorySubscriberCapacityError as exc:
        _logger.warning("签到历史 SSE 订阅超限，拒绝新连接: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sign history stream capacity exceeded",
        ) from exc

    return _SignHistoryResponse(q)
