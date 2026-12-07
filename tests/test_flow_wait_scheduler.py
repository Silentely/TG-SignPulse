from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import DurableWaitScheduler, UnitOfWork
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    DurableCheckpoint,
    ExecutionStatus,
    WaitKind,
    build_execution_snapshot,
)
from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
from tg_signer.core.flow_wait_scheduler import (
    WaitSuspendSignal,
    build_wait_condition,
    filter_events_for_wait_condition,
    matches_wait_boundary,
    restore_wait_boundary_to_context,
    should_release_for_wait,
    subscribe_with_wait_boundary,
)


@pytest.fixture
def wait_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'waits.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_wait_kind_classification_and_lock_release_policy():
    now = 1_700_000_000.0
    short_wait = build_wait_condition(
        WaitKind.SHORT_INTERACTIVE, wait_seconds=5.0, now_ts=now
    )
    long_timer = build_wait_condition(
        WaitKind.LONG_TIMER, wait_seconds=120.0, now_ts=now
    )
    short_flood = build_wait_condition(
        WaitKind.FLOOD_WAIT, wait_seconds=3.0, now_ts=now
    )
    long_flood = build_wait_condition(
        WaitKind.FLOOD_WAIT, wait_seconds=45.0, now_ts=now
    )
    long_retry = build_wait_condition(
        WaitKind.RETRY_BACKOFF, wait_seconds=30.0, now_ts=now
    )
    long_msg_wait = build_wait_condition(
        WaitKind.TELEGRAM_MESSAGE,
        wait_seconds=60.0,
        now_ts=now,
        chat_id=1001,
        message_thread_id=7,
        min_message_id=50,
        event_types=("edited_message",),
    )

    assert should_release_for_wait(short_wait) is False
    assert should_release_for_wait(long_timer) is True
    assert should_release_for_wait(short_flood) is False
    assert should_release_for_wait(long_flood) is True
    assert should_release_for_wait(long_retry) is True
    assert should_release_for_wait(long_msg_wait) is True
    assert long_msg_wait.event_types == ("edited_message",)


@pytest.mark.asyncio
async def test_long_wait_releases_account_lock_and_claims_once_on_deadline(
    wait_session_factory,
):
    scheduler = DurableWaitScheduler(wait_session_factory)
    account_lock = asyncio.Lock()
    now = time.time()

    snap = build_execution_snapshot(
        run_id="run_long_timer",
        account_name="acc_a",
        task_name="task_timer",
        config_revision="rev1",
        graph_definition={"entry": "delay_1"},
    )
    with UnitOfWork(wait_session_factory, immediate_write=True) as uow:
        uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
        uow.commit()

    wc = build_wait_condition(
        WaitKind.LONG_TIMER,
        wait_seconds=60.0,
        now_ts=now,
        chat_id=12345,
        message_thread_id=9,
        min_message_id=100,
    )
    cp = DurableCheckpoint(
        run_id="run_long_timer",
        step_index=1,
        current_node_id="delay_1",
        next_node_id="step_after_delay",
        completed_node_ids=["delay_1"],
        recoverable=True,
    )

    # Worker 1 holds account_lock, hits long wait, persists checkpoint, and releases lock
    with pytest.raises(WaitSuspendSignal):
        async with account_lock:
            assert scheduler.suspend_run_for_wait(
                run_id="run_long_timer",
                expected_version=1,
                checkpoint=cp,
                wait_condition=wc,
            )
            raise WaitSuspendSignal(
                run_id="run_long_timer", checkpoint=cp, wait_condition=wc
            )

    # Another task for the SAME account can immediately acquire the account lock!
    assert account_lock.locked() is False
    async with account_lock:
        assert account_lock.locked() is True

    # Before deadline: nothing is due
    assert scheduler.claim_due_waits(now_ts=now + 30.0) == []

    # At deadline: two concurrent claimers race; only one succeeds via CAS
    first_claim = scheduler.claim_due_waits(now_ts=now + 61.0)
    second_claim = scheduler.claim_due_waits(now_ts=now + 61.0)
    assert [c.run_id for c in first_claim] == ["run_long_timer"]
    assert first_claim[0].state_version == 3
    assert second_claim == []

    # Restore boundaries into fresh context
    ctx = ScopedFlowContext()
    restore_wait_boundary_to_context(ctx, first_claim[0].wait_condition)
    assert ctx.system["chat_id"] == 12345
    assert ctx.system["message_thread_id"] == 9
    assert ctx.system["watermark_message_id"] == 100


@pytest.mark.asyncio
async def test_wait_boundary_preserves_fast_reply_and_prevents_cross_topic_leak():
    bus = TelegramEventBus(buffer_size=20)
    t0 = time.time()

    # Fast reply arrives BEFORE the resumed node subscribes, plus noise from
    # another topic, an older message id, and an unwanted event type.
    old_msg = TelegramMessageEvent(
        event_id="",
        chat_id=777,
        message_thread_id=42,
        message_id=9,
        sender_id=10,
        event_type="new_message",
        text="old message before watermark",
        occurred_at=t0 - 1.0,
    )
    other_topic_msg = TelegramMessageEvent(
        event_id="",
        chat_id=777,
        message_thread_id=99,
        message_id=11,
        sender_id=10,
        event_type="new_message",
        text="wrong topic",
        occurred_at=t0 + 0.1,
    )
    fast_reply_new = TelegramMessageEvent(
        event_id="",
        chat_id=777,
        message_thread_id=42,
        message_id=12,
        sender_id=10,
        event_type="new_message",
        text="fast reply arrived in 5ms",
        occurred_at=t0 + 0.005,
    )
    fast_reply_edit = TelegramMessageEvent(
        event_id="",
        chat_id=777,
        message_thread_id=42,
        message_id=12,
        sender_id=10,
        event_type="edited_message",
        text="edited final status",
        occurred_at=t0 + 0.2,
    )

    for ev in (old_msg, other_topic_msg, fast_reply_new, fast_reply_edit):
        await bus.publish(ev)

    wc_edit_only = build_wait_condition(
        WaitKind.TELEGRAM_MESSAGE,
        wait_seconds=30.0,
        now_ts=t0,
        chat_id=777,
        message_thread_id=42,
        min_message_id=10,
        since_timestamp=t0,
        event_types=("edited_message",),
    )

    queue = subscribe_with_wait_boundary(bus, wc_edit_only)
    replayed = []
    while not queue.empty():
        replayed.append(queue.get_nowait())

    matched = filter_events_for_wait_condition(replayed, wc_edit_only)
    assert len(matched) == 1
    assert matched[0].text == "edited final status"
    assert matched[0].message_thread_id == 42
    assert matched[0].event_type == "edited_message"
    bus.unsubscribe(chat_id=777, message_thread_id=42, queue=queue)

    # Explicit boundary mismatch checks
    wrong_chat = TelegramMessageEvent(
        event_id="",
        chat_id=888,
        message_thread_id=42,
        message_id=20,
        sender_id=10,
        event_type="edited_message",
        text="other chat",
        occurred_at=t0 + 1.0,
    )
    assert matches_wait_boundary(wrong_chat, wc_edit_only) is False
    assert matches_wait_boundary(other_topic_msg, wc_edit_only) is False
    assert matches_wait_boundary(old_msg, wc_edit_only) is False
    assert matches_wait_boundary(fast_reply_new, wc_edit_only) is False

    # Missing chat_id on subscribe must raise ValueError
    wc_no_chat = build_wait_condition(WaitKind.LONG_TIMER, wait_seconds=30.0, now_ts=t0)
    with pytest.raises(ValueError, match="chat_id is required"):
        subscribe_with_wait_boundary(bus, wc_no_chat)

    # Multi-event subscription uses ANY
    wc_any = build_wait_condition(
        WaitKind.TELEGRAM_MESSAGE,
        wait_seconds=30.0,
        now_ts=t0,
        chat_id=777,
        message_thread_id=42,
        min_message_id=10,
        since_timestamp=t0,
    )
    q_any = subscribe_with_wait_boundary(bus, wc_any)
    bus.unsubscribe(chat_id=777, message_thread_id=42, queue=q_any)
