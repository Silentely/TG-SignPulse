"""Integration bridges connecting ModularEventBus, OutboxRelay, NotificationOutbox,
SSE, ChatOps, KeywordMonitor, and PulseFlow UpdateDispatcher (Phase 6).
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, Iterable, Mapping, Optional

from backend.services.notification_outbox import (
    NotificationOutbox,
    make_notification_envelope,
)
from tg_signer.core.gateway.update_dispatcher import (
    UpdateDispatcher,
    UpdateEvent,
    UpdateSubscription,
)
from tg_signer.runtime.diagnostics import log_runtime_event
from tg_signer.runtime.events import (
    DomainEventType,
    EventEnvelope,
    EventLayer,
    IntegrationEventType,
    ModularEventBus,
    TelegramUpdateEventType,
    create_event,
    get_event_bus,
)

logger = logging.getLogger("backend.infrastructure.events.bridges")


class NotificationOutboxBridge:
    """Bridges reliable NOTIFICATION_REQUESTED outbox events to NotificationOutbox receipts."""

    def __init__(
        self,
        notification_outbox: NotificationOutbox,
        senders: Optional[
            Mapping[str, Callable[[EventEnvelope], Awaitable[Any]]]
        ] = None,
    ) -> None:
        self._outbox = notification_outbox
        self._senders: Dict[str, Callable[[EventEnvelope], Awaitable[Any]]] = dict(
            senders or {}
        )

    def register_channel_sender(
        self, channel: str, sender: Callable[[EventEnvelope], Awaitable[Any]]
    ) -> None:
        self._senders[str(channel)] = sender

    async def handle_event(self, event: EventEnvelope) -> str:
        """Deliver a NOTIFICATION_REQUESTED envelope through NotificationOutbox receipts."""
        channel = str(event.payload.get("channel") or "default")
        sender = self._senders.get(channel)
        if sender is None:
            raise LookupError(
                f"No notification sender registered for channel={channel}"
            )

        run_id = event.run_id or event.correlation_id or event.event_id
        notif_env = make_notification_envelope(
            event_type=event.type,
            account_name=event.account_id or "",
            task_name=event.task_id or "",
            run_id=run_id,
            payload=event.payload,
            aggregate_status=str(event.payload.get("aggregate_status") or ""),
        )
        self._outbox.enqueue_notification(notif_env, channel)
        state = await self._outbox.deliver_notification(
            notif_env.notification_id,
            channel,
            lambda: sender(event),
        )
        if state == "failed":
            raise RuntimeError(
                f"Notification delivery failed for channel={channel} id={notif_env.notification_id}"
            )
        return state


class KeywordMonitorDispatcherAdapter:
    """Routes a Telegram client's updates through UpdateDispatcher to KeywordMonitor."""

    def __init__(self, dispatcher: UpdateDispatcher) -> None:
        self._dispatcher = dispatcher
        self._subscriptions: Dict[str, UpdateSubscription] = {}

    def attach_account(
        self,
        account_name: str,
        client: Any,
        chat_ids: Iterable[Any],
        on_message: Callable[[str, Any, Any], Awaitable[Any]],
    ) -> UpdateSubscription:
        """Attach client once via UpdateDispatcher and subscribe keyword monitor callback."""
        self.detach_account(account_name)
        chat_id_list = list(chat_ids)
        self._dispatcher.attach_client(account_name, client, chat_ids=chat_id_list)

        async def _consume(ev: UpdateEvent) -> None:
            if ev.raw_message is None:
                return
            await on_message(account_name, client, ev.raw_message)

        sub = self._dispatcher.subscribe_callback(
            account_name,
            _consume,
            chat_ids=chat_id_list,
            event_types=(
                TelegramUpdateEventType.MESSAGE_RECEIVED,
                TelegramUpdateEventType.MESSAGE_EDITED,
            ),
            name=f"keyword_monitor:{account_name}",
        )
        self._subscriptions[account_name] = sub
        return sub

    def detach_account(self, account_name: str, client: Any = None) -> None:
        sub = self._subscriptions.pop(account_name, None)
        if sub is not None:
            sub.unsubscribe()
        if client is not None:
            self._dispatcher.detach_client(account_name, client)

    async def close(self) -> None:
        for sub in list(self._subscriptions.values()):
            await sub.aclose()
        self._subscriptions.clear()


def publish_sse_event(
    payload: Mapping[str, Any],
    *,
    account_id: Optional[str] = None,
    task_id: Optional[str] = None,
    run_id: Optional[str] = None,
    bus: Optional[ModularEventBus] = None,
) -> bool:
    """Publish a low-overhead in-memory SSEEventPublished envelope.

    Short-circuits immediately when no active bus subscriber listens for
    SSE_EVENT_PUBLISHED, avoiding EventEnvelope allocation and dedup cache churn (PERF-4).
    """
    target = bus or get_event_bus()
    if not target.has_subscribers(
        IntegrationEventType.SSE_EVENT_PUBLISHED, layer=EventLayer.INTEGRATION
    ):
        return False
    env = create_event(
        IntegrationEventType.SSE_EVENT_PUBLISHED,
        payload,
        account_id=account_id,
        task_id=task_id,
        run_id=run_id,
        source="sign_history_sse",
    )
    published = target.publish_nowait(env)
    if published:
        log_runtime_event(
            "sse_event_published",
            "published",
            event_id=env.event_id,
            level=logging.DEBUG,
        )
    return published


def publish_rule_matched_event(
    *,
    account_name: str,
    task_name: str,
    keyword: str,
    chat_id: Any = None,
    message_id: Any = None,
    bus: Optional[ModularEventBus] = None,
) -> bool:
    """Publish a DomainEventType.RULE_MATCHED envelope when a keyword monitor rule hits."""
    target = bus or get_event_bus()
    env = create_event(
        DomainEventType.RULE_MATCHED,
        {
            "account_name": account_name,
            "task_name": task_name,
            "keyword": keyword,
            "chat_id": chat_id,
            "message_id": message_id,
        },
        account_id=account_name,
        task_id=task_name,
        source="keyword_monitor",
    )
    return target.publish_nowait(env)


def publish_chatops_event(
    *,
    command: str,
    chat_id: str,
    task_name: Optional[str] = None,
    account_name: Optional[str] = None,
    bus: Optional[ModularEventBus] = None,
) -> bool:
    """Publish an IntegrationEventType.CHATOPS_EVENT_PUBLISHED envelope."""
    target = bus or get_event_bus()
    env = create_event(
        IntegrationEventType.CHATOPS_EVENT_PUBLISHED,
        {
            "command": command,
            "chat_id": str(chat_id),
            "task_name": task_name,
            "account_name": account_name,
        },
        account_id=account_name,
        task_id=task_name,
        source="chatops_bot",
    )
    return target.publish_nowait(env)
