"""Tests for Transactional Outbox (EventOutboxRepository, UnitOfWork atomicity, OutboxRelay)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.database import Base
from backend.infrastructure.events import OutboxRelay
from backend.infrastructure.persistence import (
    OutboxReliabilityError,
    OutboxStatus,
    UnitOfWork,
)
from tg_signer.core.flow_durable import ExecutionStatus, build_execution_snapshot
from tg_signer.runtime.events import (
    DomainEventType,
    IntegrationEventType,
    ModularEventBus,
    TelegramUpdateEventType,
    create_event,
)
from tg_signer.runtime.supervisor import TaskSupervisor


def _make_session_factory(tmp_path):
    db_path = tmp_path / "outbox_test.sqlite"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine), engine


def test_outbox_atomic_uow_commit_rollback_dedup_and_layer_guard(tmp_path) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    try:
        # 1. Layer 1 TELEGRAM_UPDATE is forbidden in DB outbox
        with UnitOfWork(session_factory) as uow:
            tg_ev = create_event(
                TelegramUpdateEventType.MESSAGE_RECEIVED,
                {"chat_id": 1, "text": "hi"},
            )
            with pytest.raises(OutboxReliabilityError):
                uow.outbox.enqueue(tg_ev)

        # 2. Rollback cancels both business state AND outbox row atomically
        snap = build_execution_snapshot(
            run_id="run_rb",
            account_name="acc1",
            task_name="task1",
            config_revision="rev_1",
            graph_definition={"chats": []},
        )
        with pytest.raises(RuntimeError):
            with UnitOfWork(session_factory, immediate_write=True) as uow:
                uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
                ev = create_event(
                    DomainEventType.RUN_COMPLETED,
                    {"ok": True, "bot_token": "secret-tok"},
                    run_id="run_rb",
                    idempotency_key="idem_rb",
                )
                uow.outbox.enqueue(ev)
                raise RuntimeError("simulated crash before commit")

        with UnitOfWork(session_factory) as uow:
            assert uow.executions.get_by_run_id("run_rb") is None
            assert uow.outbox.get_by_idempotency_key("idem_rb") is None

        # 3. Commit persists both atomically; secrets sanitized; duplicates deduplicated
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            uow.executions.create_run(snap, initial_status=ExecutionStatus.SUCCEEDED)
            ev1 = create_event(
                DomainEventType.RUN_COMPLETED,
                {"ok": True, "api_hash": "raw-secret"},
                run_id="run_rb",
                account_id="acc1",
                idempotency_key="idem_commit",
            )
            row1, created1 = uow.outbox.enqueue(ev1)
            row2, created2 = uow.outbox.enqueue(ev1)
            uow.commit()
            assert created1 is True
            assert created2 is False
            assert row1.id == row2.id
            stored_payload = json.loads(row1.payload_json)
            assert stored_payload["api_hash"] == "***"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_outbox_relay_retry_dead_letter_requeue_and_purge(tmp_path) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    now = [1000.0]
    bus = ModularEventBus()
    bus_sub = bus.subscribe([IntegrationEventType.NOTIFICATION_REQUESTED])
    attempts = 0
    delivered_ids: list[str] = []

    async def flaky_handler(ev) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise ConnectionError("downstream unavailable")
        delivered_ids.append(ev.event_id)

    try:
        ev = create_event(
            IntegrationEventType.NOTIFICATION_REQUESTED,
            {"channel": "webhook", "summary": "done"},
            run_id="run_42",
            account_id="acc1",
            idempotency_key="notif_run_42",
        )
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            uow.outbox.enqueue(ev, max_attempts=2, now_ts=now[0])
            uow.commit()

        relay = OutboxRelay(
            session_factory,
            event_bus=bus,
            base_retry_delay=5.0,
            clock=lambda: now[0],
        )
        relay.register_handler(
            IntegrationEventType.NOTIFICATION_REQUESTED, flaky_handler
        )

        # Attempt 1 fails -> status='failed', scheduled for now + 5s
        res1 = await relay.drain_once()
        assert (res1.claimed, res1.failed, res1.dead_lettered) == (1, 1, 0)
        assert relay.stats()[OutboxStatus.FAILED.value] == 1

        # Before backoff expires -> nothing claimed
        now[0] += 2.0
        assert (await relay.drain_once()).claimed == 0

        # Attempt 2 fails -> attempt == max_attempts (2) -> dead_letter
        now[0] += 5.0
        res2 = await relay.drain_once()
        assert (res2.claimed, res2.failed, res2.dead_lettered) == (1, 0, 1)
        assert relay.stats()[OutboxStatus.DEAD_LETTER.value] == 1

        # Requeue dead letter -> Attempt 3 succeeds and mirrors to ModularEventBus
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            requeued = uow.outbox.requeue_dead_letter(ev.event_id, now_ts=now[0])
            uow.commit()
            assert requeued is not None
            assert requeued.status == OutboxStatus.PENDING.value

        res3 = await relay.drain_once()
        assert (res3.claimed, res3.delivered) == (1, 1)
        assert delivered_ids == [ev.event_id]
        mirrored = await bus_sub.get(timeout=1.0)
        assert mirrored.event_id == ev.event_id

        # Purge delivered after retention window
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            purged = uow.outbox.purge_delivered(
                older_than_seconds=0.0, now_ts=time.time() + 60.0
            )
            uow.commit()
            assert purged == 1
    finally:
        await bus.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_outbox_relay_concurrent_drain_and_supervised_lifecycle(tmp_path) -> None:
    session_factory, engine = _make_session_factory(tmp_path)
    delivered: list[str] = []

    async def handler(ev) -> None:
        await asyncio.sleep(0.01)
        delivered.append(ev.event_id)

    try:
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            for idx in range(6):
                uow.outbox.enqueue(
                    create_event(
                        DomainEventType.RUN_COMPLETED,
                        {"idx": idx},
                        run_id=f"r_{idx}",
                        idempotency_key=f"idem_r_{idx}",
                    )
                )
            uow.commit()

        supervisor = TaskSupervisor()
        relay1 = OutboxRelay(session_factory, supervisor=supervisor, poll_interval=0.05)
        relay2 = OutboxRelay(session_factory, poll_interval=0.05)
        relay1.register_handler("*", handler)
        relay2.register_handler("*", handler)

        # Concurrent drains must never double-deliver any event
        await asyncio.gather(relay1.drain_once(limit=3), relay2.drain_once(limit=3))
        await asyncio.gather(relay1.drain_once(limit=3), relay2.drain_once(limit=3))
        assert len(delivered) == 6
        assert len(set(delivered)) == 6

        # Supervised background start & graceful stop
        relay1.start()
        await asyncio.sleep(0.08)
        await relay1.stop()
        assert supervisor.active_count() == 0
    finally:
        engine.dispose()
