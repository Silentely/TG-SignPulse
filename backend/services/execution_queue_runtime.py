"""持久执行队列的生产接线（Phase 5 cutover）。

APScheduler 只负责时间触发：触发后把运行请求写入 SQLite ``execution_queue``，
由进程内有界 ``ExecutionWorker`` 凭租约/fencing token 认领并调用既有
``SignTaskService.run_task_with_logs`` 执行入口。业务执行语义保持不变，队列
只负责准入、去重、延迟、并发与故障恢复。

默认开启；``execution_queue_enabled=false`` 或 Worker 未运行时，调度器自动
回退原有直接执行链路，便于一键回退。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Dict, Optional

from backend.core.database import get_session_local
from backend.infrastructure.queue import (
    AdmittedJob,
    ClaimedJob,
    ExecutionQueue,
    ExecutionWorker,
    JobDeferredError,
    TriggerRequest,
    TriggerSource,
)
from backend.scheduler.trigger_idempotency import build_trigger_idempotency_key
from backend.services.runtime_settings import (
    get_durable_execution_enabled,
    get_execution_queue_enabled,
)
from tg_signer.core.flow_durable import BusinessResult, build_execution_snapshot
from tg_signer.semantic.models import (
    CONFIG_REVISION_UNKNOWN,
    normalize_config_revision,
)

logger = logging.getLogger("backend.services.execution_queue")

_queue: Optional[ExecutionQueue] = None
_worker: Optional[ExecutionWorker] = None

DEFAULT_LEASE_TTL_SECONDS = 60.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_ACTIVE_PER_ACCOUNT = 1
DEFAULT_MAX_QUEUE_DEPTH = 1000
DEFAULT_POLL_INTERVAL_SECONDS = 0.2
DEFAULT_HEARTBEAT_SECONDS = 10.0
DEFAULT_RECLAIM_SECONDS = 10.0

# 停机竞态标记：run_task_with_logs 在服务排水期拒绝新任务时抛出。
_DRAINING_MARKER = "正在停机"


def _raise_deferred_if_draining(exc: BaseException) -> None:
    """把停机竞态的 RuntimeError 转成可重试的 ``JobDeferredError``。

    Worker 依据显式 ``retryable`` 把作业放回队列，而非标记永久失败；durable
    与 legacy 两条执行链路共用这一语义，避免只有回退路径能安全重排。
    """
    if isinstance(exc, RuntimeError) and _DRAINING_MARKER in str(exc):
        raise JobDeferredError("sign task service is draining") from exc


def _business_result_from_run(result: Any) -> BusinessResult:
    """把既有签到执行结果映射为队列业务结果，不改变任务成功/失败判定。"""
    if not isinstance(result, dict):
        return BusinessResult.UNKNOWN
    if result.get("skipped"):
        return BusinessResult.ALREADY_DONE
    if result.get("success"):
        return BusinessResult.CONFIRMED
    if result.get("timed_out"):
        return BusinessResult.FAILED
    return BusinessResult.FAILED


async def handle_claimed_job(job: ClaimedJob) -> BusinessResult:
    """ExecutionWorker 消费入口：调用既有执行入口并回传业务结果。

    入队与执行之间存在窗口：用户可能停用/删除/重命名任务。执行前复查任务
    仍存在且处于启用态，避免已失效任务被照跑；不复核则返回「跳过」业务结果，
    不算失败、不重试，与旧调度路径「触发时查到未启用即放弃」对齐。

    默认（``durable_execution_enabled``，见 ``runtime_settings``）时，签到运行走
    持久 PulseFlow（每步检查点 + 外部副作用回执 + ``UNCERTAIN`` 熔断）；开关关闭
    或 durable 初始化失败时自动回退原有直接执行链路。
    """
    from backend.services.sign_tasks import get_sign_task_service

    payload = job.payload or {}
    force = bool(payload.get("force", False))
    service = get_sign_task_service()
    try:
        task = await asyncio.to_thread(
            service.get_task, job.task_name, job.account_name
        )
    except Exception:
        task = None
    if task is None or not task.get("enabled", True):
        logger.info(
            "队列作业 %s 执行前复查：任务 %s/%s 不存在或已停用，标记为跳过",
            job.job_id,
            job.account_name,
            job.task_name,
        )
        await asyncio.to_thread(
            _mark_durable_not_executed,
            job,
            reason="task_absent_or_disabled",
        )
        return BusinessResult.ALREADY_DONE

    # durable 开关默认开启；失败时回退旧链路（返回 None 由调用方继续执行）。
    if get_durable_execution_enabled() and job.run_id:
        durable_result = await _run_job_durable(job, service, force=force)
        if durable_result is not None:
            return durable_result
        logger.warning(
            "队列作业 %s durable 执行不可用，回退直接执行 %s/%s",
            job.job_id,
            job.account_name,
            job.task_name,
        )
    return await _run_job_legacy(job, service, force=force)


def _mark_durable_not_executed(job: ClaimedJob, *, reason: str) -> None:
    """任务已失效：best-effort 将持久运行置为 CANCELLED，避免残留 RUNNING 幻影。"""
    if not job.run_id:
        return
    try:
        controller = _durable_controller(job)
        controller.mark_not_executed(reason=reason)
    except Exception:  # noqa: BLE001
        logger.debug("标记 durable 运行为未执行失败（可忽略）", exc_info=True)


def _durable_controller(job: ClaimedJob):
    from backend.services.durable_execution import DurableExecutionController

    # 与队列共享同一会话工厂：测试对 execution_queue_runtime.get_session_local
    # 打桩时 durable 运行也落在同一临时库，避免污染全局数据库。
    return DurableExecutionController(job, session_factory=get_session_local())


async def _run_job_durable(
    job: ClaimedJob, service, *, force: bool
) -> Optional[BusinessResult]:
    """持久引擎路径：prepare -> bind -> 执行 -> conclude。返回 None 表示应回退。"""
    from tg_signer.core.flow_durable_binding import (
        reset_durable_binding,
        set_durable_binding,
    )

    try:
        controller = _durable_controller(job)
        # prepare 内含多次 SQLite 事务；放到线程池避免锁竞争时阻塞事件循环。
        decision = await asyncio.to_thread(controller.prepare)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "队列作业 %s durable prepare 失败（%s），回退直接执行",
            job.job_id,
            exc,
        )
        return None

    if decision == "uncertain":
        return BusinessResult.NEEDS_REVIEW
    if decision == "terminal":
        return (
            BusinessResult.NEEDS_REVIEW
            if await asyncio.to_thread(controller.is_uncertain)
            else BusinessResult.ALREADY_DONE
        )

    binding = controller.binding()
    token = set_durable_binding(binding)
    try:
        result = await service.run_task_with_logs(
            job.account_name,
            job.task_name,
            run_id=job.run_id,
            force=force,
        )
    except JobDeferredError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # 停机竞态必须先于 durable 收尾判定：运行仍在 RUNNING，交给 Worker
        # 以 retryable 失败放回队列，下次启动按检查点续跑。
        _raise_deferred_if_draining(exc)
        concluded = await asyncio.to_thread(controller.conclude_on_exception, exc)
        if concluded is not None:
            return concluded
        raise
    finally:
        reset_durable_binding(token)
    return await asyncio.to_thread(controller.conclude, result)


async def _run_job_legacy(job: ClaimedJob, service, *, force: bool) -> BusinessResult:
    """旧直接执行链路：行为与改造前完全一致。"""
    try:
        result = await service.run_task_with_logs(
            job.account_name,
            job.task_name,
            run_id=job.run_id,
            force=force,
        )
    except RuntimeError as exc:
        # 停机竞态：刚领取的作业尚未开始执行，放回队列等待重启后继续。
        _raise_deferred_if_draining(exc)
        raise
    return _business_result_from_run(result)


def get_execution_queue() -> ExecutionQueue:
    global _queue
    if _queue is None:
        _queue = ExecutionQueue(
            get_session_local(),
            max_queue_depth=DEFAULT_MAX_QUEUE_DEPTH,
            lease_ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
            max_active_per_account=DEFAULT_MAX_ACTIVE_PER_ACCOUNT,
        )
    return _queue


def is_queue_execution_active() -> bool:
    """队列开关开启且 Worker 正在消费时才走队列，否则调度器回退直接执行。"""
    if not get_execution_queue_enabled():
        return False
    worker = _worker
    return worker is not None and worker.is_running()


def runtime_status() -> Dict[str, Any]:
    worker = _worker
    return {
        "enabled": get_execution_queue_enabled(),
        "durable_execution_enabled": get_durable_execution_enabled(),
        "worker_active": bool(worker is not None and worker.is_running()),
        "worker": worker.worker_health() if worker is not None else None,
    }


def start_execution_worker(
    *,
    session_factory: Any = None,
    worker_id: Optional[str] = None,
) -> ExecutionWorker:
    """启动进程内队列 Worker；重复调用返回现有运行实例。"""
    global _queue, _worker

    if _worker is not None and _worker.is_running():
        return _worker

    factory = session_factory or get_session_local()
    if session_factory is not None or _queue is None:
        _queue = ExecutionQueue(
            factory,
            max_queue_depth=DEFAULT_MAX_QUEUE_DEPTH,
            lease_ttl_seconds=DEFAULT_LEASE_TTL_SECONDS,
            max_active_per_account=DEFAULT_MAX_ACTIVE_PER_ACCOUNT,
        )
    queue = _queue
    assert queue is not None
    _worker = ExecutionWorker(
        queue,
        handle_claimed_job,
        worker_id=worker_id,
        max_concurrency=DEFAULT_MAX_CONCURRENCY,
        poll_interval_seconds=DEFAULT_POLL_INTERVAL_SECONDS,
        heartbeat_interval_seconds=DEFAULT_HEARTBEAT_SECONDS,
        reclaim_interval_seconds=DEFAULT_RECLAIM_SECONDS,
    )
    _worker.start()
    logger.info("持久执行队列 Worker 已启动 worker_id=%s", _worker.worker_id)
    return _worker


async def stop_execution_worker(
    *, timeout: float = 15.0, drain: bool = False
) -> Dict[str, int]:
    """停止 Worker；``drain=True`` 时先让在途作业自然完成再退出。"""
    global _queue, _worker

    worker = _worker
    if worker is None:
        return {"cancelled": 0, "remaining": 0}
    result = {"cancelled": 0, "remaining": 0}
    try:
        if drain:
            try:
                result = await worker.drain(timeout=timeout)
            finally:
                # drain 抛错时仍要收尾，避免任务监督器/协程残留。
                await worker.stop(timeout=5.0)
        else:
            result = await worker.stop(timeout=timeout)
    finally:
        if _worker is worker:
            _worker = None
            _queue = None
    logger.info("持久执行队列 Worker 已停止")
    return result


async def pause_execution_worker(*, timeout: float) -> None:
    if _worker is not None:
        await _worker.pause(timeout=timeout)


def resume_execution_worker() -> None:
    if _worker is not None:
        _worker.resume()


def enqueue_task_run(
    *,
    account_name: str,
    task_name: str,
    trigger_source: TriggerSource,
    idempotency_key: str,
    delay_seconds: float = 0.0,
    ttl_seconds: Optional[float] = None,
    force: bool = False,
    payload: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
    config_revision: str = CONFIG_REVISION_UNKNOWN,
    graph_definition: Optional[Dict[str, Any]] = None,
    policy: Optional[Dict[str, Any]] = None,
    create_snapshot: bool = True,
) -> AdmittedJob:
    """准入一次运行：写入持久队列（同一幂等键只保留一个活动作业）。"""
    normalized_revision = normalize_config_revision(config_revision)
    snapshot = None
    if create_snapshot:
        snapshot = build_execution_snapshot(
            run_id=run_id or f"run_{uuid.uuid4().hex[:16]}",
            account_name=account_name,
            task_name=task_name,
            config_revision=normalized_revision,
            graph_definition=graph_definition
            or {"entry": "sign_task", "task_name": task_name},
            policy={
                "force": force,
                "trigger_source": trigger_source.value,
                **(policy or {}),
            },
        )
    body: Dict[str, Any] = {"force": force}
    if payload:
        body.update(payload)
    if normalized_revision:
        body["config_revision"] = normalized_revision
    return get_execution_queue().admit(
        TriggerRequest(
            account_name=account_name,
            task_name=task_name,
            trigger_source=trigger_source,
            idempotency_key=idempotency_key,
            delay_seconds=delay_seconds,
            ttl_seconds=ttl_seconds,
            payload=body,
            snapshot=snapshot,
        )
    )


def enqueue_scheduled_run(
    account_name: str,
    task_name: str,
    *,
    trigger_source: TriggerSource,
    local_date: str,
    config_revision: str = CONFIG_REVISION_UNKNOWN,
    delay_seconds: float = 0.0,
    ttl_seconds: Optional[float] = None,
    force: bool = False,
) -> AdmittedJob:
    """调度触发专用准入：复用既有 Trigger Idempotency Key 语义。"""
    normalized_revision = normalize_config_revision(config_revision)
    idempotency_key = build_trigger_idempotency_key(
        trigger_source=trigger_source,
        account_name=account_name,
        task_name=task_name,
        local_date=local_date,
        config_revision=normalized_revision,
    )
    return enqueue_task_run(
        account_name=account_name,
        task_name=task_name,
        trigger_source=trigger_source,
        idempotency_key=idempotency_key,
        delay_seconds=delay_seconds,
        ttl_seconds=ttl_seconds,
        force=force,
        payload={"local_date": local_date, "force": force},
        config_revision=normalized_revision,
    )


def cancel_queued_for_task(
    account_name: str,
    task_name: str,
    *,
    reason: str = "task_disabled_or_deleted",
    raise_on_error: bool = False,
) -> int:
    """任务停用/删除时取消其未领取的队列作业（best-effort）。

    删除重放要求取消结果可确认，其他调用方在队列表不可用时降级。
    """
    try:
        return get_execution_queue().cancel_queued_for_task(
            account_name=account_name, task_name=task_name, reason=reason
        )
    except Exception as exc:
        if raise_on_error:
            raise
        logger.warning(
            "取消任务 %s/%s 未领取队列作业失败: %s",
            account_name,
            task_name,
            type(exc).__name__,
        )
        return 0


def cancel_queued_for_account(
    account_name: str, *, reason: str = "account_renamed"
) -> int:
    """账号重命名时取消该账号未领取的队列作业（best-effort）。"""
    try:
        return get_execution_queue().cancel_queued_for_account(
            account_name=account_name, reason=reason
        )
    except Exception as exc:
        logger.warning("取消账号 %s 未领取队列作业失败: %s", account_name, exc)
        return 0


def prune_execution_history(*, retention_days: int = 30, limit: int = 5000) -> int:
    """删除过期的终态队列记录，控制长期运行时表体积。"""
    cutoff = time.time() - max(1, int(retention_days)) * 86400
    return get_execution_queue().prune_terminal(cutoff, limit=limit)


def reset_execution_queue_runtime() -> None:
    """测试辅助：清空进程内单例（不停止已启动任务）。"""
    global _queue, _worker
    _queue = None
    _worker = None
