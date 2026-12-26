"""Unified Telegram UpdateDispatcher (Phase 4b / Phase 6).

Provides a single ordered, bounded, deduplicated update ingress per account,
bridging Kurigram/Pyrogram client handlers to both PulseFlow (TelegramEventBus),
KeywordMonitor, and the three-layer ModularEventBus without unordered duplicate
handler registrations.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from tg_signer.compat import EditedMessageHandler, MessageHandler, filters
from tg_signer.core.flow_event_bus import (
    TelegramEventBus,
    TelegramMessageEvent,
    snapshot_inline_buttons,
    snapshot_text_links,
)
from tg_signer.runtime.events import (
    DeliveryGap,
    DropPolicy,
    EventEnvelope,
    EventLayer,
    ModularEventBus,
    TelegramUpdateEventType,
    create_event,
)

logger = logging.getLogger("tg_signer.gateway.update_dispatcher")


def _normalize_chat_id(chat_id: Any) -> Optional[int]:
    if chat_id is None:
        return None
    try:
        return int(chat_id)
    except (TypeError, ValueError):
        return None


def _extract_button_snapshot(message: Any) -> tuple[Any, ...]:
    markup = getattr(message, "reply_markup", None)
    if markup is None:
        return ()
    rows = getattr(markup, "inline_keyboard", None) or getattr(markup, "keyboard", None)
    if not rows:
        return ()
    snapshot: list[tuple[str, ...]] = []
    for row in rows:
        labels = tuple(str(getattr(btn, "text", "") or "") for btn in (row or ()))
        snapshot.append(labels)
    return tuple(snapshot)


@dataclass(frozen=True)
class UpdateEvent:
    """Normalized Telegram gateway update event (Layer 1)."""

    account_name: str
    event_type: TelegramUpdateEventType
    chat_id: Optional[int] = None
    message_thread_id: Optional[int] = None
    message_id: Optional[int] = None
    sender_id: Optional[int] = None
    text: str = ""
    is_outgoing: bool = False
    occurred_at: float = field(default_factory=time.time)
    button_snapshot: tuple[Any, ...] = ()
    raw_message: Any = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    event_id: str = ""
    revision: str = ""
    inline_buttons: tuple[Any, ...] = field(default=(), repr=False)
    text_links: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if self.event_type in (
            TelegramUpdateEventType.MESSAGE_RECEIVED,
            TelegramUpdateEventType.MESSAGE_EDITED,
            TelegramUpdateEventType.CALLBACK_RECEIVED,
        ):
            payload = {
                "account": self.account_name,
                "chat_id": self.chat_id,
                "thread_id": self.message_thread_id,
                "message_id": self.message_id,
                "sender_id": self.sender_id,
                "event_type": self.event_type.value,
                "text": self.text,
                "buttons": self.inline_buttons or self.button_snapshot,
                **({"text_links": self.text_links} if self.text_links else {}),
            }
            rev = hashlib.sha256(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            object.__setattr__(self, "revision", rev)
            if not self.event_id:
                object.__setattr__(
                    self,
                    "event_id",
                    f"upd_{self.account_name}_{self.chat_id}_{self.message_thread_id}_{self.message_id}_{self.event_type.value}_{rev[:16]}",
                )
        elif not self.event_id:
            object.__setattr__(self, "event_id", f"upd_{uuid.uuid4().hex[:16]}")

    def to_envelope(self, *, correlation_id: str = "") -> EventEnvelope:
        """Convert to a sanitized Layer 1 EventEnvelope (never includes raw_message)."""
        payload: Dict[str, Any] = {
            "account_name": self.account_name,
            "chat_id": self.chat_id,
            "message_thread_id": self.message_thread_id,
            "message_id": self.message_id,
            "sender_id": self.sender_id,
            "text": self.text,
            "is_outgoing": self.is_outgoing,
            "revision": self.revision,
        }
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return create_event(
            self.event_type,
            payload,
            layer=EventLayer.TELEGRAM_UPDATE,
            event_id=self.event_id,
            occurred_at=self.occurred_at,
            correlation_id=correlation_id,
            account_id=self.account_name,
            source="telegram_gateway",
            idempotency_key=self.event_id,
        )

    def to_telegram_message_event(self) -> Optional[TelegramMessageEvent]:
        """Adapt MESSAGE_RECEIVED / MESSAGE_EDITED to PulseFlow's TelegramMessageEvent."""
        if self.chat_id is None or self.message_id is None:
            return None
        if self.event_type == TelegramUpdateEventType.MESSAGE_RECEIVED:
            legacy_type = "NEW_MESSAGE"
        elif self.event_type == TelegramUpdateEventType.MESSAGE_EDITED:
            legacy_type = "EDITED_MESSAGE"
        else:
            return None
        return TelegramMessageEvent(
            event_id="",
            chat_id=int(self.chat_id),
            message_thread_id=self.message_thread_id,
            message_id=int(self.message_id),
            sender_id=self.sender_id,
            event_type=legacy_type,
            text=self.text,
            occurred_at=self.occurred_at,
            is_outgoing=self.is_outgoing,
            button_snapshot=self.inline_buttons or self.button_snapshot,
            text_links=self.text_links,
        )


def update_event_from_message(
    account_name: str,
    message: Any,
    *,
    edited: bool = False,
) -> UpdateEvent:
    """Build an UpdateEvent from a Pyrogram/Kurigram Message object."""
    chat = getattr(message, "chat", None)
    chat_id = _normalize_chat_id(getattr(chat, "id", None))
    thread_id = getattr(message, "message_thread_id", None)
    if thread_id is None:
        thread_id = getattr(message, "topic_id", None)
    if thread_id is not None:
        try:
            thread_id = int(thread_id)
        except (TypeError, ValueError):
            thread_id = None
    msg_id = getattr(message, "id", None)
    if msg_id is not None:
        try:
            msg_id = int(msg_id)
        except (TypeError, ValueError):
            msg_id = None
    sender = getattr(message, "from_user", None) or getattr(
        message, "sender_chat", None
    )
    sender_id = getattr(sender, "id", None)
    text = str(
        getattr(message, "text", None) or getattr(message, "caption", None) or ""
    )
    return UpdateEvent(
        account_name=account_name,
        event_type=(
            TelegramUpdateEventType.MESSAGE_EDITED
            if edited
            else TelegramUpdateEventType.MESSAGE_RECEIVED
        ),
        chat_id=chat_id,
        message_thread_id=thread_id,
        message_id=msg_id,
        sender_id=sender_id,
        text=text,
        is_outgoing=bool(getattr(message, "outgoing", False)),
        occurred_at=time.time(),
        button_snapshot=_extract_button_snapshot(message),
        inline_buttons=snapshot_inline_buttons(message),
        text_links=snapshot_text_links(message),
        raw_message=message,
    )


@dataclass(frozen=True)
class DispatcherMetrics:
    dispatched_events: int
    deduplicated_events: int
    dropped_events: int
    active_subscriptions: int
    attached_clients: int
    history_keys: int


class UpdateSubscription:
    """Bounded subscription handle for UpdateDispatcher consumers."""

    def __init__(
        self,
        dispatcher: "UpdateDispatcher",
        *,
        subscription_id: str,
        name: str,
        account_name: str,
        chat_ids: Optional[Set[int]],
        message_thread_id: Optional[int],
        event_types: Optional[Set[TelegramUpdateEventType]],
        queue: asyncio.Queue[UpdateEvent],
        drop_policy: DropPolicy,
        consumer: Optional[Callable[[UpdateEvent], Any]] = None,
    ) -> None:
        self._dispatcher = dispatcher
        self.subscription_id = subscription_id
        self.name = name
        self.account_name = account_name
        self.chat_ids = chat_ids
        self.message_thread_id = message_thread_id
        self.event_types = event_types
        self._queue = queue
        self.drop_policy = drop_policy
        self._consumer = consumer
        self._active = True
        self._delivered = 0
        self._dropped = 0
        self._unacked_drops = 0
        self._oldest_dropped_at: Optional[float] = None
        self._newest_dropped_at: Optional[float] = None
        self._worker_task: Optional[asyncio.Task[Any]] = None

    @property
    def active(self) -> bool:
        return self._active

    @property
    def has_gap(self) -> bool:
        return self._unacked_drops > 0

    @property
    def dropped_events(self) -> int:
        return self._dropped

    @property
    def delivered_events(self) -> int:
        return self._delivered

    def consume_gap(self) -> Optional[DeliveryGap]:
        if self._unacked_drops <= 0:
            return None
        gap = DeliveryGap(
            dropped_events=self._unacked_drops,
            oldest_dropped_at=self._oldest_dropped_at,
            newest_dropped_at=self._newest_dropped_at,
        )
        self._unacked_drops = 0
        return gap

    def matches(self, event: UpdateEvent) -> bool:
        if not self._active:
            return False
        if self.account_name != "*" and event.account_name != self.account_name:
            return False
        if self.event_types is not None and event.event_type not in self.event_types:
            return False
        if self.chat_ids is not None:
            if event.chat_id is None or event.chat_id not in self.chat_ids:
                return False
        if (
            self.message_thread_id is not None
            and event.message_thread_id != self.message_thread_id
        ):
            return False
        return True

    async def get(self, timeout: Optional[float] = None) -> UpdateEvent:
        if timeout is None:
            ev = await self._queue.get()
        else:
            ev = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        self._delivered += 1
        return ev

    def get_nowait(self) -> UpdateEvent:
        ev = self._queue.get_nowait()
        self._delivered += 1
        return ev

    def unsubscribe(self) -> None:
        self._dispatcher.unsubscribe(self)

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


class UpdateDispatcher:
    """Unified Telegram update router isolating accounts, chats, threads, and consumers."""

    def __init__(
        self,
        *,
        event_bus: Optional[ModularEventBus] = None,
        history_size: int = 50,
        history_ttl_seconds: float = 300.0,
        default_queue_size: int = 128,
        max_history_keys: int = 1000,
    ) -> None:
        if history_size < 1 or default_queue_size < 1 or max_history_keys < 1:
            raise ValueError("Dispatcher buffer and queue sizes must be positive")
        self._event_bus = event_bus
        self._history_size = int(history_size)
        self._history_ttl = max(0.0, float(history_ttl_seconds))
        self._default_queue_size = int(default_queue_size)
        self._max_history_keys = int(max_history_keys)
        self._lock = threading.Lock()
        self._subscriptions: Dict[str, UpdateSubscription] = {}
        self._pending_worker_tasks: Set[asyncio.Task[Any]] = set()
        self._history: Dict[
            Tuple[str, Optional[int], Optional[int]], List[UpdateEvent]
        ] = {}
        self._history_last_seen: Dict[
            Tuple[str, Optional[int], Optional[int]], float
        ] = {}
        self._attached_clients: Dict[Tuple[str, int], Tuple[Any, List[Any]]] = {}
        self._dispatched = 0
        self._deduplicated = 0
        self._dropped = 0

    def subscribe(
        self,
        account_name: str,
        *,
        chat_ids: Optional[Iterable[Any]] = None,
        message_thread_id: Optional[int] = None,
        event_types: Optional[Iterable[TelegramUpdateEventType]] = None,
        min_message_id: Optional[int] = None,
        since_timestamp: Optional[float] = None,
        max_queue_size: Optional[int] = None,
        drop_policy: DropPolicy = DropPolicy.DROP_OLDEST,
        name: str = "",
    ) -> UpdateSubscription:
        qsize = (
            int(max_queue_size)
            if max_queue_size is not None
            else self._default_queue_size
        )
        normalized_chats: Optional[Set[int]] = None
        if chat_ids is not None:
            normalized_chats = {
                cid for raw in chat_ids if (cid := _normalize_chat_id(raw)) is not None
            }
        normalized_types = set(event_types) if event_types is not None else None
        sub_id = f"usub_{uuid.uuid4().hex[:12]}"
        sub = UpdateSubscription(
            self,
            subscription_id=sub_id,
            name=name or sub_id,
            account_name=account_name,
            chat_ids=normalized_chats,
            message_thread_id=message_thread_id,
            event_types=normalized_types,
            queue=asyncio.Queue(maxsize=qsize),
            drop_policy=drop_policy,
        )
        with self._lock:
            self._subscriptions[sub_id] = sub
            replay_candidates = self._collect_replay_locked(
                sub,
                min_message_id=min_message_id,
                since_timestamp=since_timestamp,
            )
            for ev in replay_candidates:
                self._enqueue_locked(sub, ev)
        return sub

    def subscribe_callback(
        self,
        account_name: str,
        callback: Callable[[UpdateEvent], Any],
        *,
        chat_ids: Optional[Iterable[Any]] = None,
        message_thread_id: Optional[int] = None,
        event_types: Optional[Iterable[TelegramUpdateEventType]] = None,
        max_queue_size: Optional[int] = None,
        drop_policy: DropPolicy = DropPolicy.DROP_OLDEST,
        name: str = "",
    ) -> UpdateSubscription:
        """Subscribe an async/sync callback in its own isolated bounded consumer task."""
        loop = asyncio.get_running_loop()
        sub = self.subscribe(
            account_name,
            chat_ids=chat_ids,
            message_thread_id=message_thread_id,
            event_types=event_types,
            max_queue_size=max_queue_size,
            drop_policy=drop_policy,
            name=name,
        )

        async def _worker() -> None:
            try:
                while sub.active:
                    try:
                        ev = await sub._queue.get()
                    except asyncio.CancelledError:
                        return
                    if not sub.active:
                        return
                    sub._delivered += 1
                    try:
                        res = callback(ev)
                        if asyncio.iscoroutine(res):
                            await res
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "UpdateDispatcher consumer error sub=%s account=%s: %s",
                            sub.name,
                            account_name,
                            exc,
                        )
            except asyncio.CancelledError:
                return

        task = loop.create_task(_worker(), name=f"tg-upd:{sub.name}")
        sub._worker_task = task
        with self._lock:
            self._pending_worker_tasks.add(task)

        def _on_worker_done(done: asyncio.Task[Any]) -> None:
            with self._lock:
                self._pending_worker_tasks.discard(done)

        task.add_done_callback(_on_worker_done)
        return sub

    def bridge_to_flow_bus(
        self,
        account_name: str,
        flow_bus: TelegramEventBus,
        *,
        chat_ids: Optional[Iterable[Any]] = None,
        include_legacy_scope: bool = False,
        name: str = "pulseflow_bridge",
    ) -> UpdateSubscription:
        """Forward account message updates into a PulseFlow TelegramEventBus."""

        async def _forward(ev: UpdateEvent) -> None:
            msg_ev = ev.to_telegram_message_event()
            if msg_ev is not None:
                await flow_bus.publish(
                    msg_ev, include_legacy_scope=include_legacy_scope
                )

        return self.subscribe_callback(
            account_name,
            _forward,
            chat_ids=chat_ids,
            event_types=(
                TelegramUpdateEventType.MESSAGE_RECEIVED,
                TelegramUpdateEventType.MESSAGE_EDITED,
            ),
            name=name,
        )

    def attach_client(
        self,
        account_name: str,
        client: Any,
        *,
        chat_ids: Optional[Iterable[Any]] = None,
    ) -> bool:
        """Attach a single MessageHandler + EditedMessageHandler pair per (account, client).

        Returns True if newly attached, False if already attached for this client instance.
        """
        attach_key = (account_name, id(client))
        with self._lock:
            if attach_key in self._attached_clients:
                return False

        async def _on_new(_client: Any, message: Any) -> None:
            ev = update_event_from_message(account_name, message, edited=False)
            await self.dispatch(ev)

        async def _on_edited(_client: Any, message: Any) -> None:
            ev = update_event_from_message(account_name, message, edited=True)
            await self.dispatch(ev)

        if chat_ids is not None:
            chat_filter = filters.chat(list(chat_ids))
            new_ref = client.add_handler(MessageHandler(_on_new, chat_filter))
            edit_ref = client.add_handler(EditedMessageHandler(_on_edited, chat_filter))
        else:
            new_ref = client.add_handler(MessageHandler(_on_new))
            edit_ref = client.add_handler(EditedMessageHandler(_on_edited))

        with self._lock:
            self._attached_clients[attach_key] = (client, [new_ref, edit_ref])
        return True

    def detach_client(self, account_name: str, client: Any) -> bool:
        """Remove attached handlers for a (account, client) pair."""
        attach_key = (account_name, id(client))
        with self._lock:
            entry = self._attached_clients.pop(attach_key, None)
        if entry is None:
            return False
        target_client, refs = entry
        for ref in refs:
            try:
                target_client.remove_handler(*ref)
            except Exception:
                pass
        return True

    def unsubscribe(self, subscription: UpdateSubscription) -> None:
        with self._lock:
            subscription._active = False
            self._subscriptions.pop(subscription.subscription_id, None)
        task = subscription._worker_task
        if task is not None and not task.done():
            task.cancel()
        try:
            while not subscription._queue.empty():
                subscription._queue.get_nowait()
        except Exception:
            pass

    def _collect_replay_locked(
        self,
        sub: UpdateSubscription,
        *,
        min_message_id: Optional[int],
        since_timestamp: Optional[float],
    ) -> List[UpdateEvent]:
        if min_message_id is None and since_timestamp is None:
            return []
        now = time.time()
        matched: List[UpdateEvent] = []
        for (_acct, _cid, _tid), buf in self._history.items():
            for ev in buf:
                if now - ev.occurred_at > self._history_ttl:
                    continue
                if ev.is_outgoing:
                    continue
                if not sub.matches(ev):
                    continue
                if min_message_id is not None:
                    if ev.message_id is None or ev.message_id <= min_message_id:
                        continue
                    if (
                        since_timestamp is not None
                        and ev.event_type == TelegramUpdateEventType.MESSAGE_RECEIVED
                        and ev.occurred_at < (since_timestamp - 0.2)
                    ):
                        continue
                elif since_timestamp is not None and ev.occurred_at < since_timestamp:
                    continue
                matched.append(ev)
        matched.sort(key=lambda e: (e.occurred_at, e.message_id or 0))
        return matched

    def _enqueue_locked(self, sub: UpdateSubscription, event: UpdateEvent) -> None:
        q = sub._queue
        if q.full():
            if sub.drop_policy == DropPolicy.DROP_OLDEST:
                try:
                    dropped = q.get_nowait()
                    self._record_drop_locked(sub, dropped)
                except asyncio.QueueEmpty:
                    pass
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    self._record_drop_locked(sub, event)
            else:
                self._record_drop_locked(sub, event)
            return
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            self._record_drop_locked(sub, event)

    def _record_drop_locked(
        self, sub: UpdateSubscription, dropped: UpdateEvent
    ) -> None:
        sub._dropped += 1
        sub._unacked_drops += 1
        ts = dropped.occurred_at
        if sub._oldest_dropped_at is None or ts < sub._oldest_dropped_at:
            sub._oldest_dropped_at = ts
        if sub._newest_dropped_at is None or ts > sub._newest_dropped_at:
            sub._newest_dropped_at = ts
        self._dropped += 1

    def _evict_histories_locked(self, now: float) -> None:
        if len(self._history) <= self._max_history_keys:
            return
        ordered = sorted(
            self._history.keys(),
            key=lambda k: self._history_last_seen.get(k, 0.0),
        )
        for key in ordered:
            expired = now - self._history_last_seen.get(key, 0.0) > self._history_ttl
            if expired or len(self._history) > self._max_history_keys:
                self._history.pop(key, None)
                self._history_last_seen.pop(key, None)
            else:
                break

    async def dispatch(self, event: UpdateEvent) -> bool:
        """Deduplicate, buffer, fan out to subscribers, and mirror to ModularEventBus."""
        now = time.time()
        hist_key = (event.account_name, event.chat_id, event.message_thread_id)
        with self._lock:
            buf = self._history.setdefault(hist_key, [])
            if event.message_id is not None:
                latest = next(
                    (
                        existing
                        for existing in reversed(buf)
                        if existing.message_id == event.message_id
                        and existing.event_type == event.event_type
                        and now - existing.occurred_at <= self._history_ttl
                    ),
                    None,
                )
                if latest is not None and latest.event_id == event.event_id:
                    self._deduplicated += 1
                    return False

            buf.append(event)
            self._history[hist_key] = [
                item
                for item in buf[-self._history_size :]
                if now - item.occurred_at <= self._history_ttl
            ]
            self._history_last_seen[hist_key] = now
            self._evict_histories_locked(now)
            self._dispatched += 1

            for sub in list(self._subscriptions.values()):
                if sub.matches(event):
                    self._enqueue_locked(sub, event)

        if self._event_bus is not None:
            self._event_bus.publish_nowait(event.to_envelope())
        return True

    async def dispatch_connection_changed(
        self,
        account_name: str,
        state: str,
        *,
        reason: str = "",
    ) -> bool:
        return await self.dispatch(
            UpdateEvent(
                account_name=account_name,
                event_type=TelegramUpdateEventType.CONNECTION_CHANGED,
                metadata={"state": state, "reason": reason},
            )
        )

    async def dispatch_session_invalidated(
        self,
        account_name: str,
        *,
        reason: str = "",
    ) -> bool:
        return await self.dispatch(
            UpdateEvent(
                account_name=account_name,
                event_type=TelegramUpdateEventType.SESSION_INVALIDATED,
                metadata={"reason": reason},
            )
        )

    def metrics(self) -> DispatcherMetrics:
        with self._lock:
            return DispatcherMetrics(
                dispatched_events=self._dispatched,
                deduplicated_events=self._deduplicated,
                dropped_events=self._dropped,
                active_subscriptions=len(self._subscriptions),
                attached_clients=len(self._attached_clients),
                history_keys=len(self._history),
            )

    async def close(self) -> None:
        with self._lock:
            subs = list(self._subscriptions.values())
            attached = list(self._attached_clients.keys())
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
        for account_name, _client_id in attached:
            with self._lock:
                entry = self._attached_clients.pop((account_name, _client_id), None)
            if entry is not None:
                client, refs = entry
                for ref in refs:
                    try:
                        client.remove_handler(*ref)
                    except Exception:
                        pass
