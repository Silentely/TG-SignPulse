"""发布前自查补强的回归用例：连接释放、时区、outbox 恢复、契约与输入校验。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    EventOutboxRepository,
    UnitOfWork,
    run_with_sqlite_retry,
)
from backend.models.execution import EventOutboxModel
from backend.schemas.runtime import RuntimeQueueItem, RuntimeRun, RuntimeRunDetail
from tg_signer.decision.models import ActionScopePolicy
from tg_signer.decision.security import (
    DecisionSecurityError,
    validate_structured_decision,
)
from tg_signer.runtime.events import (
    DomainEventType,
    EventLayer,
    create_event,
)


class _BoomSession:
    """首次执行 BEGIN IMMEDIATE 即失败的会话替身。"""

    def __init__(self) -> None:
        self.closed = False

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def execute(self, *_args, **_kwargs):
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

    def close(self) -> None:
        self.closed = True


def test_uow_enter_releases_session_when_begin_immediate_fails():
    session = _BoomSession()
    uow = UnitOfWork(lambda: session, immediate_write=True)

    with pytest.raises(OperationalError):
        uow.__enter__()

    assert session.closed is True


def test_uow_retry_does_not_leak_pool_connections_under_lock(tmp_path):
    db_path = tmp_path / "locked.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"timeout": 0.05})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    holder = sqlite3.connect(db_path, timeout=0.05)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("CREATE TABLE IF NOT EXISTS _lock_probe (x INTEGER)")
    try:
        with pytest.raises(OperationalError):
            run_with_sqlite_retry(
                lambda: UnitOfWork(factory, immediate_write=True).__enter__(),
                max_retries=2,
                base_delay=0.001,
            )
        assert engine.pool.checkedout() == 0
    finally:
        holder.rollback()
        holder.close()
        engine.dispose()


def test_outbox_envelope_treats_naive_created_at_as_utc():
    created_at = datetime(2026, 1, 2, 3, 4, 5)
    row = EventOutboxModel(
        event_id="evt_tz",
        idempotency_key="evt_tz",
        event_type=DomainEventType.RUN_COMPLETED.value,
        layer=EventLayer.DOMAIN.value,
        schema_version="1.0",
        correlation_id="",
        run_id=None,
        task_id=None,
        account_id=None,
        source="test",
        payload_json=None,
        status="pending",
        attempt=0,
        max_attempts=5,
        next_attempt_at=0.0,
        last_error=None,
        created_at=created_at,
        updated_at=created_at,
        delivered_at=None,
    )

    envelope = EventOutboxRepository.to_envelope(row)

    expected = created_at.replace(tzinfo=timezone.utc).timestamp()
    assert envelope.occurred_at == pytest.approx(expected)


def _outbox_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'outbox_hardening.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False), engine


def test_stale_processing_events_are_reclaimed_after_crash(tmp_path):
    factory, engine = _outbox_factory(tmp_path)
    try:
        event = create_event(
            DomainEventType.RUN_COMPLETED,
            {"ok": True},
            idempotency_key="idem_stale",
        )
        with UnitOfWork(factory, immediate_write=True) as uow:
            uow.outbox.enqueue(event)
            uow.commit()

        with UnitOfWork(factory, immediate_write=True) as uow:
            claimed_ids = [
                row.event_id
                for row in uow.outbox.claim_due(
                    now_ts=datetime.now(timezone.utc).timestamp()
                )
            ]
            uow.commit()
        assert claimed_ids == [event.event_id]

        # 新鲜 PROCESSING 不得被回收，避免误伤仍在处理的事件
        with UnitOfWork(factory, immediate_write=True) as uow:
            assert uow.outbox.requeue_stale_processing(3600.0) == 0
            uow.commit()

        with UnitOfWork(factory, immediate_write=True) as uow:
            assert uow.outbox.requeue_stale_processing(0.0) == 1
            uow.commit()

        with UnitOfWork(factory, immediate_write=True) as uow:
            again_ids = [
                row.event_id
                for row in uow.outbox.claim_due(
                    now_ts=datetime.now(timezone.utc).timestamp() + 1
                )
            ]
            uow.commit()
        assert again_ids == [event.event_id]
    finally:
        engine.dispose()


def test_runtime_optional_fields_are_not_published_as_required():
    queue_required = RuntimeQueueItem.schema()["required"]
    run_required = RuntimeRun.schema()["required"]
    detail_required = RuntimeRunDetail.schema()["required"]

    assert "run_id" not in queue_required
    assert "lease_expires_at" not in queue_required
    assert "failure_code" not in run_required
    assert "started_at" not in run_required
    assert "finished_at" not in run_required
    assert "latest_checkpoint" not in detail_required


def test_non_finite_confidence_is_rejected():
    policy = ActionScopePolicy(allowed_actions=frozenset({"ok"}))

    with pytest.raises(DecisionSecurityError) as exc_nan:
        validate_structured_decision(
            {"selected": "ok", "confidence": float("nan")},
            allowed_choices=["ok"],
            policy=policy,
        )
    assert exc_nan.value.code == "CONFIDENCE_OUT_OF_RANGE"

    with pytest.raises(DecisionSecurityError) as exc_nan_str:
        validate_structured_decision(
            '{"selected": "ok", "confidence": "nan"}',
            allowed_choices=["ok"],
            policy=policy,
        )
    assert exc_nan_str.value.code == "CONFIDENCE_OUT_OF_RANGE"
