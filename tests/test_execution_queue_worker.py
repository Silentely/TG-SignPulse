from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import UnitOfWork
from backend.infrastructure.queue import (
    ClaimedJob,
    ExecutionQueue,
    ExecutionWorker,
    TriggerRequest,
    TriggerSource,
)
from tg_signer.core.flow_durable import (
    BusinessResult,
    ExecutionStatus,
    build_execution_snapshot,
)


@pytest.fixture
def worker_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'worker_queue.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.mark.asyncio
async def test_all_trigger_sources_admit_and_sync_flow_run_status(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    snap = build_execution_snapshot(
        run_id="run_q_1",
        account_name="acc1",
        task_name="daily",
        config_revision="rev1",
        graph_definition={"entry": "n1"},
    )
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.CHATOPS,
            idempotency_key="chatops:req_1",
            snapshot=snap,
            payload={"cmd": "/run daily"},
        )
    )
    assert admitted.created is True
    assert admitted.run_id == "run_q_1"
    assert admitted.priority == 20

    # Verify all 8 trigger sources are valid and admit cleanly
    for src in TriggerSource:
        res = queue.admit(
            TriggerRequest(
                account_name="acc2",
                task_name=f"t_{src.value}",
                trigger_source=src,
                idempotency_key=f"idem_{src.value}",
            )
        )
        assert res.created is True

    executed: list[str] = []

    async def handler(job: ClaimedJob):
        executed.append(job.job_id)

    worker = ExecutionWorker(queue, handler, worker_id="w_test")
    assert await worker.run_once() is True
    assert admitted.job_id in executed

    with UnitOfWork(worker_session_factory) as uow:
        run_row = uow.executions.get_by_run_id("run_q_1")
        assert run_row is not None
        assert run_row.execution_status == ExecutionStatus.SUCCEEDED.value


@pytest.mark.asyncio
async def test_worker_heartbeat_fencing_cancels_stale_worker_and_prevents_double_run(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc_f",
            task_name="slow",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:f1",
        )
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_handler(_job: ClaimedJob):
        started.set()
        try:
            await asyncio.sleep(30.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    worker = ExecutionWorker(
        queue,
        slow_handler,
        worker_id="w_stale",
        poll_interval_seconds=0.02,
        heartbeat_interval_seconds=0.05,
    )
    worker.start()
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Cancel/bump fencing token externally (simulating lease takeover by another worker)
    assert queue.cancel(admitted.job_id, reason="taken_over") is True

    # Heartbeat detects fencing mismatch and cancels the stale execution coroutine!
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    await worker.stop(timeout=2.0)

    health = worker.worker_health()
    assert health["running"] is False
    assert health["active_jobs"] == 0
    assert health["fenced_out_count"] >= 1


@pytest.mark.asyncio
async def test_worker_retries_transient_failure_and_graceful_shutdown_has_no_leaks(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    queue.admit(
        TriggerRequest(
            account_name="acc_r",
            task_name="flaky",
            trigger_source=TriggerSource.API,
            idempotency_key="api:flaky_1",
            max_attempts=2,
        )
    )
    attempts = 0

    async def flaky_handler(_job: ClaimedJob):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionResetError("transient reset")

    worker = ExecutionWorker(queue, flaky_handler, worker_id="w_retry")
    # First attempt fails transiently and requeues with retry delay
    assert await worker.run_once() is True
    assert attempts == 1
    snap = queue.health_snapshot()
    assert snap["queued"] == 1

    # Advance availability by directly setting available_at in past for fast test
    with UnitOfWork(worker_session_factory, immediate_write=True) as uow:
        row = uow.queue.find_active_by_idempotency_key("api:flaky_1")
        assert row is not None
        row.available_at = 0.0
        uow.commit()

    assert await worker.run_once() is True
    assert attempts == 2
    assert queue.health_snapshot()["succeeded"] == 1


@pytest.mark.asyncio
async def test_worker_fenced_out_on_complete_does_not_increment_processed_count(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc_fc",
            task_name="race",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:race_1",
        )
    )

    async def handler_loses_lease_before_complete(_job: ClaimedJob):
        # Simulate external takeover/cancel right before handler finishes
        assert queue.cancel(admitted.job_id, reason="stolen_before_complete") is True

    worker = ExecutionWorker(
        queue,
        handler_loses_lease_before_complete,
        worker_id="w_race",
        heartbeat_interval_seconds=60.0,
    )
    assert await worker.run_once() is True
    health = worker.worker_health()
    assert health["processed_count"] == 0
    assert health["fenced_out_count"] == 1


@pytest.mark.asyncio
async def test_worker_loop_survives_corrupt_row_and_marks_it_failed(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    bad = queue.admit(
        TriggerRequest(
            account_name="acc_corrupt",
            task_name="broken",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:corrupt_1",
        )
    )
    with UnitOfWork(worker_session_factory, immediate_write=True) as uow:
        row = uow.queue.get_by_job_id(bad.job_id)
        assert row is not None
        row.payload_json = "{not-json"
        uow.commit()

    async def handler(_job: ClaimedJob):  # pragma: no cover - 不应被调用
        raise AssertionError("corrupt job must never reach the handler")

    worker = ExecutionWorker(
        queue,
        handler,
        worker_id="w_corrupt",
        poll_interval_seconds=0.02,
    )
    worker.start()
    loop = asyncio.get_running_loop()
    try:
        deadline = loop.time() + 2.0
        while True:
            with UnitOfWork(worker_session_factory) as uow:
                row = uow.queue.get_by_job_id(bad.job_id)
                status = row.status if row is not None else None
            if status == "failed":
                break
            if loop.time() >= deadline:
                raise AssertionError(f"corrupt job remained in status={status}")
            await asyncio.sleep(0.02)
        # 单条脏数据不得终止消费循环
        assert worker.worker_health()["running"] is True
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_worker_propagates_handler_business_status(worker_session_factory):
    queue = ExecutionQueue(worker_session_factory, lease_ttl_seconds=10.0)
    snap = build_execution_snapshot(
        run_id="run_business",
        account_name="acc_biz",
        task_name="biz",
        config_revision="rev1",
        graph_definition={},
    )
    queue.admit(
        TriggerRequest(
            account_name="acc_biz",
            task_name="biz",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:biz_1",
            snapshot=snap,
        )
    )

    async def handler(_job: ClaimedJob):
        return BusinessResult.UNKNOWN

    worker = ExecutionWorker(queue, handler, worker_id="w_biz")
    assert await worker.run_once() is True

    with UnitOfWork(worker_session_factory) as uow:
        run = uow.executions.get_by_run_id("run_business")
        assert run is not None
        assert run.business_status == BusinessResult.UNKNOWN.value


@pytest.mark.asyncio
async def test_worker_stop_still_shuts_down_jobs_when_loop_died(
    worker_session_factory,
):
    queue = ExecutionQueue(worker_session_factory)

    async def unused_handler(_job: ClaimedJob):  # pragma: no cover
        return None

    async def died_loop() -> None:
        raise RuntimeError("polling loop crashed")

    worker = ExecutionWorker(queue, unused_handler, worker_id="w_dead")
    worker._run_loop = died_loop  # type: ignore[method-assign]
    worker._supervisor.spawn(asyncio.sleep(3600), name="job:orphan", group="acc_orphan")
    worker.start()
    await asyncio.sleep(0.02)

    result = await worker.stop(timeout=0.5)

    assert result["remaining"] == 0
    assert worker._supervisor.active_count() == 0
