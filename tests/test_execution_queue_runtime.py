"""持久执行队列生产接线测试（Phase 5 cutover）。"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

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
    JobDeferredError,
    TriggerRequest,
    TriggerSource,
)
from backend.services import execution_queue_runtime
from tg_signer.core.flow_durable import (
    BusinessResult,
    ExecutionStatus,
    build_execution_snapshot,
)


@pytest.fixture
def queue_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'execution_queue_runtime.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture(autouse=True)
def _reset_runtime_singletons():
    execution_queue_runtime.reset_execution_queue_runtime()
    yield
    execution_queue_runtime.reset_execution_queue_runtime()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "rollback", "timeout"])
async def test_online_restore_drains_and_resumes_queue_worker(
    queue_factory, tmp_path, monkeypatch, outcome
):
    from backend.services import backup_restore as restore

    started = asyncio.Event()
    finish_job = asyncio.Event()

    async def handle_job(job):
        started.set()
        await finish_job.wait()
        return BusinessResult.CONFIRMED

    monkeypatch.setattr(execution_queue_runtime, "handle_claimed_job", handle_job)
    worker = execution_queue_runtime.start_execution_worker(
        session_factory=queue_factory
    )
    execution_queue_runtime.enqueue_task_run(
        account_name="acc1",
        task_name="daily",
        trigger_source=TriggerSource.SCHEDULED,
        idempotency_key="restore-test",
    )
    data = tmp_path / "data"
    data.mkdir()
    marker = data / "marker"
    marker.write_text("old", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "marker").write_text("new", encoding="utf-8")

    pause_entered = asyncio.Event()
    paused = []
    real_pause = worker.pause

    async def pause(*, timeout):
        pause_entered.set()
        await real_pause(timeout=0.1 if outcome == "timeout" else timeout)
        paused.append(True)

    monkeypatch.setattr(worker, "pause", pause)

    async def stop_services():
        assert paused and worker.worker_health()["active_jobs"] == 0

    reopened = []

    async def start_services():
        reopened.append(marker.read_text(encoding="utf-8"))
        if outcome == "rollback" and reopened[-1] == "new":
            raise RuntimeError("cannot reopen restored data")

    monkeypatch.setattr(restore, "_stop_restore_services", stop_services)
    monkeypatch.setattr(restore, "_start_restore_services", start_services)

    restoring = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        restoring = asyncio.create_task(restore._activate_staged_restore(data, stage))
        await asyncio.wait_for(pause_entered.wait(), timeout=5)
        assert marker.read_text(encoding="utf-8") == "old"
        if outcome == "timeout":
            with pytest.raises(restore.RestoreConflict, match="执行队列仍有任务"):
                await restoring
            assert worker.worker_health()["active_jobs"] == 1
            assert reopened == []
        else:
            finish_job.set()
            if outcome == "rollback":
                with pytest.raises(RuntimeError, match="cannot reopen restored data"):
                    await restoring
                assert reopened == ["new", "old"]
            else:
                await restoring
                assert reopened == ["new"]

        assert marker.read_text(encoding="utf-8") == (
            "new" if outcome == "success" else "old"
        )
        assert not restore.restore_in_progress()

        started.clear()
        finish_job.set()
        execution_queue_runtime.enqueue_task_run(
            account_name="acc1",
            task_name="next",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="after-restore-test",
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        assert execution_queue_runtime.start_execution_worker() is worker
    finally:
        finish_job.set()
        if restoring is not None and not restoring.done():
            await asyncio.gather(restoring, return_exceptions=True)
        await execution_queue_runtime.stop_execution_worker(timeout=2, drain=True)


@pytest.mark.asyncio
async def test_pause_waits_for_database_thread_after_heartbeat_cancel(
    queue_factory, monkeypatch
):
    queue = ExecutionQueue(queue_factory)
    loop = asyncio.get_running_loop()
    heartbeat_started = asyncio.Event()
    finish_heartbeat = threading.Event()
    real_heartbeat = queue.heartbeat

    def heartbeat(**kwargs):
        loop.call_soon_threadsafe(heartbeat_started.set)
        assert finish_heartbeat.wait(timeout=5)
        return real_heartbeat(**kwargs)

    async def handle_job(job):
        await heartbeat_started.wait()
        return BusinessResult.CONFIRMED

    monkeypatch.setattr(queue, "heartbeat", heartbeat)
    worker = ExecutionWorker(queue, handle_job, heartbeat_interval_seconds=0.02)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="heartbeat-thread-pause",
        )
    )
    worker.start()
    try:
        await asyncio.wait_for(heartbeat_started.wait(), timeout=5)
        job_task = worker._supervisor.get(f"job:{admitted.job_id}")
        if job_task is not None:
            await asyncio.wait_for(asyncio.shield(job_task), timeout=5)
        with pytest.raises(asyncio.TimeoutError):
            await worker.pause(timeout=0.2)
        assert worker.worker_health()["active_jobs"] == 0
        finish_heartbeat.set()
        await worker.pause(timeout=5)
    finally:
        finish_heartbeat.set()
        await worker.stop()


def _fake_service(result=None):
    service = MagicMock()
    service.get_task.return_value = {
        "name": "daily",
        "account_name": "acc1",
        "enabled": True,
        "execution_mode": "fixed",
        "revision": "rev1",
    }
    service.run_task_with_logs = AsyncMock(return_value=result or {"success": True})
    return service


@pytest.mark.asyncio
async def test_scheduler_trigger_enqueues_and_worker_executes_existing_entry(
    monkeypatch, queue_factory
):
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: True
    )
    service = _fake_service()

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc1", "daily")

        # 调度触发只入队，不直接执行
        service.run_task_with_logs.assert_not_awaited()
        queue = execution_queue_runtime.get_execution_queue()
        metrics = queue.health_snapshot()
        assert metrics["queued"] == 1

        worker = ExecutionWorker(
            queue, execution_queue_runtime.handle_claimed_job, worker_id="w_e2e"
        )
        assert await worker.run_once() is True

    service.run_task_with_logs.assert_awaited_once()
    call = service.run_task_with_logs.await_args
    assert call.args == ("acc1", "daily")
    assert call.kwargs["force"] is False
    assert call.kwargs["run_id"].startswith("run_")
    assert queue.health_snapshot()["succeeded"] == 1

    with UnitOfWork(queue_factory) as uow:
        run_row = uow.executions.get_by_run_id(call.kwargs["run_id"])
        assert run_row is not None
        assert run_row.execution_status == ExecutionStatus.SUCCEEDED.value
        assert run_row.business_status == BusinessResult.CONFIRMED.value


@pytest.mark.asyncio
async def test_same_effective_trigger_key_is_deduplicated_before_execution(
    monkeypatch, queue_factory
):
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: True
    )
    service = _fake_service()

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc1", "daily")
        await _job_run_sign_task("acc1", "daily")

    service.run_task_with_logs.assert_not_awaited()
    assert (
        execution_queue_runtime.get_execution_queue().health_snapshot()["queued"] == 1
    )


@pytest.mark.asyncio
async def test_enqueue_failure_falls_back_to_direct_execution(
    monkeypatch, queue_factory
):
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: True
    )
    service = _fake_service()

    def boom(*_args, **_kwargs):
        raise RuntimeError("sqlite locked")

    monkeypatch.setattr(execution_queue_runtime, "enqueue_scheduled_run", boom)

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc1", "daily")

    service.run_task_with_logs.assert_awaited_once_with("acc1", "daily", force=False)


@pytest.mark.asyncio
async def test_queue_disabled_keeps_legacy_direct_execution(monkeypatch):
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: False
    )
    service = _fake_service()

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc1", "daily")

    service.run_task_with_logs.assert_awaited_once_with("acc1", "daily", force=False)


@pytest.mark.asyncio
async def test_worker_drain_requeues_inflight_job_for_next_start(queue_factory):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc_drain",
            task_name="slow",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_drain:slow:2026-12-09:default:rev1",
        )
    )
    started = asyncio.Event()

    async def slow_handler(_job: ClaimedJob):
        started.set()
        await asyncio.sleep(30.0)

    worker = ExecutionWorker(
        queue,
        slow_handler,
        worker_id="w_drain",
        poll_interval_seconds=0.02,
        heartbeat_interval_seconds=60.0,
    )
    worker.start()
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await worker.drain(timeout=0.2)
    assert worker.worker_health()["running"] is False

    with UnitOfWork(queue_factory) as uow:
        row = uow.queue.get_by_job_id(admitted.job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.lease_owner is None

    executed: list[str] = []

    async def fast_handler(job: ClaimedJob):
        executed.append(job.job_id)

    worker_2 = ExecutionWorker(queue, fast_handler, worker_id="w_drain_2")
    try:
        assert await worker_2.run_once() is True
        assert executed == [admitted.job_id]
    finally:
        await worker_2.stop()


@pytest.mark.asyncio
async def test_cancel_as_handler_returns_still_completes_job(queue_factory):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc",
            task_name="daily",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc:daily:returned",
        )
    )

    async def handler(_job):
        asyncio.get_running_loop().call_soon(worker_task.cancel)
        return BusinessResult.CONFIRMED

    worker = ExecutionWorker(queue, handler)
    worker_task = asyncio.create_task(worker.run_once())
    with pytest.raises(asyncio.CancelledError):
        await worker_task
    with UnitOfWork(queue_factory) as uow:
        assert uow.queue.get_by_job_id(admitted.job_id).status == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_cancel_during_complete_does_not_requeue_or_cancel(
    queue_factory, monkeypatch, shutdown
):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc",
            task_name="daily",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc:daily:complete",
        )
    )
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    complete = queue.complete

    def blocking_complete(**kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return complete(**kwargs)

    monkeypatch.setattr(queue, "complete", blocking_complete)
    worker = ExecutionWorker(queue, AsyncMock(return_value=BusinessResult.CONFIRMED))
    task = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        if shutdown:
            await worker.stop()
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with UnitOfWork(queue_factory) as uow:
        assert uow.queue.get_by_job_id(admitted.job_id).status == "succeeded"


@pytest.mark.asyncio
async def test_user_cancel_marks_job_cancelled_without_retry(queue_factory):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc_cancel",
            task_name="manual",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc_cancel:manual:req1",
        )
    )

    async def cancelling_handler(_job: ClaimedJob):
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    worker = ExecutionWorker(
        queue, cancelling_handler, worker_id="w_cancel", heartbeat_interval_seconds=60.0
    )
    with pytest.raises(asyncio.CancelledError):
        await worker.run_once()

    with UnitOfWork(queue_factory) as uow:
        row = uow.queue.get_by_job_id(admitted.job_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.fencing_token == 2
        assert row.lease_owner is None


@pytest.mark.asyncio
async def test_cancel_owned_cancel_and_fail_sync_flow_run_status(queue_factory):
    from tg_signer.core.flow_durable import build_execution_snapshot

    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)

    def _snapshot(run_id: str):
        return build_execution_snapshot(
            run_id=run_id,
            account_name="acc_sync",
            task_name="sync",
            config_revision="rev1",
            graph_definition={"entry": "sign_task"},
        )

    owned = queue.admit(
        TriggerRequest(
            account_name="acc_sync",
            task_name="sync",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc_sync:sync:owned",
            snapshot=_snapshot("run_cancel_owned"),
        )
    )
    claimed = queue.claim_next("w_sync")
    assert claimed is not None and claimed.job_id == owned.job_id
    assert queue.mark_running(
        job_id=claimed.job_id,
        worker_id="w_sync",
        fencing_token=claimed.fencing_token,
    )
    assert queue.cancel_owned(
        job_id=owned.job_id,
        worker_id="w_sync",
        fencing_token=claimed.fencing_token,
        reason="user_stop",
    )

    pending = queue.admit(
        TriggerRequest(
            account_name="acc_sync",
            task_name="sync",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc_sync:sync:pending",
            snapshot=_snapshot("run_cancel_pending"),
        )
    )
    assert queue.cancel(pending.job_id, reason="user_stop")

    failing = queue.admit(
        TriggerRequest(
            account_name="acc_sync",
            task_name="sync",
            trigger_source=TriggerSource.MANUAL,
            idempotency_key="manual:acc_sync:sync:failing",
            snapshot=_snapshot("run_fail_running"),
        )
    )
    claimed_fail = queue.claim_next("w_sync")
    assert claimed_fail is not None and claimed_fail.job_id == failing.job_id
    assert queue.mark_running(
        job_id=claimed_fail.job_id,
        worker_id="w_sync",
        fencing_token=claimed_fail.fencing_token,
    )
    assert queue.fail(
        job_id=claimed_fail.job_id,
        worker_id="w_sync",
        fencing_token=claimed_fail.fencing_token,
        error_message="transient",
        retryable=True,
    )
    assert queue.expire_overdue() >= 0

    with UnitOfWork(queue_factory) as uow:
        owned_run = uow.executions.get_by_run_id("run_cancel_owned")
        assert owned_run is not None
        assert owned_run.execution_status == ExecutionStatus.CANCELLED.value
        pending_run = uow.executions.get_by_run_id("run_cancel_pending")
        assert pending_run is not None
        assert pending_run.execution_status == ExecutionStatus.CANCELLED.value
        failing_run = uow.executions.get_by_run_id("run_fail_running")
        assert failing_run is not None
        assert failing_run.execution_status == ExecutionStatus.RETRYING.value


def test_worker_start_is_idempotent(queue_factory):
    queue = ExecutionQueue(queue_factory)
    worker = ExecutionWorker(
        queue, execution_queue_runtime.handle_claimed_job, worker_id="w_start"
    )

    async def _run() -> None:
        worker.start()
        worker.start()
        await worker.stop(timeout=1.0)

    asyncio.run(_run())
    assert worker.is_running() is False


def test_resolve_range_delay_stays_within_window():
    from zoneinfo import ZoneInfo

    from backend.scheduler import _resolve_range_delay_seconds

    tz = ZoneInfo("Asia/Hong_Kong")
    now = datetime(2026, 12, 9, 9, 30, 0, tzinfo=tz)
    with patch("backend.scheduler.datetime") as mock_dt:
        mock_dt.now.side_effect = lambda t=None: now
        mock_dt.strptime = datetime.strptime
        with patch("random.uniform", return_value=120.0):
            delay, remaining = _resolve_range_delay_seconds(
                {
                    "execution_mode": "range",
                    "range_start": "09:00",
                    "range_end": "10:00",
                },
                tz,
            )
    assert delay == 120.0
    assert remaining == 1800.0
    assert 0 <= delay <= remaining


def test_delayed_job_expires_instead_of_executing(queue_factory):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    queue.admit(
        TriggerRequest(
            account_name="acc_expire",
            task_name="t",
            trigger_source=TriggerSource.RANDOM_WINDOW,
            idempotency_key="sched:acc_expire:t:2026-12-09:default:rev1",
            delay_seconds=0.0,
            ttl_seconds=0.0,
        )
    )
    # ttl=0 => expires_at=available_at=now，到期后不得执行。
    assert queue.claim_next("w") is None
    with UnitOfWork(queue_factory) as uow:
        row = uow.queue.find_active_by_idempotency_key(
            "sched:acc_expire:t:2026-12-09:default:rev1"
        )
        assert row is None
        assert any(
            r.status == "expired"
            for r in uow.queue.list_recent_metadata(status=None, limit=20, offset=0)
        )


@pytest.mark.asyncio
async def test_range_trigger_enqueues_with_delay_and_expiry(monkeypatch, queue_factory):
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: True
    )
    monkeypatch.setattr(
        "backend.scheduler._resolve_range_delay_seconds",
        lambda _cfg, _tz: (10.0, 600.0),
    )
    service = MagicMock()
    service.get_task.return_value = {
        "name": "range_task",
        "account_name": "acc_range",
        "enabled": True,
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "10:00",
        "revision": "rev1",
    }
    service.run_task_with_logs = AsyncMock(return_value={"success": True})

    before = time.time()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc_range", "range_task")

    service.run_task_with_logs.assert_not_awaited()
    with UnitOfWork(queue_factory) as uow:
        rows = uow.queue.list_recent_metadata(status=None, limit=20, offset=0)
        assert len(rows) == 1
        row = rows[0]
        assert row.trigger_source == "random_window"
        assert row.available_at >= before + 8.0
        assert row.expires_at is not None
        # expires_at = available_at + (remaining - delay) = available_at + 590
        assert row.expires_at >= row.available_at + 585.0


@pytest.mark.asyncio
async def test_range_trigger_clamped_to_window_edge_keeps_claimable_ttl(
    monkeypatch, queue_factory
):
    """随机延迟被截断到窗口末端时，ttl 不能归零导致作业刚可领取就被判过期。"""
    from backend.scheduler import _job_run_sign_task

    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    monkeypatch.setattr(
        execution_queue_runtime, "is_queue_execution_active", lambda: True
    )
    # 迟到触发：随机延迟被截断到剩余窗口（delay == remaining）。
    monkeypatch.setattr(
        "backend.scheduler._resolve_range_delay_seconds",
        lambda _cfg, _tz: (600.0, 600.0),
    )
    service = MagicMock()
    service.get_task.return_value = {
        "name": "range_late",
        "account_name": "acc_late",
        "enabled": True,
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "10:00",
        "revision": "rev1",
    }
    service.run_task_with_logs = AsyncMock(return_value={"success": True})

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        await _job_run_sign_task("acc_late", "range_late")

    service.run_task_with_logs.assert_not_awaited()
    with UnitOfWork(queue_factory) as uow:
        rows = uow.queue.list_recent_metadata(status=None, limit=20, offset=0)
        assert len(rows) == 1
        row = rows[0]
        assert row.expires_at is not None
        # 至少保留最小领取余量，避免 ttl=0 立即过期。
        assert row.expires_at - row.available_at >= 60.0
        assert row.status == "queued"


def test_prune_execution_history_keeps_active_jobs(queue_factory, monkeypatch):
    import time

    queue = ExecutionQueue(queue_factory)
    finished = queue.admit(
        TriggerRequest(
            account_name="acc_prune_a",
            task_name="t",
            trigger_source=TriggerSource.API,
            idempotency_key="api:prune:a",
        )
    )
    claimed = queue.claim_next("w_prune")
    assert claimed is not None and claimed.job_id == finished.job_id
    assert queue.complete(
        job_id=finished.job_id,
        worker_id="w_prune",
        fencing_token=claimed.fencing_token,
    )
    cancelled = queue.admit(
        TriggerRequest(
            account_name="acc_prune_b",
            task_name="t",
            trigger_source=TriggerSource.API,
            idempotency_key="api:prune:b",
        )
    )
    claimed_cancel = queue.claim_next("w_prune")
    assert claimed_cancel is not None and claimed_cancel.job_id == cancelled.job_id
    assert queue.cancel_owned(
        job_id=cancelled.job_id,
        worker_id="w_prune",
        fencing_token=claimed_cancel.fencing_token,
    )
    active = queue.admit(
        TriggerRequest(
            account_name="acc_prune_c",
            task_name="t",
            trigger_source=TriggerSource.API,
            idempotency_key="api:prune:c",
        )
    )

    assert queue.prune_terminal(time.time() + 1.0) == 2
    with UnitOfWork(queue_factory) as uow:
        assert uow.queue.get_by_job_id(finished.job_id) is None
        assert uow.queue.get_by_job_id(cancelled.job_id) is None
        active_row = uow.queue.get_by_job_id(active.job_id)
        assert active_row is not None
        assert active_row.status == "queued"

    captured = {}

    class FakeQueue:
        def prune_terminal(self, cutoff, *, limit):
            captured["cutoff"] = cutoff
            captured["limit"] = limit
            return 7

    monkeypatch.setattr(
        execution_queue_runtime, "get_execution_queue", lambda: FakeQueue()
    )
    assert execution_queue_runtime.prune_execution_history(retention_days=30) == 7
    assert captured["limit"] == 5000
    assert captured["cutoff"] < time.time() - 29 * 86400


def test_business_result_mapping_edge_cases():
    assert (
        execution_queue_runtime._business_result_from_run(None)
        == BusinessResult.UNKNOWN
    )
    assert (
        execution_queue_runtime._business_result_from_run({"success": False})
        == BusinessResult.FAILED
    )


@pytest.mark.asyncio
async def test_is_queue_execution_active_respects_disabled_switch(monkeypatch):
    monkeypatch.setattr(
        execution_queue_runtime, "get_execution_queue_enabled", lambda: False
    )
    assert execution_queue_runtime.is_queue_execution_active() is False


@pytest.mark.asyncio
async def test_stop_worker_when_not_started_is_noop():
    assert await execution_queue_runtime.stop_execution_worker(timeout=0.1) == {
        "cancelled": 0,
        "remaining": 0,
    }


@pytest.mark.asyncio
async def test_start_worker_is_idempotent_and_drain_path(queue_factory):
    first = execution_queue_runtime.start_execution_worker(
        session_factory=queue_factory, worker_id="w_idempotent"
    )
    second = execution_queue_runtime.start_execution_worker(
        session_factory=queue_factory, worker_id="w_second"
    )
    assert first is second
    await execution_queue_runtime.stop_execution_worker(timeout=1.0, drain=True)
    assert execution_queue_runtime.runtime_status()["worker"] is None


@pytest.mark.asyncio
async def test_enqueue_task_run_without_snapshot_or_payload(queue_factory, monkeypatch):
    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    admitted = execution_queue_runtime.enqueue_task_run(
        account_name="acc_raw",
        task_name="raw",
        trigger_source=TriggerSource.API,
        idempotency_key="api:acc_raw:raw:req1",
        create_snapshot=False,
    )
    assert admitted.created is True
    assert admitted.run_id is None


@pytest.mark.asyncio
async def test_handle_claimed_job_rechecks_enabled_and_existence(
    queue_factory, monkeypatch
):
    # durable 默认开启：让持久运行与队列落在同一隔离库，避免污染全局数据库。
    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    job = ClaimedJob(
        job_id="j_rc",
        run_id="run_rc",
        account_name="acc1",
        task_name="daily",
        trigger_source=TriggerSource.SCHEDULED,
        fencing_token=1,
        attempt=1,
        max_attempts=3,
        payload={"force": False},
    )

    disabled = MagicMock()
    disabled.get_task.return_value = {"enabled": False}
    disabled.run_task_with_logs = AsyncMock()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=disabled
    ):
        assert await execution_queue_runtime.handle_claimed_job(job) == (
            BusinessResult.ALREADY_DONE
        )
    disabled.run_task_with_logs.assert_not_awaited()

    missing = MagicMock()
    missing.get_task.return_value = None
    missing.run_task_with_logs = AsyncMock()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=missing
    ):
        assert await execution_queue_runtime.handle_claimed_job(job) == (
            BusinessResult.ALREADY_DONE
        )
    missing.run_task_with_logs.assert_not_awaited()

    # 任务有效且启用：正常进入既有执行入口。
    ok = MagicMock()
    ok.get_task.return_value = {"enabled": True}
    ok.run_task_with_logs = AsyncMock(return_value={"success": True})
    with patch("backend.services.sign_tasks.get_sign_task_service", return_value=ok):
        assert await execution_queue_runtime.handle_claimed_job(job) == (
            BusinessResult.CONFIRMED
        )
    ok.run_task_with_logs.assert_awaited_once()


def test_cancel_queued_for_task_keeps_running_jobs(queue_factory, monkeypatch):
    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    queue.admit(
        TriggerRequest(
            account_name="acc_cq",
            task_name="t",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_cq:t:1:default:rev1",
        )
    )
    queue.admit(
        TriggerRequest(
            account_name="acc_cq",
            task_name="t",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_cq:t:2:default:rev1",
        )
    )
    queue.admit(
        TriggerRequest(
            account_name="acc_cq",
            task_name="t",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_cq:t:3:default:rev1",
        )
    )
    other = queue.admit(
        TriggerRequest(
            account_name="acc_other",
            task_name="t",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_other:t:1:default:rev1",
        )
    )
    claimed = queue.claim_next("w_cq")
    assert claimed is not None and claimed.account_name == "acc_cq"
    assert queue.mark_running(
        job_id=claimed.job_id,
        worker_id="w_cq",
        fencing_token=claimed.fencing_token,
    )

    # 该 (account, task) 共 3 个作业：1 个已 running，剩 2 个 queued 应被取消。
    assert execution_queue_runtime.cancel_queued_for_task("acc_cq", "t") == 2

    with UnitOfWork(queue_factory) as uow:
        assert uow.queue.get_by_job_id(claimed.job_id).status == "running"
        assert uow.queue.get_by_job_id(other.job_id).status == "queued"
        recent = uow.queue.list_recent_metadata(status=None, limit=20, offset=0)
        acc_cq_cancelled = sum(
            1 for r in recent if r.status == "cancelled" and r.account_name == "acc_cq"
        )
        assert acc_cq_cancelled == 2


def test_cancel_queued_for_task_also_cancels_persisted_run(queue_factory, monkeypatch):
    """批量取消未领取作业时必须同步结账 FlowRunModel，避免残留 QUEUED 运行。"""
    monkeypatch.setattr(
        execution_queue_runtime, "get_session_local", lambda: queue_factory
    )
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    queue.admit(
        TriggerRequest(
            account_name="acc_sync",
            task_name="t",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_sync:t:1:default:rev1",
            snapshot=build_execution_snapshot(
                run_id="run_sync_1",
                account_name="acc_sync",
                task_name="t",
                config_revision="rev1",
                graph_definition={"entry": "sign_task", "task_name": "t"},
            ),
        )
    )
    assert execution_queue_runtime.cancel_queued_for_task("acc_sync", "t") == 1
    with UnitOfWork(queue_factory) as uow:
        run_row = uow.executions.get_by_run_id("run_sync_1")
        assert run_row is not None
        assert run_row.execution_status == ExecutionStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_handle_claimed_job_maps_business_results_and_draining(queue_factory):
    service = _fake_service(result={"success": True, "skipped": True})
    job = ClaimedJob(
        job_id="j1",
        run_id=None,
        account_name="acc1",
        task_name="daily",
        trigger_source=TriggerSource.SCHEDULED,
        fencing_token=1,
        attempt=1,
        max_attempts=3,
        payload={"force": False},
    )
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        assert await execution_queue_runtime.handle_claimed_job(job) == (
            BusinessResult.ALREADY_DONE
        )

    service = _fake_service(result={"success": False, "timed_out": True})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        assert await execution_queue_runtime.handle_claimed_job(job) == (
            BusinessResult.FAILED
        )

    draining = _fake_service()
    draining.run_task_with_logs = AsyncMock(
        side_effect=RuntimeError("签到任务服务正在停机，暂不接受新任务")
    )
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=draining
    ):
        with pytest.raises(JobDeferredError):
            await execution_queue_runtime.handle_claimed_job(job)

    broken = _fake_service()
    broken.run_task_with_logs = AsyncMock(side_effect=RuntimeError("unexpected"))
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=broken
    ):
        with pytest.raises(RuntimeError, match="unexpected"):
            await execution_queue_runtime.handle_claimed_job(job)


@pytest.mark.asyncio
async def test_worker_requeues_job_deferred_during_shutdown(queue_factory):
    queue = ExecutionQueue(queue_factory, lease_ttl_seconds=30.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc_defer",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc_defer:daily:2026-12-09:default:rev1",
        )
    )

    async def deferred_handler(_job: ClaimedJob):
        raise JobDeferredError("sign task service is draining")

    worker = ExecutionWorker(queue, deferred_handler, worker_id="w_defer")
    assert await worker.run_once() is True

    with UnitOfWork(queue_factory) as uow:
        row = uow.queue.get_by_job_id(admitted.job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempt == 1
        assert row.max_attempts == 3


@pytest.mark.asyncio
async def test_start_stop_worker_toggles_active_state(queue_factory, monkeypatch):
    monkeypatch.setattr(
        execution_queue_runtime, "get_execution_queue_enabled", lambda: True
    )
    assert execution_queue_runtime.is_queue_execution_active() is False
    execution_queue_runtime.start_execution_worker(
        session_factory=queue_factory, worker_id="w_runtime"
    )
    try:
        assert execution_queue_runtime.is_queue_execution_active() is True
        status = execution_queue_runtime.runtime_status()
        assert status["worker_active"] is True
        assert status["worker"]["worker_id"] == "w_runtime"
    finally:
        await execution_queue_runtime.stop_execution_worker(timeout=1.0)
    assert execution_queue_runtime.is_queue_execution_active() is False
    assert execution_queue_runtime.runtime_status()["worker"] is None


def test_normalize_execution_queue_blank_value_is_treated_as_unset():
    """空值不落成 False，避免导出/导入空值静默关闭默认开启的队列。"""
    from backend.services import config_mixins

    for blank in (None, "", "   ", "enabled", "banana"):
        normalized = config_mixins.normalize_global_settings(
            {"execution_queue_enabled": blank}
        )
        assert "execution_queue_enabled" not in normalized
    assert (
        config_mixins.normalize_global_settings({"execution_queue_enabled": "no"})[
            "execution_queue_enabled"
        ]
        is False
    )
    assert (
        config_mixins.normalize_global_settings({"execution_queue_enabled": "1"})[
            "execution_queue_enabled"
        ]
        is True
    )


def test_execution_queue_enabled_prefers_global_setting_then_env(monkeypatch):
    from backend.services import runtime_settings

    monkeypatch.delenv("APP_EXECUTION_QUEUE_ENABLED", raising=False)
    monkeypatch.setattr(runtime_settings, "_global_settings", lambda: {})
    assert runtime_settings.get_execution_queue_enabled() is True

    monkeypatch.setenv("APP_EXECUTION_QUEUE_ENABLED", "false")
    assert runtime_settings.get_execution_queue_enabled() is False

    monkeypatch.setattr(
        runtime_settings, "_global_settings", lambda: {"execution_queue_enabled": True}
    )
    assert runtime_settings.get_execution_queue_enabled() is True
