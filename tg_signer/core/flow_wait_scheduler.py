"""Durable wait/timer suspension, CAS claim, and watermark-safe resume (Phase 3b).

Ensures long timers, long FloodWait delays, and retry backoffs persist a
DurableCheckpoint and release worker/account locks instead of blocking
coroutines, while preserving exact chat/thread/message/timestamp/event_type
boundaries upon resume so fast replies are not lost and listeners never bleed
across topics.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Sequence

from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    LONG_WAIT_RELEASE_THRESHOLD_SECONDS,
    DurableCheckpoint,
    WaitCondition,
    WaitKind,
)
from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent


class WaitSuspendSignal(Exception):
    """Control-flow signal indicating a run suspended into durable WAITING/RETRYING."""

    def __init__(
        self,
        *,
        run_id: str,
        checkpoint: DurableCheckpoint,
        wait_condition: WaitCondition,
    ) -> None:
        super().__init__(
            f"Run '{run_id}' suspended for {wait_condition.kind.value} "
            f"until {wait_condition.resume_deadline}"
        )
        self.run_id = run_id
        self.checkpoint = checkpoint
        self.wait_condition = wait_condition


def build_wait_condition(
    kind: WaitKind,
    *,
    wait_seconds: float,
    now_ts: Optional[float] = None,
    chat_id: Optional[int] = None,
    message_thread_id: Optional[int] = None,
    min_message_id: Optional[int] = None,
    since_timestamp: Optional[float] = None,
    event_types: Sequence[str] = ("new_message", "edited_message"),
) -> WaitCondition:
    """Create a typed WaitCondition with explicit deadline and listener boundary."""
    base_ts = time.time() if now_ts is None else float(now_ts)
    duration = max(0.0, float(wait_seconds))
    return WaitCondition(
        kind=kind,
        resume_deadline=base_ts + duration,
        chat_id=chat_id,
        message_thread_id=message_thread_id,
        min_message_id=min_message_id,
        since_timestamp=since_timestamp if since_timestamp is not None else base_ts,
        event_types=tuple(event_types),
        wait_seconds=duration,
    )


def should_release_for_wait(
    wait_condition: WaitCondition,
    *,
    threshold_seconds: float = LONG_WAIT_RELEASE_THRESHOLD_SECONDS,
) -> bool:
    """Decide whether this wait should release worker/account locks."""
    if wait_condition.kind == WaitKind.SHORT_INTERACTIVE:
        return False
    if wait_condition.kind == WaitKind.LONG_TIMER:
        return True
    if wait_condition.kind in {
        WaitKind.FLOOD_WAIT,
        WaitKind.RETRY_BACKOFF,
        WaitKind.TELEGRAM_MESSAGE,
    }:
        return (wait_condition.wait_seconds or 0.0) >= float(threshold_seconds)
    return False


def matches_wait_boundary(
    event: TelegramMessageEvent,
    wait_condition: WaitCondition,
) -> bool:
    """Strictly check chat, topic thread, watermark, timestamp, and event type."""
    if wait_condition.chat_id is not None and event.chat_id != wait_condition.chat_id:
        return False
    if wait_condition.message_thread_id is not None and (
        event.message_thread_id != wait_condition.message_thread_id
    ):
        return False
    is_edit = str(event.event_type or "").upper() == "EDITED_MESSAGE"
    edit_bypasses_watermark = is_edit and wait_condition.since_timestamp is not None
    if (
        not edit_bypasses_watermark
        and wait_condition.min_message_id is not None
        and event.message_id <= wait_condition.min_message_id
    ):
        return False
    if (
        wait_condition.since_timestamp is not None
        and event.occurred_at < wait_condition.since_timestamp
    ):
        return False
    if wait_condition.event_types:
        allowed = {et.lower() for et in wait_condition.event_types}
        if event.event_type.lower() not in allowed:
            return False
    return True


def filter_events_for_wait_condition(
    events: Iterable[TelegramMessageEvent],
    wait_condition: WaitCondition,
) -> List[TelegramMessageEvent]:
    """Filter candidate events according to a persisted WaitCondition boundary."""
    return [ev for ev in events if matches_wait_boundary(ev, wait_condition)]


def restore_wait_boundary_to_context(
    ctx: ScopedFlowContext,
    wait_condition: WaitCondition,
) -> None:
    """Restore persisted wait boundaries into ScopedFlowContext before resuming."""
    ctx.system["restored_wait_boundary"] = wait_condition.to_dict()
    if wait_condition.chat_id is not None:
        ctx.system["chat_id"] = wait_condition.chat_id
    if wait_condition.message_thread_id is not None:
        ctx.system["message_thread_id"] = wait_condition.message_thread_id
    if wait_condition.min_message_id is not None:
        ctx.system["watermark_message_id"] = wait_condition.min_message_id
    if wait_condition.since_timestamp is not None:
        ctx.system["watermark_timestamp"] = wait_condition.since_timestamp


def subscribe_with_wait_boundary(
    bus: TelegramEventBus,
    wait_condition: WaitCondition,
) -> Any:
    """Subscribe to TelegramEventBus using the exact persisted watermark boundary.

    Uses TelegramEventBus history replay so fast replies arriving before
    subscription are replayed without cross-topic contamination.
    """
    if wait_condition.chat_id is None:
        raise ValueError("WaitCondition.chat_id is required to subscribe to event bus")
    if len(wait_condition.event_types) == 1:
        ev_type = wait_condition.event_types[0].upper()
    else:
        ev_type = "ANY"
    return bus.subscribe(
        chat_id=wait_condition.chat_id,
        message_thread_id=wait_condition.message_thread_id,
        min_message_id=wait_condition.min_message_id,
        event_type=ev_type,
        since_timestamp=wait_condition.since_timestamp,
    )


@dataclass(frozen=True)
class ClaimedWait:
    run_id: str
    state_version: int
    checkpoint: DurableCheckpoint
    wait_condition: WaitCondition
