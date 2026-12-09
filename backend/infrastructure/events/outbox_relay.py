"""Background Transactional Outbox Relay with retry, dead-letter, and bus bridging (Phase 6)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from backend.infrastructure.persistence import (
    EventOutboxRepository,
    OutboxStatus,
    UnitOfWork,
    run_with_sqlite_retry,
)
from tg_signer.runtime.events import EventEnvelope, EventTypeLike, ModularEventBus
from tg_signer.runtime.supervisor import TaskSupervisor

logger = logging.getLogger("backend.infrastructure.events.outbox")

OutboxHandler = Callable[[EventEnvelope], Awaitable[Any] | Any]


@dataclass(frozen=True)
class OutboxDrainResult:
    claimed: int = 0
    delivered: int = 0
    failed: int = 0
    dead_lettered: int = 0


class OutboxRelay:
    """Polls EventOutboxModel and reliably delivers events to registered handlers."""

    def __init__(
        self,
        session_factory: Any,
        *,
        event_bus: Optional[ModularEventBus] = None,
        supervisor: Optional[TaskSupervisor] = None,
        poll_interval: float = 1.0,
        batch_size: int = 50,
        base_retry_delay: float = 2.0,
        max_retry_delay: float = 300.0,
        processing_stale_seconds: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._supervisor = supervisor
        self._poll_interval = max(0.05, float(poll_interval))
        self._batch_size = max(1, int(batch_size))
        self._base_retry_delay = max(0.0, float(base_retry_delay))
        self._max_retry_delay = max(self._base_retry_delay, float(max_retry_delay))
        self._processing_stale_seconds = max(30.0, float(processing_stale_seconds))
        self._clock = clock
        self._handlers: Dict[str, List[OutboxHandler]] = {}
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task[Any]] = None
        self._running = False

    def register_handler(
        self, event_type: EventTypeLike, handler: OutboxHandler
    ) -> None:
        key = event_type.value if isinstance(event_type, Enum) else str(event_type)
        self._handlers.setdefault(key, []).append(handler)

    def _resolve_handlers(self, event_type: str) -> List[OutboxHandler]:
        resolved = list(self._handlers.get(event_type, ()))
        if "*" in self._handlers:
            resolved.extend(self._handlers["*"])
        return resolved

    def _claim_batch(self, limit: int) -> List[Tuple[str, EventEnvelope]]:
        now_ts = self._clock()

        def _op() -> List[Tuple[str, EventEnvelope]]:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                rows = uow.outbox.claim_due(limit=limit, now_ts=now_ts)
                claimed = [
                    (row.event_id, EventOutboxRepository.to_envelope(row))
                    for row in rows
                ]
                uow.commit()
                return claimed

        return run_with_sqlite_retry(_op)

    def _mark_delivered(self, event_id: str) -> None:
        def _op() -> None:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                uow.outbox.mark_delivered(event_id)
                uow.commit()

        run_with_sqlite_retry(_op)

    def _mark_failed(self, event_id: str, error: str) -> str:
        now_ts = self._clock()

        def _op() -> str:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                row = uow.outbox.mark_failed(
                    event_id,
                    error,
                    now_ts=now_ts,
                    base_retry_delay=self._base_retry_delay,
                    max_retry_delay=self._max_retry_delay,
                )
                uow.commit()
                return row.status if row is not None else OutboxStatus.FAILED.value

        return run_with_sqlite_retry(_op)

    async def drain_once(self, limit: Optional[int] = None) -> OutboxDrainResult:
        """Claim and process a single batch of due outbox events."""
        batch = self._claim_batch(limit or self._batch_size)
        if not batch:
            return OutboxDrainResult()

        delivered = 0
        failed = 0
        dead_lettered = 0

        for event_id, envelope in batch:
            handlers = self._resolve_handlers(envelope.type)
            try:
                for handler in handlers:
                    res = handler(envelope)
                    if asyncio.iscoroutine(res) or isinstance(res, Awaitable):
                        await res
            except asyncio.CancelledError:
                self._mark_failed(event_id, "relay_cancelled")
                raise
            except Exception as exc:
                new_status = self._mark_failed(event_id, f"{type(exc).__name__}: {exc}")
                if new_status == OutboxStatus.DEAD_LETTER.value:
                    dead_lettered += 1
                    logger.error(
                        "Outbox event moved to dead_letter event_id=%s type=%s err=%s",
                        event_id,
                        envelope.type,
                        exc,
                    )
                else:
                    failed += 1
                    logger.warning(
                        "Outbox delivery failed (will retry) event_id=%s type=%s err=%s",
                        event_id,
                        envelope.type,
                        exc,
                    )
                continue

            self._mark_delivered(event_id)
            delivered += 1
            if self._event_bus is not None:
                self._event_bus.publish_nowait(envelope)

        return OutboxDrainResult(
            claimed=len(batch),
            delivered=delivered,
            failed=failed,
            dead_lettered=dead_lettered,
        )

    def stats(self) -> Dict[str, int]:
        with UnitOfWork(self._session_factory) as uow:
            return uow.outbox.stats()

    def _requeue_stale_processing(self) -> int:
        now_ts = self._clock()

        def _op() -> int:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                count = uow.outbox.requeue_stale_processing(
                    self._processing_stale_seconds, now_ts=now_ts
                )
                uow.commit()
                return count

        return run_with_sqlite_retry(_op)

    def start(self) -> None:
        if self._running:
            return
        try:
            reclaimed = self._requeue_stale_processing()
            if reclaimed:
                logger.warning(
                    "OutboxRelay reclaimed %s stale processing event(s)", reclaimed
                )
        except Exception as exc:
            logger.warning("OutboxRelay stale-processing recovery failed: %s", exc)
        self._stop_event.clear()
        self._running = True
        if self._supervisor is not None:
            self._task = self._supervisor.spawn(
                self._run_loop(), name="outbox_relay", group="events"
            )
        else:
            self._task = asyncio.get_running_loop().create_task(
                self._run_loop(), name="outbox_relay"
            )

    async def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    result = await self.drain_once()
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.warning("OutboxRelay loop error: %s", exc)
                    result = OutboxDrainResult()

                # If we drained a full batch, immediately poll again; otherwise wait.
                if result.claimed >= self._batch_size:
                    await asyncio.sleep(0)
                    continue
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self._poll_interval
                    )
                except asyncio.TimeoutError:
                    pass
        finally:
            self._running = False

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._running = False
