from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    QueueCapacityExceededError,
    UnitOfWork,
)
from backend.models.execution import ExecutionQueueItemModel, SchedulePlanModel


@pytest.fixture
def queue_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'queue.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_queue_and_plan_models_compile_for_postgresql():
    pg = postgresql.dialect()
    for model in (ExecutionQueueItemModel, SchedulePlanModel):
        ddl = str(CreateTable(model.__table__).compile(dialect=pg))
        assert model.__tablename__ in ddl


def test_queue_priority_delay_dedup_capacity_fairness_and_fencing(
    queue_session_factory,
):
    t0 = 1_800_000_000.0
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        # Enqueue with idempotency dedup
        r1, c1 = uow.queue.enqueue(
            job_id="j1",
            account_name="acc_a",
            task_name="t1",
            trigger_source="scheduled",
            idempotency_key="idem_1",
            priority=1,
            available_at=t0,
            max_queue_depth=4,
        )
        r1_dup, c1_dup = uow.queue.enqueue(
            job_id="j1_dup",
            account_name="acc_a",
            task_name="t1",
            trigger_source="scheduled",
            idempotency_key="idem_1",
            priority=1,
            available_at=t0,
            max_queue_depth=4,
        )
        assert c1 is True
        assert c1_dup is False
        assert r1_dup.job_id == r1.job_id

        # Higher priority manual job + second account + delayed job
        uow.queue.enqueue(
            job_id="j_high",
            account_name="acc_b",
            task_name="manual_t",
            trigger_source="manual",
            idempotency_key="idem_high",
            priority=10,
            available_at=t0,
            max_queue_depth=4,
        )
        uow.queue.enqueue(
            job_id="j_a2",
            account_name="acc_a",
            task_name="t2",
            trigger_source="scheduled",
            idempotency_key="idem_a2",
            priority=1,
            available_at=t0,
            max_queue_depth=4,
        )
        uow.queue.enqueue(
            job_id="j_delayed",
            account_name="acc_c",
            task_name="delayed",
            trigger_source="compensation",
            idempotency_key="idem_delayed",
            priority=5,
            available_at=t0 + 60.0,
            expires_at=t0 + 120.0,
            max_queue_depth=4,
        )
        # Capacity cap enforced
        with pytest.raises(QueueCapacityExceededError):
            uow.queue.enqueue(
                job_id="j_over",
                account_name="acc_d",
                task_name="over",
                trigger_source="api",
                idempotency_key="idem_over",
                available_at=t0,
                max_queue_depth=4,
            )
        uow.commit()

    # Claim respects priority first (j_high), then per-account concurrency & fairness
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        c_first = uow.queue.claim_next(
            worker_id="w1", now_ts=t0, lease_ttl_seconds=10.0
        )
        assert c_first is not None and c_first.job_id == "j_high"
        assert c_first.fencing_token == 1

        c_second = uow.queue.claim_next(
            worker_id="w1", now_ts=t0, lease_ttl_seconds=10.0, max_active_per_account=1
        )
        assert c_second is not None and c_second.job_id == "j1"
        assert c_second.fencing_token == 1

        # acc_a already has 1 active job (j1), and j_delayed is not available yet -> None
        c_none = uow.queue.claim_next(
            worker_id="w2", now_ts=t0, lease_ttl_seconds=10.0, max_active_per_account=1
        )
        assert c_none is None

        # Heartbeat succeeds with matching (worker_id, fencing_token) and fails with wrong token
        assert uow.queue.mark_running(
            job_id="j1", worker_id="w1", fencing_token=1, now_ts=t0 + 1.0
        )
        assert uow.queue.heartbeat(
            job_id="j1",
            worker_id="w1",
            fencing_token=1,
            now_ts=t0 + 2.0,
            lease_ttl_seconds=10.0,
        )
        assert (
            uow.queue.heartbeat(
                job_id="j1",
                worker_id="w1",
                fencing_token=99,
                now_ts=t0 + 2.0,
                lease_ttl_seconds=10.0,
            )
            is False
        )
        uow.commit()

    # Simulate w1 lease expiry -> reclaim bumps fencing_token; w2 claims; stale w1 cannot complete!
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        requeued, failed = uow.queue.reclaim_expired_leases(now_ts=t0 + 20.0)
        assert requeued == 2
        assert failed == 0

        # Stale worker w1 with old fencing_token=1 is strictly fenced out!
        assert (
            uow.queue.complete_job(job_id="j1", worker_id="w1", fencing_token=1)
            is False
        )
        assert (
            uow.queue.fail_job(
                job_id="j1",
                worker_id="w1",
                fencing_token=1,
                error_message="stale",
            )
            is False
        )

        # w2 claims j_high and completes with new fencing_token
        c_w2 = uow.queue.claim_next(
            worker_id="w2", now_ts=t0 + 21.0, lease_ttl_seconds=10.0
        )
        assert c_w2 is not None and c_w2.job_id == "j_high"
        assert c_w2.fencing_token > 1
        assert uow.queue.complete_job(
            job_id=c_w2.job_id, worker_id="w2", fencing_token=c_w2.fencing_token
        )
        uow.commit()

    # Expiry & cancellation & metrics
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        expired = uow.queue.expire_overdue(now_ts=t0 + 130.0)
        assert expired == 1
        assert uow.queue.cancel_job("j_a2", reason="user_stop") is True
        snap = uow.queue.metrics_snapshot(now_ts=t0 + 130.0)
        assert snap["succeeded"] == 1
        assert snap["expired"] == 1
        assert snap["cancelled"] == 1
        assert snap["queued"] == 1
        uow.commit()


def test_schedule_plan_repository_crud(queue_session_factory):
    t0 = 1_800_000_000.0
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        p = uow.schedule_plans.save_plan(
            plan_key="acc1::daily::2026-12-07",
            account_name="acc1",
            task_name="daily",
            local_date="2026-12-07",
            timezone_name="Asia/Shanghai",
            config_revision="rev1",
            schedule_kind="random_window",
            planned_run_at=t0 + 10.0,
            window_start_at=t0,
            window_end_at=t0 + 60.0,
        )
        assert p.status == "planned"
        assert len(uow.schedule_plans.list_due_plans(now_ts=t0 + 5.0)) == 0
        assert len(uow.schedule_plans.list_due_plans(now_ts=t0 + 15.0)) == 1
        assert uow.schedule_plans.mark_dispatched("acc1::daily::2026-12-07", "job_1")
        assert uow.schedule_plans.mark_status("acc1::daily::2026-12-07", "completed")
        row = uow.schedule_plans.get_by_plan_key("acc1::daily::2026-12-07")
        assert row is not None
        assert row.dispatched_job_id == "job_1"
        assert row.status == "completed"
        uow.commit()


def test_expire_overdue_and_reclaim_expired_leases_sync_flow_run_status(
    queue_session_factory,
):
    from tg_signer.core.flow_durable import ExecutionStatus, build_execution_snapshot

    t0 = 1_800_000_000.0
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        # 1. Overdue job linked to a QUEUED FlowRunModel -> expires to TIMED_OUT
        s_exp = build_execution_snapshot(
            run_id="run_exp_1",
            account_name="acc1",
            task_name="t_exp",
            config_revision="r1",
            graph_definition={"entry": "n1"},
        )
        uow.executions.create_run(s_exp, initial_status=ExecutionStatus.QUEUED)
        uow.queue.enqueue(
            job_id="j_exp",
            run_id="run_exp_1",
            account_name="acc1",
            task_name="t_exp",
            trigger_source="scheduled",
            idempotency_key="idem_exp",
            available_at=t0 + 2.0,
            expires_at=t0 + 5.0,
        )

        # 2. Lease expired with remaining attempts -> requeued & FlowRunModel RUNNING -> RETRYING
        s_req = build_execution_snapshot(
            run_id="run_req_1",
            account_name="acc2",
            task_name="t_req",
            config_revision="r1",
            graph_definition={"entry": "n1"},
        )
        uow.executions.create_run(s_req, initial_status=ExecutionStatus.RUNNING)
        uow.queue.enqueue(
            job_id="j_req",
            run_id="run_req_1",
            account_name="acc2",
            task_name="t_req",
            trigger_source="scheduled",
            idempotency_key="idem_req",
            available_at=t0,
            max_attempts=3,
        )
        c_req = uow.queue.claim_next(worker_id="w1", now_ts=t0, lease_ttl_seconds=5.0)
        assert c_req is not None

        # 3. Lease expired with exhausted attempts -> FAILED & FlowRunModel -> FAILED
        s_fail = build_execution_snapshot(
            run_id="run_fail_1",
            account_name="acc3",
            task_name="t_fail",
            config_revision="r1",
            graph_definition={"entry": "n1"},
        )
        uow.executions.create_run(s_fail, initial_status=ExecutionStatus.RUNNING)
        uow.queue.enqueue(
            job_id="j_fail",
            run_id="run_fail_1",
            account_name="acc3",
            task_name="t_fail",
            trigger_source="scheduled",
            idempotency_key="idem_fail",
            available_at=t0,
            max_attempts=1,
        )
        c_fail = uow.queue.claim_next(worker_id="w2", now_ts=t0, lease_ttl_seconds=5.0)
        assert c_fail is not None
        uow.commit()

    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        assert uow.queue.expire_overdue(now_ts=t0 + 10.0) == 1
        requeued, failed = uow.queue.reclaim_expired_leases(now_ts=t0 + 10.0)
        assert requeued == 1
        assert failed == 1
        uow.commit()

    with UnitOfWork(queue_session_factory) as uow:
        r_exp = uow.executions.get_by_run_id("run_exp_1")
        assert r_exp is not None
        assert r_exp.execution_status == ExecutionStatus.TIMED_OUT.value
        assert r_exp.failure_code == "queue_job_expired"

        r_req = uow.executions.get_by_run_id("run_req_1")
        assert r_req is not None
        assert r_req.execution_status == ExecutionStatus.RETRYING.value

        r_fail = uow.executions.get_by_run_id("run_fail_1")
        assert r_fail is not None
        assert r_fail.execution_status == ExecutionStatus.FAILED.value
        assert r_fail.failure_code == "worker_lease_expired"


def test_claim_next_does_not_starve_idle_account_when_noisy_account_has_100_jobs(
    queue_session_factory,
):
    t0 = 1_800_000_000.0
    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        # Account A floods 100 high-priority jobs
        for i in range(100):
            uow.queue.enqueue(
                job_id=f"j_a_{i}",
                account_name="acc_a",
                task_name=f"t_{i}",
                trigger_source="scheduled",
                idempotency_key=f"idem_a_{i}",
                priority=10,
                available_at=t0,
            )
        # Account B has 1 lower-priority job
        uow.queue.enqueue(
            job_id="j_b_0",
            account_name="acc_b",
            task_name="t_b",
            trigger_source="scheduled",
            idempotency_key="idem_b_0",
            priority=1,
            available_at=t0,
        )
        uow.commit()

    with UnitOfWork(queue_session_factory, immediate_write=True) as uow:
        first = uow.queue.claim_next(
            worker_id="w1", now_ts=t0, max_active_per_account=1
        )
        assert first is not None and first.account_name == "acc_a"

        # Despite 99 remaining high-priority jobs for acc_a, idle acc_b MUST be claimed!
        second = uow.queue.claim_next(
            worker_id="w2", now_ts=t0, max_active_per_account=1
        )
        assert second is not None
        assert second.account_name == "acc_b"
        assert second.job_id == "j_b_0"
        uow.commit()


def test_uow_exit_resets_queue_schedule_plans_and_operation_intents(
    queue_session_factory,
):
    uow = UnitOfWork(queue_session_factory)
    with uow:
        q1 = uow.queue
        p1 = uow.schedule_plans
        o1 = uow.operation_intents
    assert uow._queue is None
    assert uow._schedule_plans is None
    assert uow._operation_intents is None
    with uow:
        assert uow.queue is not q1
        assert uow.schedule_plans is not p1
        assert uow.operation_intents is not o1
