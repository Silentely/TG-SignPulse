"""Transactional Outbox Repository integrated with UnitOfWork (Phase 6)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.infrastructure.persistence.time_utils import utc_now as _utc_now
from backend.models.execution import EventOutboxModel
from tg_signer.runtime.events import EventEnvelope, EventLayer


class OutboxStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


class OutboxReliabilityError(ValueError):
    """Raised when an ephemeral Telegram update event is mistakenly routed to DB outbox."""


class EventOutboxRepository:
    """Repository managing EventOutboxModel within a UnitOfWork transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def enqueue(
        self,
        envelope: EventEnvelope,
        *,
        idempotency_key: Optional[str] = None,
        max_attempts: int = 5,
        now_ts: Optional[float] = None,
    ) -> Tuple[EventOutboxModel, bool]:
        """Persist a reliable domain/integration event in the current DB transaction.

        Refuses Layer 1 TELEGRAM_UPDATE events to prevent unbounded DB bloat.
        Deduplicates by idempotency_key (or event_id).
        """
        if envelope.layer == EventLayer.TELEGRAM_UPDATE:
            raise OutboxReliabilityError(
                f"Ephemeral Telegram update event {envelope.type!r} must not be persisted to event_outbox"
            )

        idem_key = (idempotency_key or envelope.dedup_key).strip()
        if not idem_key:
            raise ValueError("idempotency_key or event_id is required")

        existing = (
            self._session.query(EventOutboxModel)
            .filter(
                (EventOutboxModel.idempotency_key == idem_key)
                | (EventOutboxModel.event_id == envelope.event_id)
            )
            .first()
        )
        if existing is not None:
            return existing, False

        ts = time.time() if now_ts is None else float(now_ts)
        now_dt = _utc_now()
        safe_dict = envelope.to_dict(sanitize=True)
        row = EventOutboxModel(
            event_id=envelope.event_id,
            idempotency_key=idem_key,
            event_type=envelope.type,
            layer=envelope.layer.value,
            schema_version=envelope.schema_version,
            correlation_id=envelope.correlation_id,
            run_id=envelope.run_id,
            task_id=envelope.task_id,
            account_id=envelope.account_id,
            source=envelope.source,
            payload_json=json.dumps(
                safe_dict["payload"], ensure_ascii=False, default=str
            ),
            status=OutboxStatus.PENDING.value,
            attempt=0,
            max_attempts=max(1, int(max_attempts)),
            next_attempt_at=ts,
            last_error=None,
            created_at=now_dt,
            updated_at=now_dt,
            delivered_at=None,
        )
        self._session.add(row)
        self._session.flush()
        return row, True

    def get_by_event_id(self, event_id: str) -> Optional[EventOutboxModel]:
        return (
            self._session.query(EventOutboxModel)
            .filter(EventOutboxModel.event_id == event_id)
            .first()
        )

    def get_by_idempotency_key(
        self, idempotency_key: str
    ) -> Optional[EventOutboxModel]:
        return (
            self._session.query(EventOutboxModel)
            .filter(EventOutboxModel.idempotency_key == idempotency_key)
            .first()
        )

    def claim_due(
        self,
        limit: int = 50,
        *,
        now_ts: Optional[float] = None,
    ) -> List[EventOutboxModel]:
        """Claim due pending/failed records atomically within the current transaction."""
        ts = time.time() if now_ts is None else float(now_ts)
        query = self._session.query(EventOutboxModel).filter(
            EventOutboxModel.status.in_(
                [OutboxStatus.PENDING.value, OutboxStatus.FAILED.value]
            ),
            EventOutboxModel.next_attempt_at <= ts,
        )
        bind = self._session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            # SQLite 由 BEGIN IMMEDIATE 串行化；PostgreSQL 需行级锁避免多个 relay
            # 同时领取同一批待投递事件（否则会重复投递副作用）。
            query = query.with_for_update(skip_locked=True)
        rows = (
            query.order_by(
                EventOutboxModel.next_attempt_at.asc(), EventOutboxModel.id.asc()
            )
            .limit(max(1, int(limit)))
            .all()
        )
        now_dt = _utc_now()
        for row in rows:
            row.status = OutboxStatus.PROCESSING.value
            row.attempt = int(row.attempt) + 1
            row.updated_at = now_dt
        if rows:
            self._session.flush()
        return rows

    def requeue_stale_processing(
        self,
        older_than_seconds: float,
        *,
        now_ts: Optional[float] = None,
    ) -> int:
        """回退崩溃/停机后遗留的 PROCESSING 事件，恢复 at-least-once 语义。

        relay 在领取后、落库终态前退出时，事件会停留在 PROCESSING 且永远不会
        被 ``claim_due`` 再选中。调用方（relay 启动时）按较大的 stale 阈值回收，
        避免误伤仍在正常处理中的慢任务。
        """
        ts = time.time() if now_ts is None else float(now_ts)
        now_dt = _utc_now()
        cutoff = now_dt - timedelta(seconds=max(0.0, float(older_than_seconds)))
        updated = (
            self._session.query(EventOutboxModel)
            .filter(
                EventOutboxModel.status == OutboxStatus.PROCESSING.value,
                EventOutboxModel.updated_at <= cutoff,
            )
            .update(
                {
                    "status": OutboxStatus.PENDING.value,
                    "next_attempt_at": ts,
                    "updated_at": now_dt,
                    "last_error": "reclaimed_stale_processing",
                }
            )
        )
        self._session.flush()
        return int(updated)

    def mark_delivered(self, event_id: str) -> Optional[EventOutboxModel]:
        row = self.get_by_event_id(event_id)
        if row is None:
            return None
        now_dt = _utc_now()
        row.status = OutboxStatus.DELIVERED.value
        row.last_error = None
        row.updated_at = now_dt
        row.delivered_at = now_dt
        self._session.flush()
        return row

    def mark_failed(
        self,
        event_id: str,
        error: str,
        *,
        now_ts: Optional[float] = None,
        retry_delay_seconds: Optional[float] = None,
        base_retry_delay: float = 2.0,
        max_retry_delay: float = 300.0,
    ) -> Optional[EventOutboxModel]:
        row = self.get_by_event_id(event_id)
        if row is None:
            return None
        ts = time.time() if now_ts is None else float(now_ts)
        now_dt = _utc_now()
        row.last_error = str(error)[:1000]
        row.updated_at = now_dt
        if int(row.attempt) >= int(row.max_attempts):
            row.status = OutboxStatus.DEAD_LETTER.value
        else:
            delay = (
                float(retry_delay_seconds)
                if retry_delay_seconds is not None
                else min(
                    float(max_retry_delay),
                    float(base_retry_delay) * (2 ** max(0, int(row.attempt) - 1)),
                )
            )
            row.status = OutboxStatus.FAILED.value
            row.next_attempt_at = ts + max(0.0, delay)
        self._session.flush()
        return row

    def requeue_dead_letter(
        self,
        event_id: str,
        *,
        now_ts: Optional[float] = None,
    ) -> Optional[EventOutboxModel]:
        row = self.get_by_event_id(event_id)
        if row is None or row.status != OutboxStatus.DEAD_LETTER.value:
            return None
        ts = time.time() if now_ts is None else float(now_ts)
        row.status = OutboxStatus.PENDING.value
        row.attempt = 0
        row.next_attempt_at = ts
        row.last_error = None
        row.updated_at = _utc_now()
        self._session.flush()
        return row

    def list_by_status(
        self, status: str, *, limit: int = 100
    ) -> List[EventOutboxModel]:
        return (
            self._session.query(EventOutboxModel)
            .filter(EventOutboxModel.status == status)
            .order_by(EventOutboxModel.id.asc())
            .limit(max(1, int(limit)))
            .all()
        )

    def purge_delivered(
        self, older_than_seconds: float, *, now_ts: Optional[float] = None
    ) -> int:
        now_dt = (
            datetime.fromtimestamp(now_ts, tz=timezone.utc)
            if now_ts is not None
            else _utc_now()
        )
        cutoff = now_dt - timedelta(seconds=max(0.0, float(older_than_seconds)))
        deleted = (
            self._session.query(EventOutboxModel)
            .filter(
                EventOutboxModel.status == OutboxStatus.DELIVERED.value,
                EventOutboxModel.delivered_at.isnot(None),
                EventOutboxModel.delivered_at < cutoff,
            )
            .delete(synchronize_session=False)
        )
        self._session.flush()
        return int(deleted)

    def stats(self) -> Dict[str, int]:
        counts = {status.value: 0 for status in OutboxStatus}
        rows = (
            self._session.query(
                EventOutboxModel.status, func.count(EventOutboxModel.id)
            )
            .group_by(EventOutboxModel.status)
            .all()
        )
        for status_val, cnt in rows:
            counts[str(status_val)] = int(cnt)
        return counts

    @staticmethod
    def to_envelope(row: EventOutboxModel) -> EventEnvelope:
        try:
            payload = json.loads(row.payload_json) if row.payload_json else {}
        except Exception:
            payload = {}
        # SQLite 的 DateTime(timezone=True) 读取后是 naive UTC；直接 .timestamp()
        # 会按进程本地时区解释，默认 Asia/Hong_Kong 下偏差 8 小时。
        if row.created_at is None:
            occurred_at = time.time()
        elif row.created_at.tzinfo is None:
            occurred_at = row.created_at.replace(tzinfo=timezone.utc).timestamp()
        else:
            occurred_at = row.created_at.timestamp()
        return EventEnvelope(
            event_id=row.event_id,
            type=row.event_type,
            layer=EventLayer(row.layer),
            occurred_at=occurred_at,
            payload=payload if isinstance(payload, dict) else {},
            schema_version=row.schema_version,
            correlation_id=row.correlation_id,
            run_id=row.run_id,
            task_id=row.task_id,
            account_id=row.account_id,
            source=row.source,
            idempotency_key=row.idempotency_key,
        )
