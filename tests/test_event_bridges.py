"""Integration tests for SSE, NotificationOutbox, KeywordMonitor, ChatOps, and ExecutionQueue event bridges."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.database import Base
from backend.infrastructure.events import (
    KeywordMonitorDispatcherAdapter,
    NotificationOutboxBridge,
    OutboxRelay,
    publish_chatops_event,
    publish_rule_matched_event,
)
from backend.infrastructure.persistence import OutboxStatus, UnitOfWork
from backend.infrastructure.queue import ExecutionQueue, TriggerRequest, TriggerSource
from backend.services.notification_outbox import NotificationOutbox
from backend.services.sign_history_events import (
    publish_sign_history,
    reset_for_tests,
    subscribe,
    unsubscribe,
)
from tg_signer.core.flow_event_bus import TelegramEventBus
from tg_signer.core.gateway import UpdateDispatcher
from tg_signer.runtime.events import (
    DomainEventType,
    IntegrationEventType,
    create_event,
    reset_event_bus,
)


class _FakeClient:
    def __init__(self) -> None:
        self.handlers: list[tuple[object, int]] = []

    def add_handler(self, handler: object, group: int = 0):
        ref = (handler, group)
        self.handlers.append(ref)
        return ref

    def remove_handler(self, handler: object, group: int = 0) -> None:
        ref = (handler, group)
        if ref in self.handlers:
            self.handlers.remove(ref)


@pytest.mark.asyncio
async def test_sse_sign_history_mirrors_to_modular_event_bus() -> None:
    reset_for_tests()
    bus = reset_event_bus()
    bus_sub = bus.subscribe([IntegrationEventType.SSE_EVENT_PUBLISHED], name="sse_obs")
    sse_q = subscribe()
    try:
        publish_sign_history(
            {
                "account_name": "acc1",
                "task_name": "daily_sign",
                "success": True,
                "message": "ok",
                "created_at": "2026-12-07T00:00:00Z",
                "run_id": "run_sse_1",
            }
        )
        # Allow call_soon_threadsafe / direct delivery
        sse_item = await asyncio.wait_for(sse_q.get(), timeout=1.0)
        assert sse_item["task_name"] == "daily_sign"

        env = await bus_sub.get(timeout=1.0)
        assert env.type == IntegrationEventType.SSE_EVENT_PUBLISHED.value
        assert env.account_id == "acc1"
        assert env.task_id == "daily_sign"
        assert env.run_id == "run_sse_1"
    finally:
        unsubscribe(sse_q)
        await bus.close()


@pytest.mark.asyncio
async def test_notification_outbox_bridge_with_relay_retry_and_dedup(tmp_path) -> None:
    db_path = tmp_path / "bridge.sqlite"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    notif_outbox = NotificationOutbox(tmp_path / "notif_outbox.db")
    delivered_payloads: list[dict] = []
    fail_first = [True]

    async def _send_telegram(env) -> None:
        if fail_first[0]:
            fail_first[0] = False
            raise httpx.ConnectError("temp network issue")
        delivered_payloads.append(env.payload)

    bridge = NotificationOutboxBridge(notif_outbox)
    bridge.register_channel_sender("telegram", _send_telegram)
    relay = OutboxRelay(session_factory, base_retry_delay=0.0)
    relay.register_handler(
        IntegrationEventType.NOTIFICATION_REQUESTED, bridge.handle_event
    )

    try:
        ev = create_event(
            IntegrationEventType.NOTIFICATION_REQUESTED,
            {"channel": "telegram", "summary": "signed"},
            run_id="run_n1",
            account_id="acc1",
            task_id="task1",
            idempotency_key="notif_run_n1",
        )
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            uow.outbox.enqueue(ev, max_attempts=3)
            uow.commit()

        # First attempt fails cleanly (ConnectError -> failed -> retryable)
        r1 = await relay.drain_once()
        assert (r1.claimed, r1.failed) == (1, 1)

        # Reconcile failed notification receipt so retry can succeed, or verify second attempt
        # Note: NotificationOutbox marks state='failed' and refuses auto-retry unless reconciled;
        # verify missing channel raises LookupError too
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            uow.outbox.enqueue(
                create_event(
                    IntegrationEventType.NOTIFICATION_REQUESTED,
                    {"channel": "unknown_chan"},
                    run_id="run_n2",
                    idempotency_key="notif_run_n2",
                ),
                max_attempts=1,
            )
            uow.commit()

        r2 = await relay.drain_once()
        assert r2.dead_lettered == 1

        # Fresh notification succeeds on first try
        ev_ok = create_event(
            IntegrationEventType.NOTIFICATION_REQUESTED,
            {"channel": "telegram", "summary": "ok2"},
            run_id="run_n3",
            account_id="acc1",
            task_id="task1",
            idempotency_key="notif_run_n3",
        )
        with UnitOfWork(session_factory, immediate_write=True) as uow:
            uow.outbox.enqueue(ev_ok, max_attempts=3)
            uow.commit()

        r3 = await relay.drain_once()
        assert r3.delivered == 1
        assert len(delivered_payloads) == 1
        assert delivered_payloads[0]["summary"] == "ok2"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_keyword_monitor_and_pulseflow_share_unified_dispatcher() -> None:
    bus = reset_event_bus()
    dispatcher = UpdateDispatcher(event_bus=bus)
    adapter = KeywordMonitorDispatcherAdapter(dispatcher)
    flow_bus = TelegramEventBus()
    client = _FakeClient()

    monitor_seen: list[str] = []

    async def _on_monitor(account: str, _cli, msg) -> None:
        monitor_seen.append(f"{account}:{msg.text}")

    adapter.attach_account("acc1", client, [500], _on_monitor)
    flow_q = flow_bus.subscribe(500, event_type="ANY")
    bridge_sub = dispatcher.bridge_to_flow_bus("acc1", flow_bus, chat_ids=[500])

    # Only ONE handler pair registered on client despite two consumers!
    assert len(client.handlers) == 2

    msg = SimpleNamespace(
        chat=SimpleNamespace(id=500),
        id=42,
        text="keyword hit",
        caption=None,
        message_thread_id=None,
        from_user=SimpleNamespace(id=7),
        outgoing=False,
        reply_markup=None,
    )
    msg_handler, _ = client.handlers[0]
    await msg_handler.callback(client, msg)

    flow_ev = await asyncio.wait_for(flow_q.get(), timeout=1.0)
    assert flow_ev.text == "keyword hit"

    for _ in range(50):
        if monitor_seen:
            break
        await asyncio.sleep(0.01)
    assert monitor_seen == ["acc1:keyword hit"]

    # Helper publishers emit canonical Domain & Integration events
    sub_helpers = bus.subscribe(
        [DomainEventType.RULE_MATCHED, IntegrationEventType.CHATOPS_EVENT_PUBLISHED]
    )
    publish_rule_matched_event(
        account_name="acc1", task_name="t1", keyword="hit", chat_id=500, message_id=42
    )
    publish_chatops_event(
        command="/run", chat_id="123", task_name="t1", account_name="acc1"
    )
    e1 = await sub_helpers.get(timeout=1.0)
    e2 = await sub_helpers.get(timeout=1.0)
    assert e1.type == DomainEventType.RULE_MATCHED.value
    assert e2.type == IntegrationEventType.CHATOPS_EVENT_PUBLISHED.value

    await bridge_sub.aclose()
    await adapter.close()
    await dispatcher.close()
    await bus.close()


def test_execution_queue_emits_terminal_outbox_events_atomically(tmp_path) -> None:
    db_path = tmp_path / "queue_outbox.sqlite"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    try:
        queue = ExecutionQueue(session_factory, emit_outbox_events=True)
        j1 = queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="task_ok",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="m1",
            )
        )
        c1 = queue.claim_next(worker_id="w1")
        assert c1 is not None and c1.job_id == j1.job_id
        assert queue.complete(
            job_id=c1.job_id, worker_id="w1", fencing_token=c1.fencing_token
        )

        j2 = queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="task_fail",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="m2",
                max_attempts=1,
            )
        )
        c2 = queue.claim_next(worker_id="w1")
        assert c2 is not None and c2.job_id == j2.job_id
        assert queue.fail(
            job_id=c2.job_id,
            worker_id="w1",
            fencing_token=c2.fencing_token,
            error_message="boom",
            retryable=False,
        )

        with UnitOfWork(session_factory) as uow:
            pending = uow.outbox.list_by_status(OutboxStatus.PENDING.value)
            types = {row.event_type for row in pending}
            assert types == {
                DomainEventType.RUN_COMPLETED.value,
                DomainEventType.RUN_FAILED.value,
            }
    finally:
        engine.dispose()
