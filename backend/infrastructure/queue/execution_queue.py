"""Persistent ExecutionQueue & lightweight asyncio ExecutionWorker (Phase 5a)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional

from backend.infrastructure.persistence import (
    UnitOfWork,
    run_with_sqlite_retry,
)
from tg_signer.core.flow_durable import (
    BusinessResult,
    ExecutionSnapshot,
    ExecutionStatus,
)
from tg_signer.runtime import get_runtime_context
from tg_signer.runtime.diagnostics import (
    RuntimeCounter,
    RunTrace,
    log_runtime_event,
    run_trace,
)
from tg_signer.runtime.errors import ErrorClassifier
from tg_signer.runtime.events import DomainEventType, ModularEventBus, create_event
from tg_signer.runtime.supervisor import TaskSupervisor

logger = logging.getLogger("backend.infrastructure.queue")


class JobDeferredError(RuntimeError):
    """作业因运行时停机/资源暂不可用而未开始，可安全重试。

    ``ErrorClassifier`` 会识别显式 ``retryable`` 属性，Worker 据此把作业放回
    队列而不是标记为永久失败；停机恢复后继续消费。
    """

    failure_code = "runtime_draining"
    retryable = True


class TriggerSource(str, Enum):
    """Unified trigger sources admitted into the persistent ExecutionQueue."""

    SCHEDULED = "scheduled"
    RANDOM_WINDOW = "random_window"
    MANUAL = "manual"
    KEYWORD = "keyword"
    API = "api"
    CHATOPS = "chatops"
    PLUGIN = "plugin"
    COMPENSATION = "compensation"


DEFAULT_TRIGGER_PRIORITIES: Dict[TriggerSource, int] = {
    TriggerSource.MANUAL: 20,
    TriggerSource.API: 20,
    TriggerSource.CHATOPS: 20,
    TriggerSource.KEYWORD: 15,
    TriggerSource.PLUGIN: 10,
    TriggerSource.SCHEDULED: 5,
    TriggerSource.RANDOM_WINDOW: 5,
    TriggerSource.COMPENSATION: 1,
}


@dataclass(frozen=True)
class TriggerRequest:
    account_name: str
    task_name: str
    trigger_source: TriggerSource
    idempotency_key: str
    priority: Optional[int] = None
    delay_seconds: float = 0.0
    ttl_seconds: Optional[float] = None
    max_attempts: int = 3
    payload: Dict[str, Any] = field(default_factory=dict)
    snapshot: Optional[ExecutionSnapshot] = None


@dataclass(frozen=True)
class AdmittedJob:
    job_id: str
    run_id: Optional[str]
    created: bool
    status: str
    priority: int
    available_at: float


@dataclass(frozen=True)
class ClaimedJob:
    job_id: str
    run_id: Optional[str]
    account_name: str
    task_name: str
    trigger_source: TriggerSource
    fencing_token: int
    attempt: int
    max_attempts: int
    payload: Dict[str, Any]


class ExecutionQueue:
    """SQLite/PostgreSQL-backed persistent execution queue with Run Admission."""

    def __init__(
        self,
        session_factory: Any,
        *,
        max_queue_depth: int = 1000,
        lease_ttl_seconds: float = 30.0,
        max_active_per_account: int = 1,
        clock: Callable[[], float] = time.time,
        event_bus: Optional[ModularEventBus] = None,
        emit_outbox_events: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._max_queue_depth = max(1, int(max_queue_depth))
        self._lease_ttl = max(1.0, float(lease_ttl_seconds))
        self._max_active_per_account = max(1, int(max_active_per_account))
        self._clock = clock
        self._last_claimed_account: Optional[str] = None
        self._event_bus = event_bus
        self._emit_outbox_events = bool(emit_outbox_events)

    def _run_write(self, fn: Callable[[UnitOfWork], Any]) -> Any:
        def _op() -> Any:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                res = fn(uow)
                uow.commit()
                return res

        return run_with_sqlite_retry(_op)

    def admit(self, request: TriggerRequest) -> AdmittedJob:
        """Admit a trigger into the persistent queue (optionally creating FlowRunModel)."""
        now_ts = self._clock()
        priority = (
            int(request.priority)
            if request.priority is not None
            else DEFAULT_TRIGGER_PRIORITIES.get(request.trigger_source, 0)
        )
        available_at = now_ts + max(0.0, float(request.delay_seconds))
        expires_at = (
            available_at + max(0.0, float(request.ttl_seconds))
            if request.ttl_seconds is not None
            else None
        )
        job_id = f"job_{uuid.uuid4().hex[:16]}"
        run_id = request.snapshot.run_id if request.snapshot is not None else None

        def _tx(uow: UnitOfWork) -> AdmittedJob:
            row, created = uow.queue.enqueue(
                job_id=job_id,
                run_id=run_id,
                account_name=request.account_name,
                task_name=request.task_name,
                trigger_source=request.trigger_source.value,
                idempotency_key=request.idempotency_key,
                priority=priority,
                available_at=available_at,
                expires_at=expires_at,
                max_attempts=request.max_attempts,
                payload=request.payload,
                max_queue_depth=self._max_queue_depth,
            )
            if created and request.snapshot is not None:
                if uow.executions.get_by_run_id(request.snapshot.run_id) is None:
                    uow.executions.create_run(
                        request.snapshot,
                        initial_status=ExecutionStatus.QUEUED,
                    )
            return AdmittedJob(
                job_id=row.job_id,
                run_id=row.run_id,
                created=created,
                status=row.status,
                priority=row.priority,
                available_at=row.available_at,
            )

        return self._run_write(_tx)

    def claim_next(self, worker_id: str) -> Optional[ClaimedJob]:
        now_ts = self._clock()

        def _tx(uow: UnitOfWork) -> Optional[ClaimedJob]:
            row = uow.queue.claim_next(
                worker_id=worker_id,
                now_ts=now_ts,
                lease_ttl_seconds=self._lease_ttl,
                max_active_per_account=self._max_active_per_account,
                prefer_after_account=self._last_claimed_account,
            )
            if row is None:
                return None
            try:
                payload = json.loads(row.payload_json) if row.payload_json else {}
                trigger_source = TriggerSource(row.trigger_source)
            except (TypeError, ValueError, json.JSONDecodeError):
                # 脏数据/旧格式不应让 worker 反复领取同一行；直接置为失败。
                uow.queue.fail_job(
                    job_id=row.job_id,
                    worker_id=worker_id,
                    fencing_token=row.fencing_token,
                    error_message="Invalid queued payload or trigger_source",
                )
                return None
            return ClaimedJob(
                job_id=row.job_id,
                run_id=row.run_id,
                account_name=row.account_name,
                task_name=row.task_name,
                trigger_source=trigger_source,
                fencing_token=row.fencing_token,
                attempt=row.attempt,
                max_attempts=row.max_attempts,
                payload=payload,
            )

        claimed = self._run_write(_tx)
        if claimed is not None:
            self._last_claimed_account = claimed.account_name
        return claimed

    def mark_running(self, *, job_id: str, worker_id: str, fencing_token: int) -> bool:
        now_ts = self._clock()

        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.queue.mark_running(
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                now_ts=now_ts,
                lease_ttl_seconds=self._lease_ttl,
            )
            if ok:
                row = uow.queue.get_by_job_id(job_id)
                if row and row.run_id:
                    run_row = uow.executions.get_by_run_id(row.run_id)
                    if run_row is not None and run_row.execution_status in {
                        ExecutionStatus.PENDING.value,
                        ExecutionStatus.QUEUED.value,
                        ExecutionStatus.RECOVERING.value,
                        ExecutionStatus.RETRYING.value,
                    }:
                        uow.executions.cas_transition(
                            row.run_id,
                            expected_version=run_row.state_version,
                            target_status=ExecutionStatus.RUNNING,
                        )
            return ok

        return bool(self._run_write(_tx))

    def heartbeat(self, *, job_id: str, worker_id: str, fencing_token: int) -> bool:
        now_ts = self._clock()
        return bool(
            self._run_write(
                lambda uow: uow.queue.heartbeat(
                    job_id=job_id,
                    worker_id=worker_id,
                    fencing_token=fencing_token,
                    now_ts=now_ts,
                    lease_ttl_seconds=self._lease_ttl,
                )
            )
        )

    def complete(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        business_status: BusinessResult = BusinessResult.CONFIRMED,
    ) -> bool:
        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.queue.complete_job(
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
            )
            if ok:
                row = uow.queue.get_by_job_id(job_id)
                if row and row.run_id:
                    run_row = uow.executions.get_by_run_id(row.run_id)
                    if (
                        run_row is not None
                        and run_row.execution_status == ExecutionStatus.RUNNING.value
                    ):
                        uow.executions.cas_transition(
                            row.run_id,
                            expected_version=run_row.state_version,
                            target_status=ExecutionStatus.SUCCEEDED,
                            business_status=business_status,
                        )
                if self._emit_outbox_events and row is not None:
                    uow.outbox.enqueue(
                        create_event(
                            DomainEventType.RUN_COMPLETED,
                            {
                                "job_id": row.job_id,
                                "business_status": business_status.value,
                                "trigger_source": row.trigger_source,
                            },
                            run_id=row.run_id,
                            task_id=row.task_name,
                            account_id=row.account_name,
                            source="execution_queue",
                            idempotency_key=f"run_completed:{row.job_id}",
                        )
                    )
            return ok

        return bool(self._run_write(_tx))

    def fail(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        error_message: str,
        retryable: bool = False,
        retry_delay_seconds: float = 0.0,
    ) -> bool:
        now_ts = self._clock()

        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.queue.fail_job(
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                error_message=error_message,
                retryable=retryable,
                retry_delay_seconds=retry_delay_seconds,
                now_ts=now_ts,
            )
            if ok:
                row = uow.queue.get_by_job_id(job_id)
                if row and row.run_id:
                    run_row = uow.executions.get_by_run_id(row.run_id)
                    if (
                        run_row is not None
                        and run_row.execution_status == ExecutionStatus.RUNNING.value
                    ):
                        target = (
                            ExecutionStatus.RETRYING
                            if row.status == "queued"
                            else ExecutionStatus.FAILED
                        )
                        uow.executions.cas_transition(
                            row.run_id,
                            expected_version=run_row.state_version,
                            target_status=target,
                            error_message=error_message,
                        )
                if (
                    self._emit_outbox_events
                    and row is not None
                    and row.status != "queued"
                ):
                    uow.outbox.enqueue(
                        create_event(
                            DomainEventType.RUN_FAILED,
                            {
                                "job_id": row.job_id,
                                "error_message": error_message,
                                "trigger_source": row.trigger_source,
                            },
                            run_id=row.run_id,
                            task_id=row.task_name,
                            account_id=row.account_name,
                            source="execution_queue",
                            idempotency_key=f"run_failed:{row.job_id}",
                        )
                    )
            return ok

        return bool(self._run_write(_tx))

    def cancel(self, job_id: str, *, reason: str = "user_cancelled") -> bool:
        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.queue.cancel_job(job_id, reason=reason)
            if ok:
                row = uow.queue.get_by_job_id(job_id)
                if row and row.run_id:
                    run_row = uow.executions.get_by_run_id(row.run_id)
                    if run_row is not None and run_row.execution_status in {
                        ExecutionStatus.PENDING.value,
                        ExecutionStatus.QUEUED.value,
                        ExecutionStatus.RUNNING.value,
                        ExecutionStatus.WAITING.value,
                        ExecutionStatus.RETRYING.value,
                    }:
                        uow.executions.cas_transition(
                            row.run_id,
                            expected_version=run_row.state_version,
                            target_status=ExecutionStatus.CANCELLED,
                            error_message=reason,
                        )
            return ok

        return bool(self._run_write(_tx))

    def cancel_owned(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        reason: str = "user_cancelled",
    ) -> bool:
        """用户取消：仅当 ``(worker_id, fencing_token)`` 仍持有租约时置为 cancelled。"""

        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.queue.cancel_owned_job(
                job_id=job_id,
                worker_id=worker_id,
                fencing_token=fencing_token,
                reason=reason,
            )
            if ok:
                row = uow.queue.get_by_job_id(job_id)
                if row and row.run_id:
                    run_row = uow.executions.get_by_run_id(row.run_id)
                    if run_row is not None and run_row.execution_status in {
                        ExecutionStatus.PENDING.value,
                        ExecutionStatus.QUEUED.value,
                        ExecutionStatus.RUNNING.value,
                        ExecutionStatus.WAITING.value,
                        ExecutionStatus.RETRYING.value,
                    }:
                        uow.executions.cas_transition(
                            row.run_id,
                            expected_version=run_row.state_version,
                            target_status=ExecutionStatus.CANCELLED,
                            error_message=reason,
                        )
            return ok

        return bool(self._run_write(_tx))

    def cancel_queued_for_task(
        self, *, account_name: str, task_name: str, reason: str = "task_disabled"
    ) -> int:
        """任务停用/删除时取消其所有未领取的队列作业。"""
        return int(
            self._run_write(
                lambda uow: uow.queue.cancel_queued_by_task(
                    account_name=account_name,
                    task_name=task_name,
                    reason=reason,
                )
            )
        )

    def cancel_queued_for_account(
        self, *, account_name: str, reason: str = "account_renamed"
    ) -> int:
        """账号重命名时取消该账号所有未领取的队列作业。"""
        return int(
            self._run_write(
                lambda uow: uow.queue.cancel_queued_by_account(
                    account_name=account_name,
                    reason=reason,
                )
            )
        )

    def reclaim_expired_leases(self) -> tuple[int, int]:
        now_ts = self._clock()
        return self._run_write(lambda uow: uow.queue.reclaim_expired_leases(now_ts))

    def expire_overdue(self) -> int:
        now_ts = self._clock()
        return int(self._run_write(lambda uow: uow.queue.expire_overdue(now_ts)))

    def prune_terminal(self, before_ts: float, *, limit: int = 5000) -> int:
        """清理 ``before_ts`` 之前结束的终态队列记录（活动作业不受影响）。"""
        cutoff = datetime.fromtimestamp(float(before_ts), tz=timezone.utc)
        return int(
            self._run_write(lambda uow: uow.queue.prune_terminal(cutoff, limit=limit))
        )

    def health_snapshot(self) -> Dict[str, Any]:
        now_ts = self._clock()
        with UnitOfWork(self._session_factory) as uow:
            metrics = uow.queue.metrics_snapshot(now_ts=now_ts)
        metrics["max_queue_depth"] = self._max_queue_depth
        metrics["lease_ttl_seconds"] = self._lease_ttl
        return metrics


class ExecutionWorker:
    """Lightweight asyncio worker consuming ExecutionQueue with heartbeat & fencing protection."""

    def __init__(
        self,
        queue: ExecutionQueue,
        handler: Callable[[ClaimedJob], Awaitable[Any]],
        *,
        worker_id: Optional[str] = None,
        max_concurrency: int = 4,
        poll_interval_seconds: float = 0.05,
        heartbeat_interval_seconds: float = 5.0,
        reclaim_interval_seconds: float = 10.0,
    ) -> None:
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self._queue = queue
        self._handler = handler
        self._max_concurrency = max(1, int(max_concurrency))
        self._poll_interval = max(0.01, float(poll_interval_seconds))
        self._heartbeat_interval = max(0.02, float(heartbeat_interval_seconds))
        self._reclaim_interval = max(0.05, float(reclaim_interval_seconds))
        self._supervisor = TaskSupervisor(name=f"queue_worker:{self.worker_id}")
        self._classifier = ErrorClassifier()
        self._stop_event = asyncio.Event()
        self._poll_paused = False
        self._poll_idle = asyncio.Event()
        self._poll_idle.set()
        self._job_tasks: set[asyncio.Task[Any]] = set()
        self._db_calls: set[asyncio.Task[Any]] = set()
        self._loop_task: Optional[asyncio.Task[Any]] = None
        self._last_heartbeat_at: float = 0.0
        self._processed_count: int = 0
        self._fenced_out_count: int = 0

    def start(self) -> None:
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(
            self._run_loop(), name=f"worker_loop:{self.worker_id}"
        )
        telemetry = get_runtime_context().telemetry
        telemetry.increment(RuntimeCounter.EXECUTION_WORKERS)

        def record_worker_exit(task: asyncio.Task[Any]) -> None:
            telemetry.increment(RuntimeCounter.EXECUTION_WORKERS, -1)

        self._loop_task.add_done_callback(record_worker_exit)

    def is_running(self) -> bool:
        """消费循环是否仍在运行（用于生产接线判断是否可安全入队）。"""
        return self._loop_task is not None and not self._loop_task.done()

    async def pause(self, *, timeout: float) -> None:
        """Pause queue polling and wait for in-flight jobs without cancelling them."""
        self._poll_paused = True

        async def wait_until_idle() -> None:
            await self._poll_idle.wait()
            while self._job_tasks or self._db_calls:
                await asyncio.sleep(0.05)

        await asyncio.wait_for(wait_until_idle(), timeout=timeout)

    def resume(self) -> None:
        self._poll_paused = False

    async def _run_db_call(
        self, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        # 取消协程无法中断正在执行的 SQL，保留句柄直到线程操作真正结束。
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        self._db_calls.add(task)
        task.add_done_callback(self._db_calls.discard)
        return await asyncio.shield(task)

    async def drain(self, *, timeout: float = 15.0) -> Dict[str, int]:
        """停止领取新作业，但在途作业获得 ``timeout`` 秒自然完成。

        与 ``stop`` 的立即取消不同，应用优雅停机时先 drain，避免把正在发送的
        Telegram 操作硬中断；超时后仍由 ``supervisor.shutdown`` 协作取消并让
        Worker 将作业放回队列，下次启动继续执行。
        """
        self._stop_event.set()
        if self._loop_task is not None:
            try:
                await asyncio.wait_for(self._loop_task, timeout=max(0.1, timeout))
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._loop_task.cancel()
                try:
                    await self._loop_task
                except asyncio.CancelledError:
                    pass
            except Exception:
                logger.exception("Execution worker loop exited with an error")
            finally:
                self._loop_task = None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while self._supervisor.active_count() > 0 and loop.time() < deadline:
            await asyncio.sleep(0.05)
        remaining = max(0.1, deadline - loop.time())
        return await self._supervisor.shutdown(timeout=remaining)

    async def stop(self, *, timeout: float = 5.0) -> Dict[str, int]:
        """Gracefully stop polling and drain/cancel active job tasks with zero leaks."""
        self._stop_event.set()
        if self._loop_task is not None:
            try:
                await asyncio.wait_for(self._loop_task, timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._loop_task.cancel()
                try:
                    await self._loop_task
                except asyncio.CancelledError:
                    pass
            except Exception:
                # 轮询循环异常退出时仍需继续收尾在途任务，不能把异常抛给调用方。
                logger.exception("Execution worker loop exited with an error")
            finally:
                self._loop_task = None
        return await self._supervisor.shutdown(timeout=timeout)

    def worker_health(self) -> Dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "running": self.is_running(),
            "active_jobs": self._supervisor.active_count(),
            "max_concurrency": self._max_concurrency,
            "processed_count": self._processed_count,
            "fenced_out_count": self._fenced_out_count,
            "last_heartbeat_at": self._last_heartbeat_at,
        }

    async def run_once(self) -> bool:
        """Attempt to claim and execute a single job synchronously (helpful for tests)."""
        job = await self._run_db_call(self._queue.claim_next, self.worker_id)
        if job is None:
            return False
        await self._execute_claimed(job)
        return True

    async def _run_loop(self) -> None:
        last_reclaim = 0.0
        while not self._stop_event.is_set():
            try:
                if not self._poll_paused:
                    self._poll_idle.clear()
                    try:
                        now = time.monotonic()
                        if now - last_reclaim >= self._reclaim_interval:
                            await self._run_db_call(self._queue.reclaim_expired_leases)
                            last_reclaim = now

                        if (
                            not self._poll_paused
                            and self._supervisor.active_count() < self._max_concurrency
                        ):
                            job = await self._run_db_call(
                                self._queue.claim_next, self.worker_id
                            )
                            if job is not None:
                                task = self._supervisor.spawn(
                                    self._execute_claimed(job),
                                    name=f"job:{job.job_id}",
                                    group=job.account_name,
                                    # 重领时取消旧执行器，并继续跟踪它直到退出。
                                    replace_existing=True,
                                    on_done=self._job_tasks.discard,
                                )
                                self._job_tasks.add(task)
                                continue
                    finally:
                        self._poll_idle.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 单次数据库/脏数据故障不得终止消费循环。
                logger.exception("Execution worker loop iteration failed")
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=max(1.0, self._poll_interval),
                    )
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._poll_interval
                )
            except asyncio.TimeoutError:
                pass

    async def _execute_claimed(self, job: ClaimedJob) -> None:
        started = await self._run_db_call(
            self._queue.mark_running,
            job_id=job.job_id,
            worker_id=self.worker_id,
            fencing_token=job.fencing_token,
        )
        if not started:
            self._fenced_out_count += 1
            return

        token = run_trace.set(
            RunTrace.for_task(job.run_id, job.account_name, job.task_name)
        )
        try:
            log_runtime_event(
                "worker_job_started",
                "running",
                worker_id=self.worker_id,
                attempt=job.attempt,
            )
            exec_task = asyncio.create_task(self._handler(job))
        finally:
            run_trace.reset(token)
        hb_stop = asyncio.Event()
        fenced_out = False

        async def _heartbeat_loop() -> None:
            nonlocal fenced_out
            while not hb_stop.is_set():
                try:
                    await asyncio.wait_for(
                        hb_stop.wait(), timeout=self._heartbeat_interval
                    )
                    return
                except asyncio.TimeoutError:
                    alive = await self._run_db_call(
                        self._queue.heartbeat,
                        job_id=job.job_id,
                        worker_id=self.worker_id,
                        fencing_token=job.fencing_token,
                    )
                    self._last_heartbeat_at = time.time()
                    if not alive:
                        fenced_out = True
                        self._fenced_out_count += 1
                        exec_task.cancel()
                        return

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            result = await exec_task
        except asyncio.CancelledError:
            if (
                exec_task.done()
                and not exec_task.cancelled()
                and exec_task.exception() is None
            ):
                # 子任务返回后、结果传回前收到取消，仍应提交业务结果。
                await self._complete_claimed(job, exec_task.result())
                raise
            if not exec_task.done():
                exec_task.cancel()
                try:
                    await exec_task
                except asyncio.CancelledError:
                    pass
            if not fenced_out:
                if self._stop_event.is_set():
                    # 停机/重领：作业尚未完成，放回队列供下次启动继续执行。
                    await self._run_db_call(
                        self._queue.fail,
                        job_id=job.job_id,
                        worker_id=self.worker_id,
                        fencing_token=job.fencing_token,
                        error_message="Worker cancelled during shutdown",
                        retryable=True,
                        retry_delay_seconds=0.0,
                    )
                else:
                    # 用户/服务主动取消：置为 cancelled，不自动重试，
                    # 避免取消后再次触发外部 Telegram 操作。
                    await self._run_db_call(
                        self._queue.cancel_owned,
                        job_id=job.job_id,
                        worker_id=self.worker_id,
                        fencing_token=job.fencing_token,
                        reason="cancelled_during_execution",
                    )
            raise
        except Exception as exc:
            cls_info = self._classifier.classify(exc)
            retry_delay = cls_info.retry_after_seconds or 1.0
            await self._run_db_call(
                self._queue.fail,
                job_id=job.job_id,
                worker_id=self.worker_id,
                fencing_token=job.fencing_token,
                error_message=f"{type(exc).__name__}: {exc}",
                retryable=cls_info.retryable,
                retry_delay_seconds=retry_delay if cls_info.retryable else 0.0,
            )
        else:
            await self._complete_claimed(job, result)
        finally:
            hb_stop.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

    async def _complete_claimed(self, job: ClaimedJob, result: Any) -> None:
        business_status = (
            result if isinstance(result, BusinessResult) else BusinessResult.CONFIRMED
        )
        commit_task = asyncio.create_task(
            self._run_db_call(
                self._queue.complete,
                job_id=job.job_id,
                worker_id=self.worker_id,
                fencing_token=job.fencing_token,
                business_status=business_status,
            )
        )
        # 业务已经返回。线程中的提交无法取消，禁止并发写入失败或重新入队。
        try:
            completed = await asyncio.shield(commit_task)
        except asyncio.CancelledError:
            await commit_task
            raise
        if completed:
            self._processed_count += 1
        else:
            self._fenced_out_count += 1
            logger.warning(
                "Worker %s fenced out on complete for job %s (fencing_token=%s)",
                self.worker_id,
                job.job_id,
                job.fencing_token,
            )
