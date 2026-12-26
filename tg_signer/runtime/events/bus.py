"""Bounded, consumer-isolated, observable in-memory ModularEventBus (Phase 6)."""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
)

from tg_signer.runtime.events.envelope import EventEnvelope, EventLayer, EventTypeLike

logger = logging.getLogger("tg_signer.runtime.events")

# 事件总线订阅上限（现网内部消费者数量通常为个位数，默认全局 128 / 单账号 32
# 留足余量并防止订阅泄漏无限创建 Queue 与 consumer task）；支持环境变量覆盖。
DEFAULT_MAX_SUBSCRIPTIONS = 128
DEFAULT_MAX_SUBSCRIPTIONS_PER_ACCOUNT = 32


class SubscriptionCapacityError(RuntimeError):
    """Raised when ModularEventBus subscription limits are exceeded."""


def _read_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is not None and raw.strip():
        try:
            parsed = int(raw.strip())
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    return default


EventPredicate = Callable[[EventEnvelope], bool]
EventHandler = Callable[[EventEnvelope], Awaitable[Any] | Any]
ErrorHandler = Callable[[EventEnvelope, BaseException], Any]


class DropPolicy(str, Enum):
    """Backpressure strategy when a subscriber's bounded queue is full."""

    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"


@dataclass(frozen=True)
class DeliveryGap:
    """Observable gap metadata when a slow subscriber misses events."""

    dropped_events: int
    oldest_dropped_at: Optional[float] = None
    newest_dropped_at: Optional[float] = None
    last_dropped_seq: int = 0


@dataclass(frozen=True)
class SubscriptionMetrics:
    """Per-subscriber runtime observability snapshot."""

    subscription_id: str
    name: str
    active: bool
    queue_depth: int
    max_queue_size: int
    enqueued_events: int
    delivered_events: int
    dropped_events: int
    handler_errors: int
    lag: int
    gap_detected: bool
    oldest_dropped_at: Optional[float] = None
    newest_dropped_at: Optional[float] = None


@dataclass(frozen=True)
class BusMetrics:
    """Aggregate ModularEventBus observability snapshot."""

    published_events: int
    deduplicated_events: int
    delivered_events: int
    dropped_events: int
    handler_errors: int
    active_subscriptions: int
    dedup_cache_size: int
    max_subscriptions: int = DEFAULT_MAX_SUBSCRIPTIONS
    max_subscriptions_per_account: int = DEFAULT_MAX_SUBSCRIPTIONS_PER_ACCOUNT


def _normalize_event_types(
    event_types: Optional[Iterable[EventTypeLike]],
) -> Optional[Set[str]]:
    if event_types is None:
        return None
    normalized: Set[str] = set()
    for item in event_types:
        if isinstance(item, Enum):
            normalized.add(str(item.value))
        else:
            normalized.add(str(item))
    return normalized


def _matches_type_patterns(event_type: str, patterns: Optional[Set[str]]) -> bool:
    if not patterns:
        return True
    if event_type in patterns or "*" in patterns:
        return True
    for pat in patterns:
        if pat.endswith(".*") and event_type.startswith(pat[:-1]):
            return True
    return False


class EventSubscription:
    """Handle for an active subscription with bounded queue, gap detection, and lifecycle."""

    def __init__(
        self,
        bus: "ModularEventBus",
        *,
        subscription_id: str,
        name: str,
        queue: asyncio.Queue[EventEnvelope],
        max_queue_size: int,
        drop_policy: DropPolicy,
        loop: Optional[asyncio.AbstractEventLoop],
        event_types: Optional[Set[str]],
        layers: Optional[Set[EventLayer]],
        account_id: Optional[str],
        predicate: Optional[EventPredicate],
    ) -> None:
        self._bus = bus
        self.subscription_id = subscription_id
        self.name = name
        self._queue = queue
        self.max_queue_size = max_queue_size
        self.drop_policy = drop_policy
        self._loop = loop
        self._event_types = event_types
        self._layers = layers
        self._account_id = account_id
        self._predicate = predicate
        self._active = True
        self._enqueued = 0
        self._delivered = 0
        self._dropped = 0
        self._handler_errors = 0
        self._unacknowledged_drops = 0
        self._oldest_dropped_at: Optional[float] = None
        self._newest_dropped_at: Optional[float] = None
        self._last_dropped_seq = 0
        self._worker_task: Optional[asyncio.Task[Any]] = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def has_gap(self) -> bool:
        return self._unacknowledged_drops > 0

    def consume_gap(self) -> Optional[DeliveryGap]:
        """Return and reset the unacknowledged drop gap, if any."""
        if self._unacknowledged_drops <= 0:
            return None
        gap = DeliveryGap(
            dropped_events=self._unacknowledged_drops,
            oldest_dropped_at=self._oldest_dropped_at,
            newest_dropped_at=self._newest_dropped_at,
            last_dropped_seq=self._last_dropped_seq,
        )
        self._unacknowledged_drops = 0
        return gap

    def matches(self, event: EventEnvelope) -> bool:
        if not self._active:
            return False
        if self._layers is not None and event.layer not in self._layers:
            return False
        if self._account_id is not None and event.account_id != self._account_id:
            return False
        if not _matches_type_patterns(event.type, self._event_types):
            return False
        if self._predicate is not None:
            try:
                return bool(self._predicate(event))
            except Exception as exc:
                self._handler_errors += 1
                logger.warning(
                    "Event predicate failed for subscription=%s: %s",
                    self.name or self.subscription_id,
                    exc,
                )
                return False
        return True

    async def get(self, timeout: Optional[float] = None) -> EventEnvelope:
        if timeout is None:
            event = await self._queue.get()
        else:
            event = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        self._delivered += 1
        return event

    def get_nowait(self) -> EventEnvelope:
        event = self._queue.get_nowait()
        self._delivered += 1
        return event

    def metrics(self) -> SubscriptionMetrics:
        qsize = self._queue.qsize()
        return SubscriptionMetrics(
            subscription_id=self.subscription_id,
            name=self.name,
            active=self._active,
            queue_depth=qsize,
            max_queue_size=self.max_queue_size,
            enqueued_events=self._enqueued,
            delivered_events=self._delivered,
            dropped_events=self._dropped,
            handler_errors=self._handler_errors,
            lag=max(0, self._enqueued - self._delivered - self._dropped),
            gap_detected=self._unacknowledged_drops > 0,
            oldest_dropped_at=self._oldest_dropped_at,
            newest_dropped_at=self._newest_dropped_at,
        )

    def unsubscribe(self) -> None:
        self._bus.unsubscribe(self)

    async def aclose(self) -> None:
        self.unsubscribe()
        task = self._worker_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._worker_task = None

    def __aiter__(self) -> AsyncIterator[EventEnvelope]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[EventEnvelope]:
        while self._active or not self._queue.empty():
            if not self._active and self._queue.empty():
                break
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            self._delivered += 1
            yield event

    async def __aenter__(self) -> "EventSubscription":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.aclose()


class ModularEventBus:
    """In-memory three-layer event bus with dedup, bounded queues, and consumer isolation."""

    def __init__(
        self,
        *,
        default_queue_size: int = 256,
        dedup_max_size: int = 4096,
        dedup_ttl_seconds: float = 300.0,
        max_subscriptions: Optional[int] = None,
        max_subscriptions_per_account: Optional[int] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if default_queue_size < 1 or dedup_max_size < 1:
            raise ValueError("Queue size and dedup cache size must be positive")
        resolved_max_subs = (
            int(max_subscriptions)
            if max_subscriptions is not None
            else _read_positive_int_env(
                "EVENT_BUS_MAX_SUBSCRIPTIONS", DEFAULT_MAX_SUBSCRIPTIONS
            )
        )
        resolved_max_per_acct = (
            int(max_subscriptions_per_account)
            if max_subscriptions_per_account is not None
            else _read_positive_int_env(
                "EVENT_BUS_MAX_SUBSCRIPTIONS_PER_ACCOUNT",
                DEFAULT_MAX_SUBSCRIPTIONS_PER_ACCOUNT,
            )
        )
        if resolved_max_subs < 1 or resolved_max_per_acct < 1:
            raise ValueError("Subscription limits must be positive")
        self._default_queue_size = int(default_queue_size)
        self._dedup_max_size = int(dedup_max_size)
        self._dedup_ttl = max(0.0, float(dedup_ttl_seconds))
        self._max_subscriptions = resolved_max_subs
        self._max_subscriptions_per_account = resolved_max_per_acct
        self._clock = clock
        self._lock = threading.Lock()
        self._subscriptions: Dict[str, EventSubscription] = {}
        self._pending_worker_tasks: Set[asyncio.Task[Any]] = set()
        self._dedup_cache: collections.OrderedDict[str, float] = (
            collections.OrderedDict()
        )
        self._seq = 0
        self._published = 0
        self._deduplicated = 0
        self._delivered_total = 0
        self._dropped_total = 0
        self._handler_errors_total = 0

    @staticmethod
    def _current_loop() -> Optional[asyncio.AbstractEventLoop]:
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _is_duplicate_locked(self, key: str, now_mono: float) -> bool:
        if self._dedup_ttl > 0:
            cutoff = now_mono - self._dedup_ttl
            while self._dedup_cache:
                oldest_key, oldest_ts = next(iter(self._dedup_cache.items()))
                if oldest_ts < cutoff:
                    self._dedup_cache.pop(oldest_key, None)
                else:
                    break
        if key in self._dedup_cache:
            self._dedup_cache.move_to_end(key)
            return True
        self._dedup_cache[key] = now_mono
        while len(self._dedup_cache) > self._dedup_max_size:
            self._dedup_cache.popitem(last=False)
        return False

    def subscribe(
        self,
        event_types: Optional[Iterable[EventTypeLike]] = None,
        *,
        layers: Optional[Iterable[EventLayer]] = None,
        account_id: Optional[str] = None,
        predicate: Optional[EventPredicate] = None,
        max_queue_size: Optional[int] = None,
        drop_policy: DropPolicy = DropPolicy.DROP_OLDEST,
        name: str = "",
    ) -> EventSubscription:
        qsize = (
            int(max_queue_size)
            if max_queue_size is not None
            else self._default_queue_size
        )
        if qsize < 1:
            raise ValueError("max_queue_size must be positive")
        sub_id = f"sub_{uuid.uuid4().hex[:12]}"
        sub = EventSubscription(
            self,
            subscription_id=sub_id,
            name=name or sub_id,
            queue=asyncio.Queue(maxsize=qsize),
            max_queue_size=qsize,
            drop_policy=drop_policy,
            loop=self._current_loop(),
            event_types=_normalize_event_types(event_types),
            layers=set(layers) if layers is not None else None,
            account_id=account_id,
            predicate=predicate,
        )
        with self._lock:
            if len(self._subscriptions) >= self._max_subscriptions:
                raise SubscriptionCapacityError(
                    f"Event bus subscription capacity exceeded ({self._max_subscriptions})"
                )
            if account_id is not None:
                acct_count = sum(
                    1
                    for existing in self._subscriptions.values()
                    if existing._account_id == account_id
                )
                if acct_count >= self._max_subscriptions_per_account:
                    raise SubscriptionCapacityError(
                        f"Event bus per-account subscription capacity exceeded "
                        f"for account '{account_id}' ({self._max_subscriptions_per_account})"
                    )
            self._subscriptions[sub_id] = sub
        return sub

    def subscribe_handler(
        self,
        handler: EventHandler,
        event_types: Optional[Iterable[EventTypeLike]] = None,
        *,
        layers: Optional[Iterable[EventLayer]] = None,
        account_id: Optional[str] = None,
        predicate: Optional[EventPredicate] = None,
        max_queue_size: Optional[int] = None,
        drop_policy: DropPolicy = DropPolicy.DROP_OLDEST,
        on_error: Optional[ErrorHandler] = None,
        name: str = "",
    ) -> EventSubscription:
        """Subscribe a callback executed in its own isolated bounded consumer task."""
        loop = asyncio.get_running_loop()
        sub = self.subscribe(
            event_types,
            layers=layers,
            account_id=account_id,
            predicate=predicate,
            max_queue_size=max_queue_size,
            drop_policy=drop_policy,
            name=name,
        )

        async def _consumer_loop() -> None:
            try:
                while sub.active:
                    try:
                        event = await sub._queue.get()
                    except asyncio.CancelledError:
                        return
                    if not sub.active:
                        return
                    sub._delivered += 1
                    try:
                        result = handler(event)
                        if asyncio.iscoroutine(result) or isinstance(result, Awaitable):
                            await result
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        sub._handler_errors += 1
                        with self._lock:
                            self._handler_errors_total += 1
                        logger.warning(
                            "Event handler error sub=%s event=%s: %s",
                            sub.name,
                            event.type,
                            exc,
                        )
                        if on_error is not None:
                            try:
                                on_error(event, exc)
                            except Exception:
                                pass
            except asyncio.CancelledError:
                return

        task = loop.create_task(_consumer_loop(), name=f"event-sub:{sub.name}")
        sub._worker_task = task
        with self._lock:
            self._pending_worker_tasks.add(task)

        def _on_worker_done(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._pending_worker_tasks.discard(done)

        task.add_done_callback(_on_worker_done)
        return sub

    def unsubscribe(self, subscription: EventSubscription) -> None:
        with self._lock:
            subscription._active = False
            self._subscriptions.pop(subscription.subscription_id, None)
        task = subscription._worker_task
        if task is not None and not task.done():
            task.cancel()
        # Drain queue so unsubscribed consumers never retain stale references
        try:
            while not subscription._queue.empty():
                subscription._queue.get_nowait()
        except Exception:
            pass

    def _enqueue_for_sub(
        self, sub: EventSubscription, event: EventEnvelope, seq: int
    ) -> None:
        with self._lock:
            if not sub._active or sub.subscription_id not in self._subscriptions:
                return
            q = sub._queue
            if q.full():
                if sub.drop_policy == DropPolicy.DROP_OLDEST:
                    try:
                        dropped_ev = q.get_nowait()
                        self._record_drop_locked(sub, dropped_ev, seq)
                    except asyncio.QueueEmpty:
                        pass
                    try:
                        q.put_nowait(event)
                        sub._enqueued += 1
                        self._delivered_total += 1
                    except asyncio.QueueFull:
                        self._record_drop_locked(sub, event, seq)
                else:
                    self._record_drop_locked(sub, event, seq)
                return

            try:
                q.put_nowait(event)
                sub._enqueued += 1
                self._delivered_total += 1
            except asyncio.QueueFull:
                self._record_drop_locked(sub, event, seq)

    def _record_drop_locked(
        self, sub: EventSubscription, dropped_event: EventEnvelope, seq: int
    ) -> None:
        sub._dropped += 1
        sub._unacknowledged_drops += 1
        sub._last_dropped_seq = seq
        ts = dropped_event.occurred_at
        if sub._oldest_dropped_at is None or ts < sub._oldest_dropped_at:
            sub._oldest_dropped_at = ts
        if sub._newest_dropped_at is None or ts > sub._newest_dropped_at:
            sub._newest_dropped_at = ts
        self._dropped_total += 1

    def has_subscribers(self, event_type: EventTypeLike, *, layer: EventLayer) -> bool:
        """Check active subscription type and layer filters before building an event."""
        ev_type = (
            str(event_type.value) if isinstance(event_type, Enum) else str(event_type)
        )
        with self._lock:
            return any(
                sub._active
                and (sub._layers is None or layer in sub._layers)
                and _matches_type_patterns(ev_type, sub._event_types)
                for sub in self._subscriptions.values()
            )

    def publish_nowait(self, event: EventEnvelope) -> bool:
        """Non-blocking, thread-safe publish. Returns False if deduplicated."""
        now_mono = self._clock()
        with self._lock:
            if self._is_duplicate_locked(event.dedup_key, now_mono):
                self._deduplicated += 1
                return False
            self._seq += 1
            seq = self._seq
            self._published += 1
            subs = list(self._subscriptions.values())

        current_loop = self._current_loop()
        for sub in subs:
            if not sub.matches(event):
                continue
            target_loop = sub._loop
            if (
                target_loop is not None
                and target_loop.is_running()
                and target_loop is not current_loop
            ):
                try:
                    target_loop.call_soon_threadsafe(
                        self._enqueue_for_sub, sub, event, seq
                    )
                    continue
                except RuntimeError:
                    pass
            self._enqueue_for_sub(sub, event, seq)
        return True

    async def publish(self, event: EventEnvelope) -> bool:
        """Async publish wrapper around non-blocking dispatch."""
        return self.publish_nowait(event)

    def list_subscription_metrics(self) -> List[SubscriptionMetrics]:
        with self._lock:
            subs = list(self._subscriptions.values())
        return [sub.metrics() for sub in subs]

    def metrics(self) -> BusMetrics:
        with self._lock:
            return BusMetrics(
                published_events=self._published,
                deduplicated_events=self._deduplicated,
                delivered_events=self._delivered_total,
                dropped_events=self._dropped_total,
                handler_errors=self._handler_errors_total,
                active_subscriptions=len(self._subscriptions),
                dedup_cache_size=len(self._dedup_cache),
                max_subscriptions=self._max_subscriptions,
                max_subscriptions_per_account=self._max_subscriptions_per_account,
            )

    async def close(self) -> None:
        with self._lock:
            subs = list(self._subscriptions.values())
        for sub in subs:
            await sub.aclose()
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        with self._lock:
            pending = [
                t
                for t in list(self._pending_worker_tasks)
                if not t.done()
                and (current_loop is None or t.get_loop() is current_loop)
            ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        with self._lock:
            for task in list(self._pending_worker_tasks):
                if task.done():
                    self._pending_worker_tasks.discard(task)


_default_event_bus: Optional[ModularEventBus] = None
_default_bus_lock = threading.Lock()


def get_event_bus() -> ModularEventBus:
    """Return the process-wide ModularEventBus singleton."""
    global _default_event_bus
    with _default_bus_lock:
        if _default_event_bus is None:
            _default_event_bus = ModularEventBus()
        return _default_event_bus


def reset_event_bus() -> ModularEventBus:
    """Reset the process-wide ModularEventBus (primarily for tests)."""
    global _default_event_bus
    with _default_bus_lock:
        if _default_event_bus is not None:
            for sub in list(_default_event_bus._subscriptions.values()):
                _default_event_bus.unsubscribe(sub)
        _default_event_bus = ModularEventBus()
        return _default_event_bus
