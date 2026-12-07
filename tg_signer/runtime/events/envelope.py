"""Three-layer event taxonomy and unified EventEnvelope (Phase 6)."""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Union

EVENT_SCHEMA_VERSION = "1.0"

_SENSITIVE_KEY_TOKENS = (
    "api_hash",
    "session_string",
    "bot_token",
    "password",
    "secret",
    "authorization",
    "access_token",
    "private_key",
)


class EventLayer(str, Enum):
    """Three architectural event layers."""

    TELEGRAM_UPDATE = "telegram_update"
    DOMAIN = "domain"
    INTEGRATION = "integration"


class TelegramUpdateEventType(str, Enum):
    """Layer 1: Telegram gateway update events (ephemeral in-memory channel)."""

    MESSAGE_RECEIVED = "telegram.message_received"
    MESSAGE_EDITED = "telegram.message_edited"
    CALLBACK_RECEIVED = "telegram.callback_received"
    CONNECTION_CHANGED = "telegram.connection_changed"
    SESSION_INVALIDATED = "telegram.session_invalidated"


class DomainEventType(str, Enum):
    """Layer 2: Business domain events."""

    ACCOUNT_UPDATED = "domain.account_updated"
    TASK_CREATED = "domain.task_created"
    TASK_UPDATED = "domain.task_updated"
    TASK_DELETED = "domain.task_deleted"
    TRIGGER_FIRED = "domain.trigger_fired"
    RUN_QUEUED = "domain.run_queued"
    RUN_STARTED = "domain.run_started"
    NODE_COMPLETED = "domain.node_completed"
    RUN_COMPLETED = "domain.run_completed"
    RUN_FAILED = "domain.run_failed"
    RULE_MATCHED = "domain.rule_matched"
    DECISION_COMPLETED = "domain.decision_completed"


class IntegrationEventType(str, Enum):
    """Layer 3: Cross-boundary integration events."""

    NOTIFICATION_REQUESTED = "integration.notification_requested"
    WEBHOOK_REQUESTED = "integration.webhook_requested"
    SSE_EVENT_PUBLISHED = "integration.sse_event_published"
    PLUGIN_EVENT_DISPATCHED = "integration.plugin_event_dispatched"
    CHATOPS_EVENT_PUBLISHED = "integration.chatops_event_published"


EventTypeLike = Union[
    TelegramUpdateEventType,
    DomainEventType,
    IntegrationEventType,
    str,
]

# Events that require durable delivery via Transactional Outbox when persisted.
RELIABLE_OUTBOX_EVENT_TYPES = frozenset(
    {
        DomainEventType.RUN_COMPLETED.value,
        DomainEventType.RUN_FAILED.value,
        IntegrationEventType.NOTIFICATION_REQUESTED.value,
        IntegrationEventType.WEBHOOK_REQUESTED.value,
    }
)


def infer_event_layer(event_type: EventTypeLike) -> EventLayer:
    """Infer the EventLayer from a typed enum or canonical event type string."""
    if isinstance(event_type, TelegramUpdateEventType):
        return EventLayer.TELEGRAM_UPDATE
    if isinstance(event_type, DomainEventType):
        return EventLayer.DOMAIN
    if isinstance(event_type, IntegrationEventType):
        return EventLayer.INTEGRATION

    raw = str(event_type or "").strip().lower()
    if raw.startswith("telegram."):
        return EventLayer.TELEGRAM_UPDATE
    if raw.startswith("integration."):
        return EventLayer.INTEGRATION
    return EventLayer.DOMAIN


def sanitize_event_payload(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact obvious secret fields before serialization or outbox storage."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            lower_key = key_str.lower()
            if any(token in lower_key for token in _SENSITIVE_KEY_TOKENS):
                cleaned[key_str] = "***"
            else:
                cleaned[key_str] = sanitize_event_payload(v, _depth=_depth + 1)
        return cleaned
    if isinstance(value, list):
        return [sanitize_event_payload(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [sanitize_event_payload(item, _depth=_depth + 1) for item in value]
    return value


@dataclass(frozen=True)
class EventEnvelope:
    """Unified event envelope shared across all three event layers."""

    event_id: str
    type: str
    layer: EventLayer
    occurred_at: float
    payload: Dict[str, Any] = field(default_factory=dict)
    schema_version: str = EVENT_SCHEMA_VERSION
    correlation_id: str = ""
    run_id: Optional[str] = None
    task_id: Optional[str] = None
    account_id: Optional[str] = None
    source: str = ""
    idempotency_key: Optional[str] = None

    @property
    def dedup_key(self) -> str:
        """Key used for event deduplication (idempotency_key preferred over event_id)."""
        return self.idempotency_key or self.event_id

    @property
    def is_reliable(self) -> bool:
        """Whether this event type belongs to the reliable Transactional Outbox tier."""
        return self.type in RELIABLE_OUTBOX_EVENT_TYPES

    def to_dict(self, *, sanitize: bool = True) -> Dict[str, Any]:
        payload_copy = (
            sanitize_event_payload(self.payload)
            if sanitize
            else copy.deepcopy(self.payload)
        )
        return {
            "event_id": self.event_id,
            "type": self.type,
            "layer": self.layer.value,
            "schema_version": self.schema_version,
            "occurred_at": self.occurred_at,
            "correlation_id": self.correlation_id,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "account_id": self.account_id,
            "source": self.source,
            "idempotency_key": self.idempotency_key,
            "payload": payload_copy,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EventEnvelope":
        raw_type = str(data.get("type") or "")
        raw_layer = data.get("layer")
        layer = (
            EventLayer(raw_layer)
            if isinstance(raw_layer, str) and raw_layer in {e.value for e in EventLayer}
            else infer_event_layer(raw_type)
        )
        payload = data.get("payload")
        return cls(
            event_id=str(data.get("event_id") or f"evt_{uuid.uuid4().hex[:16]}"),
            type=raw_type,
            layer=layer,
            occurred_at=float(data.get("occurred_at") or time.time()),
            payload=dict(payload) if isinstance(payload, Mapping) else {},
            schema_version=str(data.get("schema_version") or EVENT_SCHEMA_VERSION),
            correlation_id=str(data.get("correlation_id") or ""),
            run_id=data.get("run_id"),
            task_id=data.get("task_id"),
            account_id=data.get("account_id"),
            source=str(data.get("source") or ""),
            idempotency_key=data.get("idempotency_key"),
        )


def create_event(
    event_type: EventTypeLike,
    payload: Optional[Mapping[str, Any]] = None,
    *,
    layer: Optional[EventLayer] = None,
    event_id: Optional[str] = None,
    schema_version: str = EVENT_SCHEMA_VERSION,
    occurred_at: Optional[float] = None,
    correlation_id: str = "",
    run_id: Optional[str] = None,
    task_id: Optional[str] = None,
    account_id: Optional[str] = None,
    source: str = "",
    idempotency_key: Optional[str] = None,
    sanitize: bool = True,
) -> EventEnvelope:
    """Create a normalized EventEnvelope with inferred layer and optional sanitization."""
    type_str = event_type.value if isinstance(event_type, Enum) else str(event_type)
    resolved_layer = layer if layer is not None else infer_event_layer(event_type)
    raw_payload = dict(payload) if payload is not None else {}
    safe_payload = sanitize_event_payload(raw_payload) if sanitize else raw_payload
    return EventEnvelope(
        event_id=event_id or f"evt_{uuid.uuid4().hex[:16]}",
        type=type_str,
        layer=resolved_layer,
        occurred_at=time.time() if occurred_at is None else float(occurred_at),
        payload=safe_payload,
        schema_version=schema_version,
        correlation_id=correlation_id or (run_id or ""),
        run_id=run_id,
        task_id=task_id,
        account_id=account_id,
        source=source,
        idempotency_key=idempotency_key,
    )
