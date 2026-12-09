from __future__ import annotations

import random
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.queue import ExecutionQueue, TriggerRequest, TriggerSource
from backend.scheduler import instance_lock
from backend.scheduler.coordinator import (
    LocalFileSchedulerCoordinator,
    PostgresAdvisoryCoordinatorBoundary,
    SchedulerRole,
)
from backend.scheduler.schedule_planner import (
    PersistentSchedulePlanner,
    ScheduleSpec,
    compute_window_bounds_utc,
)
from backend.scheduler.trigger_idempotency import build_trigger_idempotency_key


@pytest.fixture
def planner_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'planner.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_trigger_idempotency_key_never_blocks_legitimate_manual_runs(
    planner_session_factory,
):
    queue = ExecutionQueue(planner_session_factory)

    # Scheduled run for today deduplicates repeat schedules
    sched_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.SCHEDULED,
        account_name="acc1",
        task_name="daily",
        local_date="2026-12-07",
        config_revision="rev1",
    )
    a1 = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key=sched_key,
        )
    )
    a2 = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key=sched_key,
        )
    )
    assert a1.created is True
    assert a2.created is False

    # Two distinct manual runs on the SAME day MUST both be admitted!
    m1_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.MANUAL,
        account_name="acc1",
        task_name="daily",
        local_date="2026-12-07",
    )
    m2_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.MANUAL,
        account_name="acc1",
        task_name="daily",
        local_date="2026-12-07",
    )
    assert m1_key != m2_key
    m1 = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key=m1_key,
        )
    )
    m2 = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key=m2_key,
        )
    )
    assert m1.created is True
    assert m2.created is True

    # Retry and compensation keys are distinct from scheduled and manual keys
    comp_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.COMPENSATION,
        account_name="acc1",
        task_name="daily",
        local_date="2026-12-07",
    )
    retry_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.SCHEDULED,
        account_name="acc1",
        task_name="daily",
        origin_run_id="run_99",
        retry_attempt=2,
    )
    kw_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.KEYWORD,
        account_name="acc1",
        task_name="daily",
        event_id="msg_100",
    )
    assert len({sched_key, m1_key, comp_key, retry_key, kw_key}) == 5


def test_random_window_persists_across_restarts_and_handles_midnight_dst_config_tz(
    planner_session_factory,
):
    now_utc = datetime(2026, 12, 7, 1, 0, 0, tzinfo=timezone.utc)
    spec = ScheduleSpec(
        account_name="acc1",
        task_name="morning_rand",
        schedule_kind="random_window",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev1",
        window_start_hhmm="09:00",
        window_end_hhmm="10:00",
    )

    # First startup chooses and persists planned_run_at
    planner_1 = PersistentSchedulePlanner(planner_session_factory, rng=random.Random(1))
    p1 = planner_1.ensure_plan(spec, now_utc=now_utc)
    assert p1 is not None
    assert p1.reused_existing is False

    # Process restart with DIFFERENT RNG seed MUST reuse exact persisted planned_run_at!
    planner_2 = PersistentSchedulePlanner(
        planner_session_factory, rng=random.Random(999)
    )
    p2 = planner_2.ensure_plan(spec, now_utc=now_utc)
    assert p2 is not None
    assert p2.reused_existing is True
    assert p2.planned_run_at == p1.planned_run_at

    # Config revision change supersedes and recalculates
    spec_rev2 = ScheduleSpec(
        account_name="acc1",
        task_name="morning_rand",
        schedule_kind="random_window",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev2",
        window_start_hhmm="09:00",
        window_end_hhmm="10:00",
    )
    p3 = planner_2.ensure_plan(spec_rev2, now_utc=now_utc)
    assert p3 is not None
    assert p3.reused_existing is False
    assert p3.config_revision == "rev2"

    # Timezone change supersedes and recalculates
    spec_tz = ScheduleSpec(
        account_name="acc1",
        task_name="morning_rand",
        schedule_kind="random_window",
        timezone_name="America/New_York",
        config_revision="rev2",
        window_start_hhmm="09:00",
        window_end_hhmm="10:00",
    )
    p4 = planner_2.ensure_plan(spec_tz, now_utc=now_utc)
    assert p4 is not None
    assert p4.reused_existing is False
    assert p4.timezone_name == "America/New_York"

    # Midnight-spanning window (23:50 -> 00:30 next day) = 40 minutes
    m_start, m_end = compute_window_bounds_utc(
        local_date="2026-12-07",
        timezone_name="Asia/Hong_Kong",
        start_hhmm="23:50",
        end_hhmm="00:30",
    )
    assert (m_end - m_start) == pytest.approx(40 * 60.0)

    # DST spring-forward in America/New_York (2026-03-08 01:30 -> 03:30 is only 1 hour elapsed)
    dst_start, dst_end = compute_window_bounds_utc(
        local_date="2026-03-08",
        timezone_name="America/New_York",
        start_hhmm="01:30",
        end_hhmm="03:30",
    )
    assert (dst_end - dst_start) == pytest.approx(3600.0)


def test_offline_compensation_terminal_skip_disabled_recovery_and_wildcard_expansion(
    planner_session_factory,
):
    planner = PersistentSchedulePlanner(planner_session_factory, rng=random.Random(7))
    queue = ExecutionQueue(planner_session_factory)
    now_utc = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)

    # Wildcard expansion skips disabled account and deduplicates repeated account names
    template = ScheduleSpec(
        account_name="*",
        task_name="wildcard_daily",
        schedule_kind="fixed",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev1",
        fixed_hhmm="08:30",
    )
    expanded = planner.expand_wildcard_specs(
        template,
        ["acc_a", "acc_b", "acc_a", "acc_disabled"],
        disabled_accounts=["acc_disabled"],
    )
    assert [s.account_name for s in expanded] == ["acc_a", "acc_b", "acc_disabled"]

    plans = [planner.ensure_plan(s, now_utc=now_utc) for s in expanded]
    assert plans[0] is not None
    assert plans[1] is not None
    assert plans[2] is None  # disabled account produces no plan

    # Already terminal today skips scheduling
    assert (
        planner.ensure_plan(expanded[0], now_utc=now_utc, terminal_today=True) is None
    )

    # Offline compensation: dispatch at planned_run_at + 300s tags TriggerSource.COMPENSATION
    plan_b = plans[1]
    dispatched = planner.dispatch_due_plans(
        queue, now_ts=plan_b.planned_run_at + 300.0, compensation_grace_seconds=60.0
    )
    assert len(dispatched) == 1
    claimed = queue.claim_next("w_comp")
    assert claimed is not None
    assert claimed.account_name == "acc_b"
    assert claimed.trigger_source == TriggerSource.COMPENSATION

    # Re-enabling disabled account allows admission
    reenabled = ScheduleSpec(
        account_name="acc_disabled",
        task_name="wildcard_daily",
        schedule_kind="fixed",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev1",
        fixed_hhmm="08:30",
        account_enabled=True,
    )
    assert planner.ensure_plan(reenabled, now_utc=now_utc) is not None


def test_disabling_task_or_account_skips_persisted_plan_so_dispatch_ignores_it(
    planner_session_factory,
):
    from backend.infrastructure.persistence import UnitOfWork

    planner = PersistentSchedulePlanner(planner_session_factory, rng=random.Random(3))
    queue = ExecutionQueue(planner_session_factory)
    now_utc = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)

    active_spec = ScheduleSpec(
        account_name="acc_disable_me",
        task_name="daily",
        schedule_kind="fixed",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev1",
        fixed_hhmm="08:00",
        enabled=True,
        account_enabled=True,
    )
    plan = planner.ensure_plan(active_spec, now_utc=now_utc)
    assert plan is not None
    assert plan.status == "planned"

    # Disable account later: existing persisted plan must transition to skipped
    disabled_spec = ScheduleSpec(
        account_name="acc_disable_me",
        task_name="daily",
        schedule_kind="fixed",
        timezone_name="Asia/Hong_Kong",
        config_revision="rev1",
        fixed_hhmm="08:00",
        enabled=True,
        account_enabled=False,
    )
    assert planner.ensure_plan(disabled_spec, now_utc=now_utc) is None

    with UnitOfWork(planner_session_factory) as uow:
        row = uow.schedule_plans.get_by_plan_key(plan.plan_key)
        assert row is not None
        assert row.status == "skipped"

    # dispatch_due_plans must NOT dispatch the skipped plan
    assert planner.dispatch_due_plans(queue, now_ts=plan.planned_run_at + 10.0) == []


def test_repeated_plan_dispatch_after_crash_is_idempotent(planner_session_factory):
    """admit 与 mark_dispatched 之间崩溃后重派同一计划不得产生第二个活动 job。"""
    from backend.infrastructure.persistence import UnitOfWork

    planner = PersistentSchedulePlanner(planner_session_factory, rng=random.Random(11))
    queue = ExecutionQueue(planner_session_factory)
    now_utc = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
    spec = ScheduleSpec(
        account_name="acc_idem",
        task_name="daily_idem",
        schedule_kind="fixed",
        timezone_name="UTC",
        config_revision="rev1",
        fixed_hhmm="08:00",
    )
    plan = planner.ensure_plan(spec, now_utc=now_utc)
    assert plan is not None

    first = planner.dispatch_due_plans(queue, now_ts=plan.planned_run_at + 5.0)
    assert len(first) == 1

    # 模拟标记 dispatched 前崩溃：计划仍为 planned，下一次同步会再次扫描到它。
    with UnitOfWork(planner_session_factory, immediate_write=True) as uow:
        uow.schedule_plans.mark_status(plan.plan_key, "planned")
        uow.commit()

    # 超过补偿阈值后重派：即使 trigger_source 变为 compensation，也应命中同一幂等键。
    second = planner.dispatch_due_plans(
        queue,
        now_ts=plan.planned_run_at + 300.0,
        compensation_grace_seconds=60.0,
    )

    assert second[0].job_id == first[0].job_id
    with UnitOfWork(planner_session_factory) as uow:
        assert uow.queue.count_active() == 1


def test_leader_coordinator_wraps_instance_lock_and_reserves_pg_boundary(monkeypatch):
    coord = LocalFileSchedulerCoordinator()
    held_state = {"held": False}

    monkeypatch.setattr(
        instance_lock,
        "try_acquire_scheduler_lock",
        lambda: held_state.__setitem__("held", True) or True,
    )
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: held_state["held"])
    monkeypatch.setattr(
        instance_lock,
        "release_scheduler_lock",
        lambda: held_state.__setitem__("held", False),
    )
    monkeypatch.setenv("APP_SCHEDULER_LOCK", "1")

    assert coord.is_leader() is False
    assert coord.health().role == SchedulerRole.STANDBY

    assert coord.acquire_leadership() is True
    assert coord.is_leader() is True
    assert coord.health().role == SchedulerRole.LEADER

    monkeypatch.setenv("APP_SCHEDULER_LOCK", "0")
    assert coord.health().role == SchedulerRole.DISABLED

    coord.release_leadership()
    assert coord.is_leader() is False

    # PostgreSQL boundary is explicitly reserved without implementing distributed consensus
    pg_coord = PostgresAdvisoryCoordinatorBoundary()
    assert pg_coord.is_leader() is False
    assert pg_coord.health().role == SchedulerRole.STANDBY
    with pytest.raises(NotImplementedError):
        pg_coord.acquire_leadership()
    with pytest.raises(NotImplementedError):
        pg_coord.release_leadership()
