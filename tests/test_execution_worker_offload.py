"""PERF-6 verification: ExecutionWorker terminal DB writes run off the event loop
(AST structural guard, thread-id verification across success/failure/cancel/shutdown,
and perf-gated SQLite write-lock loop-lag probe).
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import os
import sqlite3
import textwrap
import threading
import time
from pathlib import Path
from typing import Any, List

import pytest
from sqlalchemy import create_engine, event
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
from tg_signer.core.flow_durable import BusinessResult


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _make_queue_session_factory(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _get_job_status(sf, job_id: str) -> str:
    with UnitOfWork(sf) as uow:
        row = uow.queue.get_by_job_id(job_id)
        assert row is not None
        return str(row.status)


class _ThreadRecordingQueue:
    """包装 ExecutionQueue，记录每次写调用所在线程 ID。"""

    def __init__(self, inner: ExecutionQueue) -> None:
        self._inner = inner
        self.calls: List[tuple[str, int]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def mark_running(self, **kwargs):
        self.calls.append(("mark_running", threading.get_ident()))
        return self._inner.mark_running(**kwargs)

    def complete(self, **kwargs):
        self.calls.append(("complete", threading.get_ident()))
        return self._inner.complete(**kwargs)

    def fail(self, **kwargs):
        self.calls.append(("fail", threading.get_ident()))
        return self._inner.fail(**kwargs)

    def cancel_owned(self, **kwargs):
        self.calls.append(("cancel_owned", threading.get_ident()))
        return self._inner.cancel_owned(**kwargs)

    def heartbeat(self, **kwargs):
        self.calls.append(("heartbeat", threading.get_ident()))
        return self._inner.heartbeat(**kwargs)


def test_execute_claimed_ast_has_no_direct_queue_write_or_uow_calls():
    """静态 AST 守卫：async _execute_claimed 中禁止直接调用 _queue 写方法或 UnitOfWork/retry。"""
    source = textwrap.dedent(inspect.getsource(ExecutionWorker._execute_claimed))
    tree = ast.parse(source)

    forbidden_queue_methods = {
        "mark_running",
        "complete",
        "fail",
        "cancel_owned",
        "claim_next",
        "reclaim_expired_leases",
        "heartbeat",
    }
    forbidden_sync_helpers = {"UnitOfWork", "run_with_sqlite_retry"}

    direct_violations: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in forbidden_queue_methods
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "_queue"
        ):
            direct_violations.append(f"self._queue.{func.attr}() at line {node.lineno}")
        elif isinstance(func, ast.Name) and func.id in forbidden_sync_helpers:
            direct_violations.append(f"{func.id}() at line {node.lineno}")

    assert direct_violations == [], (
        f"_execute_claimed contains direct synchronous DB calls: {direct_violations}"
    )


@pytest.mark.asyncio
async def test_worker_terminal_writes_run_off_loop_all_paths(tmp_path: Path):
    """成功、异常失败、主动取消、停机放回四条路径的终态 DB 写均在非事件循环线程执行。"""
    engine, sf = _make_queue_session_factory(tmp_path / "perf6_paths.db")
    try:
        inner_queue = ExecutionQueue(sf, lease_ttl_seconds=30.0)
        rec_queue = _ThreadRecordingQueue(inner_queue)
        loop_tid = threading.get_ident()

        # 1. 成功路径
        j_ok = inner_queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="t_ok",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="idem-ok",
            )
        )

        async def ok_handler(_job: ClaimedJob) -> BusinessResult:
            return BusinessResult.CONFIRMED

        worker_ok = ExecutionWorker(rec_queue, ok_handler, worker_id="w-ok")  # type: ignore[arg-type]
        assert await worker_ok.run_once() is True
        assert worker_ok.worker_health()["processed_count"] == 1
        assert _get_job_status(sf, j_ok.job_id) == "succeeded"

        # 2. 业务异常失败路径
        j_fail = inner_queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="t_fail",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="idem-fail",
                max_attempts=1,
            )
        )

        async def fail_handler(_job: ClaimedJob) -> BusinessResult:
            raise ValueError("boom")

        worker_fail = ExecutionWorker(rec_queue, fail_handler, worker_id="w-fail")  # type: ignore[arg-type]
        assert await worker_fail.run_once() is True
        assert _get_job_status(sf, j_fail.job_id) == "failed"

        # 3. 主动取消路径 -> cancel_owned
        j_cancel = inner_queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="t_cancel",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="idem-cancel",
            )
        )
        started_ev = asyncio.Event()

        async def slow_handler(_job: ClaimedJob) -> BusinessResult:
            started_ev.set()
            await asyncio.sleep(10.0)
            return BusinessResult.CONFIRMED

        worker_cancel = ExecutionWorker(rec_queue, slow_handler, worker_id="w-cancel")  # type: ignore[arg-type]
        claimed_cancel = inner_queue.claim_next("w-cancel")
        assert claimed_cancel is not None and claimed_cancel.job_id == j_cancel.job_id
        cancel_task = asyncio.create_task(
            worker_cancel._execute_claimed(claimed_cancel)
        )
        await asyncio.wait_for(started_ev.wait(), timeout=2.0)
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task
        assert _get_job_status(sf, j_cancel.job_id) == "cancelled"

        # 4. 停机取消路径 -> fail(retryable=True) 放回队列
        j_shut = inner_queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="t_shut",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="idem-shut",
                max_attempts=3,
            )
        )
        started_ev2 = asyncio.Event()

        async def slow_handler2(_job: ClaimedJob) -> BusinessResult:
            started_ev2.set()
            await asyncio.sleep(10.0)
            return BusinessResult.CONFIRMED

        worker_shut = ExecutionWorker(rec_queue, slow_handler2, worker_id="w-shut")  # type: ignore[arg-type]
        claimed_shut = inner_queue.claim_next("w-shut")
        assert claimed_shut is not None and claimed_shut.job_id == j_shut.job_id
        shut_task = asyncio.create_task(worker_shut._execute_claimed(claimed_shut))
        await asyncio.wait_for(started_ev2.wait(), timeout=2.0)
        worker_shut._stop_event.set()
        shut_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await shut_task
        assert _get_job_status(sf, j_shut.job_id) == "queued"

        # 断言所有 4 种写方法均被调用且全部运行在非事件循环线程
        methods_seen = {name for name, _tid in rec_queue.calls}
        assert {"mark_running", "complete", "fail", "cancel_owned"}.issubset(
            methods_seen
        )
        for method_name, tid in rec_queue.calls:
            assert tid != loop_tid, (
                f"{method_name} ran on event loop thread {loop_tid}!"
            )
    finally:
        engine.dispose()


@pytest.mark.perf
@pytest.mark.skipif(
    os.getenv("SCALE_BENCH_FULL") != "1",
    reason="Wall-clock loop-lag probe gated behind SCALE_BENCH_FULL=1 (PERF-6)",
)
@pytest.mark.asyncio
async def test_perf6_worker_complete_under_sqlite_write_lock_loop_lag_probe(
    tmp_path: Path,
):
    """墙钟探针：另一线程持 SQLite 写锁 200ms 时 Worker 完成作业，1ms 定时器 P95 < 50ms。"""
    db_path = tmp_path / "perf6_lock_probe.db"
    engine, sf = _make_queue_session_factory(db_path)
    try:
        queue = ExecutionQueue(sf, lease_ttl_seconds=30.0)
        job_row = queue.admit(
            TriggerRequest(
                account_name="acc1",
                task_name="t_probe",
                trigger_source=TriggerSource.MANUAL,
                idempotency_key="idem-probe",
            )
        )
        claimed = queue.claim_next("w-probe")
        assert claimed is not None and claimed.job_id == job_row.job_id

        lock_acquired = threading.Event()
        release_lock = threading.Event()
        handler_ready = asyncio.Event()

        def hold_write_lock() -> None:
            conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
            try:
                conn.execute("BEGIN IMMEDIATE")
                lock_acquired.set()
                release_lock.wait(timeout=2.0)
                conn.execute("COMMIT")
            finally:
                conn.close()

        async def handler(_job: ClaimedJob) -> BusinessResult:
            handler_ready.set()
            # 等写锁持有后再返回，让 complete() 撞上 200ms 写锁竞争
            while not lock_acquired.is_set():
                await asyncio.sleep(0.002)
            return BusinessResult.CONFIRMED

        worker = ExecutionWorker(queue, handler, worker_id="w-probe")

        lags_ms: List[float] = []
        stop_probe = asyncio.Event()

        async def lag_probe() -> None:
            interval = 0.001
            while not stop_probe.is_set():
                t0 = time.perf_counter()
                await asyncio.sleep(interval)
                lag = (time.perf_counter() - t0 - interval) * 1000.0
                lags_ms.append(max(0.0, lag))

        probe_task = asyncio.create_task(lag_probe())
        exec_task = asyncio.create_task(worker._execute_claimed(claimed))
        await asyncio.wait_for(handler_ready.wait(), timeout=2.0)

        locker = threading.Thread(target=hold_write_lock, daemon=True)
        locker.start()
        assert lock_acquired.wait(timeout=2.0)

        # 持锁 200ms 后释放
        await asyncio.sleep(0.20)
        release_lock.set()
        locker.join(timeout=2.0)

        await asyncio.wait_for(exec_task, timeout=5.0)
        stop_probe.set()
        await probe_task

        assert _get_job_status(sf, job_row.job_id) == "succeeded"
        assert worker.worker_health()["processed_count"] == 1
        p95 = _pct(lags_ms, 95.0)
        assert p95 < 50.0, f"Event loop lag P95={p95:.2f}ms >= 50ms under write lock"
    finally:
        engine.dispose()
