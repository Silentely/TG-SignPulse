"""运维调度视图与运行时状态聚合。"""

from __future__ import annotations

import logging
import os
import time
from datetime import timezone
from typing import Any

logger = logging.getLogger("backend.ops")


def get_scheduled_jobs() -> dict[str, Any]:
    """聚合调度角色、任务定义与 APScheduler 作业。"""
    from backend.scheduler import scheduler
    from backend.scheduler.instance_lock import has_scheduler_lock

    lock_held = has_scheduler_lock()
    role = "primary" if lock_held else "replica"

    if scheduler is None:
        return {
            "jobs": [],
            "total": 0,
            "timezone": "",
            "scheduler_role": role,
            "scheduler_lock_held": lock_held,
            "scheduler_initialized": False,
            "authoritative": False,
            "visibility_state": "uninitialized",
        }

    tz = str(getattr(scheduler, "timezone", "") or "")
    if not lock_held:
        return {
            "jobs": [],
            "total": 0,
            "timezone": tz,
            "scheduler_role": "replica",
            "scheduler_lock_held": False,
            "scheduler_initialized": True,
            "authoritative": False,
            "visibility_state": "replica_unavailable",
        }

    task_map: dict[str | tuple[str, str], dict[str, Any]] = {}
    try:
        from backend.services.sign_tasks import get_sign_task_service

        for t in get_sign_task_service().list_tasks():
            acc = str(t.get("account_name") or "")
            nm = str(t.get("name") or "")
            if nm and acc:
                task_map[(acc, nm)] = t
                task_map[f"sign-{acc}-{nm}"] = t
    except Exception as exc:
        logger.debug("预拉取签到任务配置失败: %s", exc)

    jobs_out: list[dict[str, Any]] = []
    for job in scheduler.get_jobs():
        jid = str(job.id or "")
        if jid.startswith("sign-"):
            kind = "sign"
        elif jid.startswith("db-"):
            kind = "legacy_db"
        elif jid.startswith("system-"):
            kind = "system"
        else:
            kind = "other"
        next_run = job.next_run_time
        next_iso = None
        if next_run is not None:
            try:
                if next_run.tzinfo is None:
                    next_iso = next_run.replace(tzinfo=timezone.utc).isoformat()
                else:
                    next_iso = next_run.isoformat()
            except Exception:
                next_iso = str(next_run)

        execution_mode = None
        range_start = None
        range_end = None
        task_name = None
        account_name = None

        if kind == "sign":
            if getattr(job, "args", None) and len(job.args) >= 2:
                account_name = str(job.args[0])
                task_name = str(job.args[1])
            task_info = task_map.get((account_name, task_name)) or task_map.get(jid)
            if task_info:
                execution_mode = task_info.get("execution_mode") or "fixed"
                range_start = task_info.get("range_start")
                range_end = task_info.get("range_end")
                if not task_name:
                    task_name = task_info.get("name")
                if not account_name:
                    account_name = task_info.get("account_name")

        jobs_out.append(
            {
                "id": jid,
                "name": str(getattr(job, "name", None) or jid),
                "next_run_time": next_iso,
                "trigger": str(job.trigger) if job.trigger is not None else "",
                "kind": kind,
                "execution_mode": execution_mode,
                "range_start": range_start,
                "range_end": range_end,
                "task_name": task_name,
                "account_name": account_name,
            }
        )

    jobs_out.sort(key=lambda j: j["next_run_time"] or "9999")
    return {
        "jobs": jobs_out,
        "total": len(jobs_out),
        "timezone": tz,
        "scheduler_role": "primary",
        "scheduler_lock_held": True,
        "scheduler_initialized": True,
        "authoritative": True,
        "visibility_state": "authoritative",
    }


def get_runtime_status(
    *, ready: bool, start_time: float | None, is_sqlite: bool
) -> dict[str, Any]:
    """聚合应用入口提供的就绪状态和后端运行模式。"""
    from backend.scheduler.instance_lock import has_scheduler_lock

    lock_held = has_scheduler_lock()
    uptime_seconds = int(time.time() - start_time) if start_time else 0

    from backend.services.config import get_config_service
    from tg_signer.core.flow_routing import resolve_execution_engine

    global_settings = get_config_service().get_global_settings()
    eng_code, eng_name, eng_src = resolve_execution_engine(
        None, global_engine=global_settings.get("execution_engine")
    )

    return {
        "ready": ready,
        "scheduler_lock_held": lock_held,
        "scheduler_role": "primary" if lock_held else "replica",
        "legacy_tasks_writable": False,
        "legacy_tasks_removed": True,
        "database_is_sqlite": is_sqlite,
        "monitor_shard": os.getenv("APP_MONITOR_SHARD", "") or "",
        "monitor_allowlist": os.getenv("APP_MONITOR_ACCOUNT_ALLOWLIST", "") or "",
        "uptime_seconds": uptime_seconds,
        "execution_engine": eng_code,
        "execution_engine_name": eng_name,
        "execution_engine_source": eng_src,
    }


def record_scheduler_delay(event: Any) -> None:
    """Measure scheduler submission delay relative to the intended due time."""
    if not event.job_id.startswith(("sign-", "range-oneshot-")):
        return

    from tg_signer.runtime import get_runtime_context
    from tg_signer.runtime.diagnostics import Latency

    telemetry = get_runtime_context().telemetry
    now = time.time()
    for scheduled_time in event.scheduled_run_times:
        telemetry.observe(Latency.SCHEDULER, (now - scheduled_time.timestamp()) * 1000)


def get_runtime_diagnostics(
    *, lifecycle: dict[str, Any] | None, telemetry: dict[str, Any] | None
) -> dict[str, Any]:
    """Collect aggregate diagnostics only, excluding task names and error details."""
    from dataclasses import asdict

    import psutil
    from sqlalchemy.exc import SQLAlchemyError

    from backend.core.database import get_session_local
    from backend.infrastructure.persistence.uow import UnitOfWork
    from backend.services.flood_backoff import get_flood_backoff_manager
    from backend.services.sign_history_events import delivery_snapshot
    from tg_signer.core.client import count_connected_clients
    from tg_signer.core.plugins import PluginRegistry
    from tg_signer.runtime.events import get_event_bus

    counters = telemetry["counters"] if telemetry is not None else {}
    queue: dict[str, Any] = {
        "available": False,
        "worker_active": bool(counters.get("execution_workers", 0)),
        "metrics": None,
    }
    try:
        with UnitOfWork(get_session_local()) as uow:
            queue.update(available=True, metrics=uow.queue.metrics_snapshot())
    except SQLAlchemyError as exc:
        # 仅保留异常类型，数据库 URL、SQL 文本和参数均不进入诊断响应或诊断日志。
        logger.warning("读取运行队列指标失败 (%s)", type(exc).__name__)

    if lifecycle is not None:
        lifecycle["components"] = {
            name: component["status"]
            for name, component in lifecycle["components"].items()
        }

    process = psutil.Process()
    cpu_times = process.cpu_times()
    plugins = PluginRegistry.list_plugins()
    latest_results = [
        history[0].success
        for name in plugins
        if (history := PluginRegistry.get_execution_history(name, limit=1))
    ]
    cooling = get_flood_backoff_manager().get_all_cooling_accounts()
    bus = get_event_bus()
    acquisitions = counters.get("telegram_connects", 0) + counters.get(
        "telegram_reuses", 0
    )

    return {
        "lifecycle": lifecycle,
        "telemetry": telemetry,
        "queue": queue,
        "telegram": {
            "connected_clients": count_connected_clients(),
            "cooling_accounts": len(cooling),
            "max_cooldown_seconds": max(
                (info["remaining_seconds"] for info in cooling.values()), default=0
            ),
            "connection_reuse_rate": (
                round(counters["telegram_reuses"] / acquisitions, 4)
                if acquisitions
                else None
            ),
        },
        "events": {
            **asdict(bus.metrics()),
            "queue_backlog": sum(
                item.queue_depth for item in bus.list_subscription_metrics()
            ),
            "sign_history": delivery_snapshot(),
        },
        "plugins": {
            "registered": len(plugins),
            "disabled": sum(not meta.enabled for meta in plugins.values()),
            "latest_execution_succeeded": sum(latest_results),
            "latest_execution_failed": len(latest_results) - sum(latest_results),
        },
        "process": {
            "rss_bytes": process.memory_info().rss,
            "cpu_seconds": round(cpu_times.user + cpu_times.system, 3),
        },
    }
