from __future__ import annotations

import asyncio
import logging
import random
import threading
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from tzlocal import get_localzone

if TYPE_CHECKING:
    from backend.services.sign_tasks import SignTaskService, TaskConfigScan

scheduler: AsyncIOScheduler | None = None
_ADAPTIVE_NEXT_RUNS: dict[str, datetime] = {}
_RANGE_COMPENSATION_RUNS: dict[str, datetime] = {}
# 启动补跑:等待调度器/账号就绪后再检查,且每个进程只做一次
STARTUP_CATCH_UP_DELAY_SECONDS = 10.0
# 队列 range 作业的最小存活余量：随机延迟被截断到窗口末端（或迟到触发）时，
# 若 ttl 归零，作业会在可领取的同一瞬间被判过期而永远不执行；保留一小段
# 领取余量，与旧路径「睡到窗口末端后执行」的行为对齐。
RANGE_QUEUE_EDGE_TTL_SECONDS = 60.0
_CATCH_UP_STARTED = False
_SYNC_JOBS_LOCK = asyncio.Lock()
_SYNC_SCAN_LOCK = threading.Lock()
_JOB_MUTATION_LOCK = threading.RLock()
_SYNC_JOB_CHANGES: set[str] | None = None


async def drain_pending_jobs(*, timeout: float) -> None:
    """等待已提交到 APScheduler 执行器的作业完成。"""
    if scheduler is None:
        return
    # APScheduler 3 未提供读取在途作业的公共接口。
    pending = set()
    for executor in scheduler._executors.values():
        pending.update(getattr(executor, "_pending_futures", set()))
    if pending:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=timeout
        )


def _parse_clock_time(value: str):
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(value, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"Invalid clock time: {value}")


def _read_configured_timezone_name() -> str:
    """读取配置的时区名称（Web UI 全局设置优先，回退环境变量）；未配置返回空串。"""
    try:
        from backend.core.config import get_settings
        from backend.services.config import get_config_service

        saved_settings = get_config_service().get_global_settings()
        return str(saved_settings.get("timezone") or get_settings().timezone or "")
    except Exception as exc:
        logging.getLogger("backend.scheduler").debug(
            "读取全局时区配置失败，使用调度器默认时区: %s", exc
        )
        return ""


def _resolve_scheduler_timezone():
    """解析调度器使用的时区（Web UI 全局设置优先，回退环境变量）；失败返回 None。"""
    tz_name = _read_configured_timezone_name()
    if not tz_name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception as exc:
        logging.getLogger("backend.scheduler").debug(
            "解析调度器时区失败，使用本地时区: %s", exc
        )
        return None


def sign_task_calendar_timezone():
    """读取签到任务调度当前使用的时区。"""
    return (
        _resolve_scheduler_timezone()
        or getattr(scheduler, "timezone", None)
        or get_localzone()
    )


def create_cron_trigger(
    cron_str: str, timezone: str = "", jitter: int = 0
) -> CronTrigger:
    """自动解析格式并创建 CronTrigger，支持 5位和6位 cron 表达式以及 HH:MM 或 HH:MM:SS。"""
    if ":" in cron_str:
        parts = cron_str.split(":")
        try:
            if len(parts) == 2:
                hour, minute = parts
                cron_str = f"0 {int(minute)} {int(hour)} * * *"
            elif len(parts) == 3:
                hour, minute, second = parts
                cron_str = f"{int(second)} {int(minute)} {int(hour)} * * *"
        except ValueError as exc:
            logging.getLogger("backend.scheduler").debug(
                "clock-time cron parse failed for %r: %s", cron_str, exc
            )

    # 规范化 jitter 数值，防御非法类型与负值
    try:
        jitter_val = max(0, int(jitter or 0))
    except (ValueError, TypeError):
        jitter_val = 0

    # 获取有效时区：优先使用传入参数，否则从全局配置回退到环境变量
    tz = timezone or _read_configured_timezone_name()
    if tz:
        try:
            ZoneInfo(tz)
        except Exception:
            tz = ""

    parts = cron_str.split()
    if len(parts) == 6:
        trigger = CronTrigger(
            second=parts[0],
            minute=parts[1],
            hour=parts[2],
            day=parts[3],
            month=parts[4],
            day_of_week=parts[5],
            timezone=tz or None,
            jitter=jitter_val if jitter_val > 0 else None,
        )
        return trigger
    trigger = CronTrigger.from_crontab(cron_str, timezone=tz or None)
    if jitter_val > 0:
        trigger.jitter = jitter_val
    return trigger


def _get_range_window(
    range_start_str: str,
    range_end_str: str,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """计算当前时刻对应的 range 时间窗口 [start_dt, end_dt)"""
    try:
        start_time = _parse_clock_time(range_start_str)
        end_time = _parse_clock_time(range_end_str)
    except Exception:
        return None

    start_dt = now.replace(
        hour=start_time.hour,
        minute=start_time.minute,
        second=start_time.second,
        microsecond=0,
    )
    end_dt = now.replace(
        hour=end_time.hour,
        minute=end_time.minute,
        second=end_time.second,
        microsecond=0,
    )

    if end_dt <= start_dt:
        # 跨天窗口（例如 22:00 到 06:00）
        if now < end_dt:
            # 凌晨时段，窗口始于前一天
            start_dt -= timedelta(days=1)
        else:
            # 夜间时段，窗口延续到次日
            end_dt += timedelta(days=1)

    return start_dt, end_dt


def _resolve_range_delay_seconds(
    task_config: dict[str, Any], tz: ZoneInfo | None
) -> tuple[float, float | None]:
    """计算 range 模式本次随机延迟与窗口剩余秒数。

    返回 ``(delay_seconds, remaining_seconds)``；配置缺失/解析失败时返回
    ``(0.0, None)`` 并记录日志，保持原有「立即执行」兜底语义。延迟截断到
    窗口剩余时间，跨午夜与 DST 由 ``_get_range_window`` 统一处理。
    """
    range_start_str = task_config.get("range_start")
    range_end_str = task_config.get("range_end")
    if not range_start_str or not range_end_str:
        return 0.0, None

    logger = logging.getLogger("backend.scheduler")
    try:
        now = datetime.now(tz) if tz is not None else datetime.now()
        window = _get_range_window(range_start_str, range_end_str, now)
        if window is None:
            raise ValueError(f"无法解析时间段 {range_start_str}-{range_end_str}")
        start_dt, end_dt = window
        total_seconds = (end_dt - start_dt).total_seconds()
        if total_seconds <= 0:
            return 0.0, None
        remaining = max(0.0, (end_dt - now).total_seconds())
        delay_seconds = min(random.uniform(0, total_seconds), remaining)
        logger.debug(
            "Scheduler: 设置为随机时间段模式 (%s - %s)，将随机等待 %d 秒 (%.2f 分钟)",
            range_start_str,
            range_end_str,
            int(delay_seconds),
            delay_seconds / 60,
        )
        return delay_seconds, remaining
    except (ValueError, KeyError, TypeError) as exc:
        logger.error(
            "Scheduler: 计算随机时间段延迟失败 (%s-%s): %s，将立即执行",
            range_start_str,
            range_end_str,
            exc,
            exc_info=True,
        )
        return 0.0, None


def _daily_terminal_failure_recorded(
    last_run: Any, *, now: datetime, tz: ZoneInfo | None
) -> bool:
    """依据持久化历史阻止当天再次调度；不把业务失败记为成功。"""
    from tg_signer.reply_settings import is_daily_terminal_failure

    if not isinstance(last_run, dict) or last_run.get("success") is True:
        return False
    raw_time = last_run.get("time") or last_run.get("created_at")
    if not raw_time:
        return False
    try:
        ran_at = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
        if tz is not None:
            ran_at = (
                ran_at.astimezone(tz) if ran_at.tzinfo else ran_at.replace(tzinfo=tz)
            )
        elif ran_at.tzinfo is not None and now.tzinfo is None:
            ran_at = ran_at.astimezone().replace(tzinfo=None)
        if ran_at.date() != now.date():
            return False
    except (ValueError, TypeError):
        return False
    messages = [
        str(last_run.get(key) or "")
        for key in ("message", "last_target_message", "bot_message")
    ]
    logs = last_run.get("flow_logs")
    if isinstance(logs, list):
        messages.extend(str(line) for line in logs)
    return any(is_daily_terminal_failure(text) for text in messages)


def _compute_range_task_compensation(
    task_config: dict[str, Any],
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
    *,
    history_loaded: bool = False,
) -> datetime | None:
    """检查 range 模式任务在当前时间窗口内是否需要补偿执行。

    如果当前处于窗口内，且本周期内尚未成功执行，则在剩余时间窗口内随机生成一个执行时间。
    若无需补偿或已执行过，则返回 None。
    """
    if not isinstance(task_config, dict):
        return None
    if task_config.get("execution_mode") != "range":
        return None

    range_start_str = task_config.get("range_start")
    range_end_str = task_config.get("range_end")
    if not range_start_str or not range_end_str:
        return None

    if now is None:
        now = datetime.now(tz) if tz is not None else datetime.now()

    window = _get_range_window(range_start_str, range_end_str, now)
    if not window:
        return None
    start_dt, end_dt = window

    # 当前不在时间窗口内，无需补偿（由常规 CronTrigger 在窗口起点触发）
    if not (start_dt <= now < end_dt):
        return None

    # 如果已有等待执行的 oneshot job，无需再计算补偿避免重复
    task_name = str(task_config.get("name") or "").strip()
    account_name = str(task_config.get("account_name") or "").strip()
    if scheduler and scheduler.running and task_name and account_name:
        oneshot_prefix = f"range-oneshot-{account_name}-{task_name}-"
        for j in scheduler.get_jobs():
            if str(j.id or "").startswith(oneshot_prefix):
                return None

    # 检查是否已在当前窗口内成功执行过
    last_run = task_config.get("last_run")
    if not history_loaded and not isinstance(last_run, dict):
        try:
            from backend.services.sign_tasks import get_sign_task_service

            svc = get_sign_task_service()
            task_name = str(task_config.get("name") or "")
            account_name = str(task_config.get("account_name") or "")
            if svc.get_task_storage_mode() == "orm":
                task = svc.get_task(task_name, account_name or None)
                last_run = (task or {}).get("last_run")
            else:
                task_dir = svc._resolve_task_dir(task_name, account_name or None)
                last_run = svc._get_last_run_info(task_dir, account_name)
        except Exception:
            last_run = None

    if _daily_terminal_failure_recorded(last_run, now=now, tz=tz):
        return None

    if isinstance(last_run, dict) and last_run.get("time"):
        try:
            last_run_str = str(last_run["time"]).strip()
            if last_run_str.endswith("Z"):
                last_run_str = last_run_str[:-1] + "+00:00"
            last_run_dt = datetime.fromisoformat(last_run_str)
            if last_run_dt.tzinfo is not None and tz is not None:
                last_run_dt = last_run_dt.astimezone(tz)
            elif last_run_dt.tzinfo is None and tz is not None:
                last_run_dt = last_run_dt.replace(tzinfo=tz)

            # 如果本周期内已经有成功执行记录，则不补偿
            if last_run_dt >= start_dt and last_run.get("success") is True:
                return None
        except Exception:
            pass

    # 计算窗口剩余秒数并在剩余时间内生成随机延迟
    remaining_seconds = max(0.0, (end_dt - now).total_seconds())
    if remaining_seconds <= 15.0:
        delay_seconds = min(2.0, remaining_seconds)
    else:
        max_delay = max(5.0, remaining_seconds - 5.0)
        delay_seconds = random.uniform(5.0, max_delay)

    return now + timedelta(seconds=delay_seconds)


def _last_scheduled_fire_time(sign_at: str, *, now: datetime) -> datetime | None:
    """返回 sign_at 今天已经过去的最近一次计划时刻；今天无计划返回 None。"""
    tz_str = str(now.tzinfo) if now.tzinfo is not None else ""
    try:
        trigger = create_cron_trigger(str(sign_at), timezone=tz_str)
    except Exception:
        return None

    trigger_tz = getattr(trigger, "timezone", None)
    if trigger_tz is not None and now.tzinfo is None:
        now = now.astimezone(trigger_tz)
    elif trigger_tz is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)

    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    latest: datetime | None = None
    try:
        next_fire = trigger.get_next_fire_time(None, start_of_day)
        # 逐次推进到当前时刻；上限防御每分钟级 cron 造成的过长循环
        for _ in range(10000):
            if next_fire is None or next_fire > now:
                break
            latest = next_fire
            next_fire = trigger.get_next_fire_time(
                next_fire, next_fire + timedelta(seconds=1)
            )
    except Exception:
        return None
    return latest


def _compute_catch_up_tasks(
    svc: Any,
    task_configs: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """挑出「今天本该执行但今天还没有成功记录」的固定定时任务。

    只处理 fixed(cron) 模式；range/listen 的既有补偿与常驻监听不受影响。
    """
    if now is None:
        tz = _resolve_scheduler_timezone() or getattr(scheduler, "timezone", None)
        now = datetime.now(tz) if tz is not None else datetime.now()

    from backend.services.sign_task_daily import task_succeeded_today

    candidates: list[dict[str, Any]] = []
    for task in task_configs or []:
        if not isinstance(task, dict) or not task.get("enabled", True):
            continue
        execution_mode = str(task.get("execution_mode") or "fixed")
        if execution_mode in {"range", "listen"}:
            continue
        task_name = str(task.get("name") or "").strip()
        account_name = str(task.get("account_name") or "").strip()
        sign_at = str(task.get("sign_at") or "").strip()
        if not task_name or not account_name or not sign_at:
            continue

        scheduled_at = _last_scheduled_fire_time(sign_at, now=now)
        # 今天没有已过去的计划时刻 → 不是漏跑
        if scheduled_at is None:
            continue
        # 当日已成功 → 补跑不执行（与 BP-2 执行器去重门同口径）
        if task_succeeded_today(svc, task, task_name, account_name, now=now):
            continue
        candidates.append(
            {
                "name": task_name,
                "account_name": account_name,
                "sign_at": sign_at,
                "execution_mode": execution_mode,
                "scheduled_at": scheduled_at.isoformat(),
            }
        )
    return candidates


def _reload_catch_up_candidate(
    svc: SignTaskService, candidate: dict[str, Any], now: datetime | None
) -> tuple[dict[str, Any], TaskConfigScan] | None:
    scan = svc.scan_one_task_config(candidate["name"], candidate["account_name"])
    if scan is None:
        return None
    (task,) = scan.tasks
    if (
        str(task.get("sign_at") or "").strip() != candidate["sign_at"]
        or str(task.get("execution_mode") or "fixed") != candidate["execution_mode"]
    ):
        return None
    eligible = _compute_catch_up_tasks(svc, scan.tasks, now=now)
    if not eligible:
        return None
    (current,) = eligible
    if any(current[key] != candidate[key] for key in ("name", "account_name")):
        return None
    return current, scan


async def run_startup_catch_up(
    *,
    delay_seconds: float = STARTUP_CATCH_UP_DELAY_SECONDS,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """启动补跑：延迟后补跑今天本该执行但尚未成功的固定定时任务。

    补跑统一走 ``_job_run_sign_task`` → ``run_task_with_logs(force=False)``，
    因此必然经过 BP-2 的当日去重门，不会向已成功的账号重复签到。
    """
    global _CATCH_UP_STARTED

    logger = logging.getLogger("backend.scheduler")
    if _CATCH_UP_STARTED:
        return []
    _CATCH_UP_STARTED = True

    if delay_seconds and delay_seconds > 0:
        await asyncio.sleep(delay_seconds)

    from backend.scheduler.instance_lock import has_scheduler_lock

    if not has_scheduler_lock():
        logger.info("Scheduler: 当前实例未持有调度锁，跳过启动补跑")
        return []

    from backend.services.sign_tasks import get_sign_task_service

    svc = get_sign_task_service()
    try:
        tasks = await asyncio.to_thread(svc.list_tasks, force_refresh=True)
    except Exception:
        logger.exception("Scheduler: 读取签到任务失败，跳过启动补跑")
        return []

    candidates = await asyncio.to_thread(_compute_catch_up_tasks, svc, tasks, now=now)
    if not candidates:
        logger.info("Scheduler: 启动补跑检查完成，无需补跑")
        return []

    ran: list[dict[str, Any]] = []
    for item in candidates:
        try:
            reloaded = await asyncio.to_thread(
                _reload_catch_up_candidate, svc, item, now
            )
            if reloaded is None or not has_scheduler_lock():
                continue
            current, scan = reloaded
            if not scan.matches_disk():
                continue
            logger.info(
                "Scheduler: 启动补跑任务 %s (账号=%s)，依据：今日计划时刻 %s 已过且今日无成功记录",
                item["name"],
                item["account_name"],
                current["scheduled_at"],
            )
            await _job_run_sign_task(item["account_name"], item["name"])
            ran.append(
                {
                    "name": item["name"],
                    "account_name": item["account_name"],
                    "scheduled_at": current["scheduled_at"],
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Scheduler: 启动补跑任务 %s (账号=%s) 失败",
                item["name"],
                item["account_name"],
            )
    return ran


async def _job_run_sign_task(
    account_name: str, task_name: str, is_direct: bool = False
) -> None:
    """运行签到任务的 Job 包装器"""
    from backend.services.sign_tasks import get_sign_task_service

    logger = logging.getLogger("backend.scheduler")
    job_id = f"sign-{account_name}-{task_name}"
    is_compensation = job_id in _RANGE_COMPENSATION_RUNS

    try:
        # 获取任务配置，检查任务有效性与是否启用
        sign_task_service = get_sign_task_service()
        task_config = await asyncio.to_thread(
            sign_task_service.get_task, task_name, account_name
        )
        if not task_config or not task_config.get("enabled", True):
            _RANGE_COMPENSATION_RUNS.pop(job_id, None)
            logger.info(
                "Scheduler: 任务 %s (账号=%s) 不存在或已被禁用，放弃执行",
                task_name,
                account_name,
            )
            return

        tz = _resolve_scheduler_timezone()
        if _daily_terminal_failure_recorded(
            task_config.get("last_run"), now=datetime.now(tz), tz=tz
        ):
            _RANGE_COMPENSATION_RUNS.pop(job_id, None)
            logger.info(
                "Scheduler: 任务 %s (账号=%s) 已收到当天不可继续回复，跳过本次调度",
                task_name,
                account_name,
            )
            return

        if is_compensation or is_direct:
            if is_compensation:
                _RANGE_COMPENSATION_RUNS.pop(job_id, None)
            log_reason = "补偿" if is_compensation else "精准延迟/一次性时间点"
            logger.info(
                "Scheduler: 任务 %s (账号=%s) 处于%s触发，直接执行",
                task_name,
                account_name,
                log_reason,
            )

        logger.info(
            "Scheduler: 正在运行签到任务 %s (账号: %s)", task_name, account_name
        )
        is_range_mode = bool(
            task_config and task_config.get("execution_mode") == "range"
        )
        range_delay_seconds = 0.0
        range_remaining_seconds: float | None = None
        if is_range_mode and not is_compensation and not is_direct:
            range_delay_seconds, range_remaining_seconds = _resolve_range_delay_seconds(
                task_config, tz
            )

        # 持久执行队列：调度只负责准入，Worker 负责执行。开关关闭或 Worker
        # 未运行时保持原有直接执行链路，便于一键回退。
        from backend.infrastructure.queue import TriggerSource
        from backend.services import execution_queue_runtime as queue_runtime
        from tg_signer.semantic.models import normalize_config_revision

        if queue_runtime.is_queue_execution_active():
            if is_compensation:
                trigger_source = TriggerSource.COMPENSATION
            elif is_direct or is_range_mode:
                trigger_source = TriggerSource.RANDOM_WINDOW
            else:
                trigger_source = TriggerSource.SCHEDULED
            if not is_range_mode:
                _ADAPTIVE_NEXT_RUNS.pop(job_id, None)
            local_now = datetime.now(tz) if tz is not None else datetime.now()
            # 队列 expires_at = available_at + ttl；range 模式要求窗口结束后
            # 不再补执行，因此从剩余窗口里扣除随机延迟。延迟被截断到窗口
            # 末端时 ttl 会归零，必须保留最小领取余量，否则作业刚可领取就被
            # ``expire_overdue`` 判为过期，当天漏跑（旧路径会睡到该时刻执行）。
            queue_ttl_seconds = (
                max(
                    RANGE_QUEUE_EDGE_TTL_SECONDS,
                    range_remaining_seconds - range_delay_seconds,
                )
                if range_remaining_seconds is not None
                else None
            )
            try:
                admitted = await asyncio.to_thread(
                    queue_runtime.enqueue_scheduled_run,
                    account_name,
                    task_name,
                    trigger_source=trigger_source,
                    local_date=local_now.strftime("%Y-%m-%d"),
                    config_revision=normalize_config_revision(
                        task_config.get("revision")
                    ),
                    delay_seconds=range_delay_seconds,
                    ttl_seconds=queue_ttl_seconds,
                    force=False,
                )
            except Exception:
                # 入队失败（数据库锁/容量上限等）回退直接执行，避免调度静默丢任务；
                # 入队事务失败时不会留下队列记录，因此不会重复执行。
                logger.exception(
                    "Scheduler: 任务 %s (账号=%s) 入队失败，回退直接执行",
                    task_name,
                    account_name,
                )
                admitted = None
            if admitted is not None:
                logger.info(
                    "Scheduler: 任务 %s (账号=%s) 已入队 job_id=%s created=%s 计划执行=%s",
                    task_name,
                    account_name,
                    admitted.job_id,
                    admitted.created,
                    datetime.fromtimestamp(admitted.available_at).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                )
                return
            logger.warning(
                "Scheduler: 持久执行队列暂不可用，任务 %s (账号=%s) 回退直接执行",
                task_name,
                account_name,
            )

        if range_delay_seconds > 0:
            if range_delay_seconds > 45.0 and scheduler and scheduler.running:
                from apscheduler.jobstores.base import JobLookupError

                oneshot_prefix = f"range-oneshot-{account_name}-{task_name}-"
                for existing_j in scheduler.get_jobs():
                    if str(existing_j.id or "").startswith(oneshot_prefix):
                        try:
                            scheduler.remove_job(existing_j.id)
                        except JobLookupError:
                            pass
                now = datetime.now(tz) if tz is not None else datetime.now()
                one_shot_run_time = now + timedelta(seconds=range_delay_seconds)
                one_shot_id = f"range-oneshot-{account_name}-{task_name}-{int(one_shot_run_time.timestamp())}"
                logger.info(
                    "Scheduler: 任务 %s (账号=%s) 随机时间段延迟较大 (%.1f 秒)，转为 APScheduler 单次触发任务 %s (计划执行: %s)",
                    task_name,
                    account_name,
                    range_delay_seconds,
                    one_shot_id,
                    one_shot_run_time.strftime("%Y-%m-%d %H:%M:%S"),
                )
                scheduler.add_job(
                    _job_run_sign_task,
                    trigger=DateTrigger(run_date=one_shot_run_time, timezone=tz),
                    id=one_shot_id,
                    args=[account_name, task_name, True],
                    replace_existing=True,
                    misfire_grace_time=3600,
                )
                return
            await asyncio.sleep(range_delay_seconds)
        elif task_config and not is_range_mode:
            _ADAPTIVE_NEXT_RUNS.pop(job_id, None)
            # 错峰延迟由 CronTrigger 的 jitter 承担（见 create_cron_trigger），
            # 此处不再重复 sleep，避免实际延迟达到配置上限的两倍

        # run_task_with_logs 是 async 的，我们使用它（service 已在上方获取）。
        # 调度属于非手动触发：当天已成功的账号由执行器跳过，避免重复签到。
        result = await sign_task_service.run_task_with_logs(
            account_name, task_name, force=False
        )
        if result.get("success"):
            logger.info("Scheduler: 任务 %s 执行成功", task_name)
        else:
            logger.error(
                "Scheduler: 任务 %s 执行失败 (账号=%s): %s",
                task_name,
                account_name,
                result.get("error"),
            )
    except asyncio.CancelledError:
        logger.info(
            "Scheduler: 签到任务 %s (账号=%s) 调度执行已被取消",
            task_name,
            account_name,
        )
        raise
    except Exception as e:
        # 顶层兜底：Job 执行入口不能让异常逃逸到调度器导致后续任务被压制
        logger.error(
            "Scheduler: 运行签到任务 %s 失败 (账号=%s): %s",
            task_name,
            account_name,
            e,
            exc_info=True,
        )


async def _job_maintenance() -> None:
    """清理过期运行记录、工件与内存状态，并检查群聊活跃提醒。"""
    logger = logging.getLogger("backend.scheduler")
    try:
        from backend.services.sign_tasks import get_sign_task_service

        sign_service = get_sign_task_service()
        await asyncio.to_thread(sign_service._cleanup_old_logs)
        sign_service._prune_stale_entries()
        # 终态队列记录仅用于诊断与去重，保留 30 天后清理，避免表随触发次数增长。
        from backend.services import execution_queue_runtime

        pruned = await asyncio.to_thread(
            execution_queue_runtime.prune_execution_history
        )
        if pruned:
            logger.info("Maintenance: 已清理 %s 条过期执行队列记录", pruned)
        try:
            from backend.services.run_artifacts import prune_run_artifacts

            pruned_artifacts = await asyncio.to_thread(prune_run_artifacts)
            if pruned_artifacts:
                logger.info("Maintenance: 已清理 %s 个过期运行工件", pruned_artifacts)
        except Exception as artifact_exc:
            logger.warning("Maintenance: 清理运行工件失败（忽略）: %s", artifact_exc)
    except Exception as exc:
        logger.warning("Maintenance job failed: %s", exc, exc_info=True)

    try:
        from backend.services.durable_execution import prune_durable_run_history

        pruned_runs = await asyncio.to_thread(prune_durable_run_history)
        if pruned_runs:
            logger.info("Maintenance: 已清理 %s 条过期持久运行记录", pruned_runs)
    except Exception as exc:
        logger.warning("Maintenance: 清理持久运行记录失败: %s", exc, exc_info=True)

    await _job_group_reply_reminders()


async def _job_group_reply_reminders() -> None:
    """维护时段落在通知静默窗口内时，仅延后本次提醒检查。"""
    try:
        from backend.services.ai_group_reply_reminders import (
            check_ai_group_reply_reminders,
        )
        from backend.services.config import get_config_service
        from backend.services.push_notifications import is_in_quiet_hours
        from backend.services.sign_tasks import get_sign_task_service
        from backend.utils.time import utc_now
        from backend.utils.time_window import parse_hhmm, resolve_tz

        settings = await asyncio.to_thread(get_config_service().get_global_settings)
        now = utc_now()
        if is_in_quiet_hours(settings, now):
            end = parse_hhmm(settings.get("telegram_bot_quiet_hours_end") or "07:00")
            if scheduler is not None and end is not None:
                tz = resolve_tz(settings.get("timezone"))
                local_now = now.astimezone(tz)
                run_at = datetime.combine(local_now.date(), end, tz)
                if run_at <= local_now:
                    run_at += timedelta(days=1)
                scheduler.add_job(
                    _job_group_reply_reminders,
                    trigger=DateTrigger(run_date=run_at, timezone=tz),
                    id="system-group-reply-reminders",
                    replace_existing=True,
                    max_instances=1,
                )
            return
        sign_service = get_sign_task_service()
        tasks = await sign_service.alist_tasks()
        await check_ai_group_reply_reminders(sign_service.workdir, tasks, settings)
    except Exception as exc:
        logging.getLogger("backend.scheduler").warning(
            "Maintenance: 群聊活跃提醒检查失败 (%s)", type(exc).__name__
        )


async def _job_device_keepalive() -> None:
    """定期保活 Telegram 授权设备/会话，避免长期不活跃被自动踢下线。"""
    logger = logging.getLogger("backend.scheduler")
    try:
        from backend.services.device_keepalive import get_device_keepalive_service

        result = await get_device_keepalive_service().run_due()
        logger.info(
            "Device keepalive finished: checked=%s ok=%s skipped=%s failed=%s",
            result.get("checked"),
            result.get("kept_alive"),
            result.get("skipped"),
            result.get("failed"),
        )
    except Exception as exc:
        # 顶层兜底：保活 Job 失败不能阻塞调度器
        logger.error("设备保活任务失败: %s", exc, exc_info=True)


async def _job_auto_backup() -> None:
    """按全局设置执行自动备份。"""
    from pathlib import Path

    logger = logging.getLogger("backend.scheduler")
    cfg: dict = {}
    try:
        from backend.core.config import get_settings
        from backend.services.backup_archive import (
            auto_backup_keep,
            run_auto_backup,
            should_run_auto_backup,
        )
        from backend.services.config import get_config_service
        from backend.services.push_notifications import (
            send_auto_backup_failure_notification,
        )

        cfg = get_config_service().get_global_settings()
        if not should_run_auto_backup(cfg):
            return
        data_dir = Path(get_settings().resolve_base_dir())
        # 打包 + 远端上传均为同步阻塞操作，放入线程池避免冻结事件循环
        # （数据目录大时打包可能耗时数十秒，阻塞期间 API/SSE/调度全部停摆）
        result = await asyncio.to_thread(
            run_auto_backup,
            data_dir,
            keep=auto_backup_keep(cfg),
            webdav_settings=cfg,
            backup_target=str(cfg.get("backup_target") or "auto"),
            encrypt=True,
        )
        wd = result.get("webdav") or {}
        logger.info(
            "Auto backup finished: path=%s size=%s pruned=%s remote_pruned=%s "
            "local_removed=%s webdav=%s webdav_error=%s",
            result.get("path"),
            result.get("size_bytes"),
            result.get("pruned"),
            result.get("remote_pruned"),
            result.get("local_removed"),
            wd.get("success"),
            wd.get("error"),
        )
        # 打包失败，或配置了 WebDAV 但上传失败 → 通知
        fail_reasons = []
        if not result.get("success"):
            fail_reasons.append(str(result.get("error") or "备份打包失败"))
        if wd and wd.get("success") is False:
            fail_reasons.append(f"WebDAV 上传失败: {wd.get('error')}")
        fail_reason = "；".join(fail_reasons)
        if fail_reason:
            await send_auto_backup_failure_notification(
                cfg,
                error=fail_reason,
                detail=f"path={result.get('path') or '-'}",
            )
    except Exception as exc:
        # 顶层兜底：自动备份 Job 失败不能阻塞调度器，但要推送告警
        logger.error("自动备份任务失败: %s", exc, exc_info=True)
        try:
            from backend.services.push_notifications import (
                send_auto_backup_failure_notification,
            )

            if cfg:
                await send_auto_backup_failure_notification(
                    cfg, error=str(exc), detail="scheduler exception"
                )
        except Exception:
            logger.exception("自动备份失败通知也发送失败")


def _sync_auto_backup_job(cfg: dict[str, Any]) -> None:
    """根据全局设置注册/移除自动备份 interval job。"""
    global scheduler
    if scheduler is None:
        return

    from apscheduler.jobstores.base import JobLookupError
    from apscheduler.triggers.interval import IntervalTrigger

    logger = logging.getLogger("backend.scheduler")
    job_id = "system-auto-backup"
    try:
        from backend.services.backup_archive import (
            auto_backup_interval_hours,
            should_run_auto_backup,
        )

        if should_run_auto_backup(cfg):
            hours = auto_backup_interval_hours(cfg)
            scheduler.add_job(
                _job_auto_backup,
                trigger=IntervalTrigger(hours=hours),
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            logger.info("自动备份任务已注册：每 %s 小时", hours)
        else:
            try:
                scheduler.remove_job(job_id)
            except JobLookupError:
                # job 不存在时静默忽略
                pass
    except (ImportError, AttributeError, ValueError, KeyError, RuntimeError) as exc:
        logger.warning("同步自动备份任务失败: %s", exc)
    except Exception:
        # 兜底：未知异常不阻塞 sync 流程，记录完整堆栈便于排障
        logger.exception("同步自动备份任务发生未知异常")


async def sync_jobs() -> None:
    """串行加载和应用调度快照，避免旧扫描结果覆盖后续同步。"""
    async with _SYNC_JOBS_LOCK:
        await _sync_jobs()


def _load_sign_tasks_for_sync() -> tuple[SignTaskService, TaskConfigScan | None]:
    from backend.services.sign_tasks import get_sign_task_service

    service = get_sign_task_service()
    service._expand_wildcard_tasks()
    return service, service.scan_task_configs()


def _scan_sign_tasks() -> tuple[SignTaskService, TaskConfigScan | None]:
    # 取消等待者不会停止已开始的线程，下一次同步仍须等待本次扫描退出。
    with _SYNC_SCAN_LOCK:
        return _load_sign_tasks_for_sync()


def _job_schedule_snapshot(active_scheduler: AsyncIOScheduler) -> dict[str, tuple]:
    # MemoryJobStore 返回原 Job，reschedule/modify 会就地替换其调度字段。
    return {
        job.id: (job, job.trigger, getattr(job, "next_run_time", None))
        for job in active_scheduler.get_jobs()
    }


def _note_job_change(job_id: str) -> None:
    # 只追踪当前扫描期间的变更，已删除任务的标识无需长期保留。
    if _SYNC_JOB_CHANGES is not None:
        _SYNC_JOB_CHANGES.add(job_id)


async def _sync_jobs() -> None:
    global _SYNC_JOB_CHANGES

    if scheduler is None:
        return

    # 每次同步时检查时区是否变更，运行时无法直接修改调度器时区，仅记录日志
    from apscheduler.jobstores.base import JobLookupError

    from backend.scheduler.instance_lock import has_scheduler_lock
    from backend.services.sign_tasks import TASK_CONFIG_SCAN_ATTEMPTS

    _tz_logger = logging.getLogger("backend.scheduler")
    if not has_scheduler_lock():
        # 无锁副本：移除业务 job，避免误调度
        if getattr(scheduler, "running", False):
            for job in list(scheduler.get_jobs()):
                jid = str(job.id or "")
                if jid.startswith("sign-"):
                    try:
                        scheduler.remove_job(jid)
                    except JobLookupError:
                        # job 已被移除，静默忽略
                        pass
        _tz_logger.info("本进程未持有调度锁，已跳过业务任务同步")
        return
    active_scheduler = scheduler
    desired_tz = ""
    try:
        from backend.core.config import get_settings
        from backend.services.config import get_config_service

        saved_settings = await asyncio.to_thread(
            get_config_service().get_global_settings
        )
        if scheduler is not active_scheduler or not has_scheduler_lock():
            return
        saved_tz = saved_settings.get("timezone")
        desired_tz = saved_tz or get_settings().timezone
        scheduler_tz = str(getattr(scheduler, "timezone", ""))
        if desired_tz and desired_tz != scheduler_tz:
            _tz_logger.info(
                "时区已变更 (%s → %s)，将在下次调度器重启后生效",
                scheduler_tz,
                desired_tz,
            )
        _sync_auto_backup_job(saved_settings)
    except (ImportError, AttributeError, ValueError, KeyError) as e:
        _tz_logger.warning("时区变更检测失败: %s", e)
    except Exception:
        _tz_logger.exception("时区变更检测发生未知异常")

    if scheduler is not active_scheduler or not has_scheduler_lock():
        return
    changed_ids: set[str] = set()
    with _JOB_MUTATION_LOCK:
        jobs_before_scan = _job_schedule_snapshot(active_scheduler)
        _SYNC_JOB_CHANGES = changed_ids
    try:
        for _ in range(TASK_CONFIG_SCAN_ATTEMPTS):
            service, scan = await asyncio.to_thread(_scan_sign_tasks)
            with _JOB_MUTATION_LOCK:
                if scheduler is not active_scheduler or not has_scheduler_lock():
                    return
                if scan is None or not service.accept_task_config_scan(scan):
                    continue
                jobs_after_scan = _job_schedule_snapshot(active_scheduler)
                changed_ids.update(jobs_before_scan.keys() - jobs_after_scan.keys())
                for job_id, current in jobs_after_scan.items():
                    previous = jobs_before_scan.get(job_id)
                    if (
                        previous is None
                        or previous[0] is not current[0]
                        or previous[1:] != current[1:]
                    ):
                        changed_ids.add(job_id)
                schedule_failures = _apply_sign_task_snapshot(
                    active_scheduler,
                    scan.tasks,
                    jobs_after_scan.keys(),
                    changed_ids,
                    desired_tz,
                )
                service.set_scheduler_sync_failures(schedule_failures)
                return
        _tz_logger.debug("任务配置在扫描期间持续变更，延后调度同步")
    finally:
        with _JOB_MUTATION_LOCK:
            if _SYNC_JOB_CHANGES is changed_ids:
                _SYNC_JOB_CHANGES = None


def _apply_sign_task_snapshot(
    scheduler: AsyncIOScheduler,
    sign_tasks: list[dict[str, Any]],
    job_ids: Collection[str],
    changed_ids: set[str],
    desired_tz: str,
) -> list[dict[str, str]]:
    from apscheduler.jobstores.base import JobLookupError

    from backend.utils.time import utc_now_iso

    existing_ids = {job_id for job_id in job_ids if job_id.startswith("sign-")}
    desired_ids = set()
    schedule_failures: list[dict[str, str]] = []

    for st in sign_tasks:
        account_name = str(st.get("account_name") or "").strip()
        task_name = str(st.get("name") or "").strip()
        if not account_name or not task_name:
            # 只记录缺失的标识，不打印完整任务 dict（可能含账号等敏感配置）
            logging.getLogger("backend.scheduler").warning(
                "跳过缺少 账号/任务名 的签到任务调度 (account=%r name=%r)",
                st.get("account_name"),
                st.get("name"),
            )
            continue

        job_id = f"sign-{account_name}-{task_name}"
        desired_ids.add(job_id)
        if job_id in changed_ids:
            continue

        if not st.get("enabled", True):
            if job_id in existing_ids:
                try:
                    scheduler.remove_job(job_id)
                except JobLookupError:
                    # 并发 sync 下 job 可能已被其他协程移除，静默忽略
                    pass
            continue

        if st.get("execution_mode") == "listen":
            if job_id in existing_ids:
                try:
                    scheduler.remove_job(job_id)
                except JobLookupError:
                    pass
            continue

        try:
            jitter = int(st.get("jitter_seconds") or 0)
            trigger = create_cron_trigger(
                st["sign_at"], timezone=desired_tz, jitter=jitter
            )
            if st.get("execution_mode") == "range" and st.get("range_start"):
                trigger = create_cron_trigger(st["range_start"], timezone=desired_tz)

            if job_id in existing_ids:
                scheduler.reschedule_job(job_id, trigger=trigger)
            else:
                scheduler.add_job(
                    _job_run_sign_task,
                    trigger=trigger,
                    id=job_id,
                    args=[account_name, task_name],
                    replace_existing=True,
                )

            if job_id in _ADAPTIVE_NEXT_RUNS:
                target_dt = _ADAPTIVE_NEXT_RUNS[job_id]
                now_dt = (
                    datetime.now(target_dt.tzinfo)
                    if target_dt.tzinfo
                    else datetime.now()
                )
                if target_dt > now_dt:
                    job = scheduler.get_job(job_id)
                    if job:
                        job.modify(next_run_time=target_dt)
                else:
                    _ADAPTIVE_NEXT_RUNS.pop(job_id, None)
            elif st.get("execution_mode") == "range":
                tz = (
                    getattr(scheduler, "timezone", None)
                    or _resolve_scheduler_timezone()
                )
                oneshot_prefix = f"range-oneshot-{account_name}-{task_name}-"
                has_pending_oneshot = any(
                    str(j.id or "").startswith(oneshot_prefix)
                    for j in scheduler.get_jobs()
                )
                if has_pending_oneshot:
                    pass
                elif job_id in _RANGE_COMPENSATION_RUNS:
                    target_dt = _RANGE_COMPENSATION_RUNS[job_id]
                    now_dt = (
                        datetime.now(target_dt.tzinfo)
                        if target_dt.tzinfo
                        else datetime.now()
                    )
                    if target_dt > now_dt:
                        job = scheduler.get_job(job_id)
                        if job:
                            job.modify(next_run_time=target_dt)
                    else:
                        _RANGE_COMPENSATION_RUNS.pop(job_id, None)
                else:
                    comp_dt = _compute_range_task_compensation(
                        st, tz=tz, history_loaded=True
                    )
                    if comp_dt:
                        _RANGE_COMPENSATION_RUNS[job_id] = comp_dt
                        job = scheduler.get_job(job_id)
                        if job:
                            job.modify(next_run_time=comp_dt)
                            logging.getLogger("backend.scheduler").info(
                                "Scheduler: 任务 %s (账号=%s) 处于时间段窗口内且今日未成功执行，已安排补偿执行: %s",
                                task_name,
                                account_name,
                                comp_dt,
                            )
        except (ValueError, KeyError, RuntimeError) as e:
            logging.getLogger("backend.scheduler").warning(
                "Error scheduling sign task %s: %s", task_name, e
            )
            schedule_failures.append(
                {
                    "task_name": task_name,
                    "account_name": account_name,
                    "error": f"{type(e).__name__}: {e}",
                    "detected_at": utc_now_iso(),
                }
            )
        except Exception as e:
            logging.getLogger("backend.scheduler").exception(
                "调度签到任务 %s 发生未知异常", task_name
            )
            schedule_failures.append(
                {
                    "task_name": task_name,
                    "account_name": account_name,
                    "error": f"{type(e).__name__}: {e}",
                    "detected_at": utc_now_iso(),
                }
            )

    # remove obsolete jobs
    for job_id in existing_ids - desired_ids - changed_ids:
        try:
            scheduler.remove_job(job_id)
        except JobLookupError:
            # 并发 sync 下 job 可能已被其他协程移除，静默忽略
            pass

    # 清理已禁用或非 Range 模式任务遗留的一次回调 job
    active_range_prefixes = {
        f"range-oneshot-{st.get('account_name')}-{st.get('name')}-"
        for st in sign_tasks
        if st.get("enabled", True) and st.get("execution_mode") == "range"
    }
    active_range_prefixes.update(
        f"range-oneshot-{job_id.removeprefix('sign-')}-"
        for job_id in changed_ids
        if job_id.startswith("sign-")
    )
    for j in scheduler.get_jobs():
        jid = str(j.id or "")
        if jid.startswith("range-oneshot-") and jid not in changed_ids:
            if not any(jid.startswith(p) for p in active_range_prefixes):
                try:
                    scheduler.remove_job(jid)
                except JobLookupError:
                    pass

    return schedule_failures


async def init_scheduler(sync_on_startup: bool = True) -> AsyncIOScheduler:
    global scheduler
    if scheduler is None:
        from backend.core.config import get_settings
        from backend.scheduler.instance_lock import try_acquire_scheduler_lock
        from backend.services.config import get_config_service

        settings = get_settings()
        job_defaults = {
            "misfire_grace_time": 3600,
            "coalesce": True,
            "max_instances": 10,
        }
        try:
            saved_settings = await asyncio.to_thread(
                get_config_service().get_global_settings
            )
            saved_tz = saved_settings.get("timezone")
            tz = saved_tz or settings.timezone
        except Exception:
            saved_settings = {}
            tz = settings.timezone

        # 等待读取设置时，另一初始化调用可能已经创建了调度器。
        if scheduler is not None:
            return scheduler

        # 尝试抢占调度锁（单实例运行）
        has_lock = try_acquire_scheduler_lock()
        if not has_lock:
            logging.getLogger("backend.scheduler").warning(
                "当前实例未获取到调度锁，将以只读/备用模式运行调度器（不执行实际调度）"
            )
            scheduler = AsyncIOScheduler(timezone=tz, job_defaults=job_defaults)
            scheduler.start()
            return scheduler

        scheduler = AsyncIOScheduler(timezone=tz, job_defaults=job_defaults)
        scheduler.start()

        # 添加每日维护任务（清理签到历史等）
        scheduler.add_job(
            _job_maintenance,
            trigger=CronTrigger.from_crontab("0 4 * * *"),
            id="system-maintenance",
            replace_existing=True,
            max_instances=1,
        )

        # 添加每日凌晨 3:30 执行的设备保活任务
        scheduler.add_job(
            _job_device_keepalive,
            trigger=CronTrigger.from_crontab("30 3 * * *"),
            id="system-device-keepalive",
            replace_existing=True,
        )

        _sync_auto_backup_job(saved_settings)

        if sync_on_startup:
            await sync_jobs()
    return scheduler


def shutdown_scheduler(*, release_lock: bool = True) -> None:
    global scheduler, _SYNC_JOBS_LOCK
    if scheduler:
        try:
            if getattr(scheduler, "running", False):
                scheduler.shutdown(wait=False)
        except RuntimeError as exc:
            # 调度器已停止或未运行时静默忽略
            logging.getLogger("backend.scheduler").debug(
                "调度器关闭时已停止运行: %s", exc
            )
        except Exception:
            logging.getLogger("backend.scheduler").exception("调度器关闭发生未知异常")
        scheduler = None
        _SYNC_JOBS_LOCK = asyncio.Lock()
    if release_lock:
        try:
            from backend.scheduler.instance_lock import release_scheduler_lock

            release_scheduler_lock()
        except Exception:
            logging.getLogger("backend.scheduler").exception("释放调度锁发生未知异常")
            scheduler = None


def add_or_update_sign_task_job(
    account_name: str,
    task_name: str,
    cron_expression: str,
    enabled: bool = True,
    jitter: int = 0,
) -> None:
    """动态添加或更新签到任务 Job"""
    from backend.scheduler.instance_lock import has_scheduler_lock

    global scheduler
    if not scheduler or not has_scheduler_lock():
        return

    logger = logging.getLogger("backend.scheduler")
    job_id = f"sign-{account_name}-{task_name}"

    if not enabled:
        remove_sign_task_job(account_name, task_name)
        return

    try:
        cron = cron_expression
        trigger = create_cron_trigger(cron, jitter=jitter)

        # 总是使用 replace_existing=True 来覆盖旧的
        with _JOB_MUTATION_LOCK:
            _note_job_change(job_id)
            added_job = scheduler.add_job(
                _job_run_sign_task,
                trigger=trigger,
                id=job_id,
                args=[account_name, task_name],
                replace_existing=True,
            )
        logger.info(
            "Scheduler: 已添加/更新任务 %s -> %s (jitter=%s)", job_id, cron, jitter
        )

        # 检查是否为 range 模式任务且需补偿调度
        try:
            from backend.services.sign_tasks import get_sign_task_service

            task_cfg = get_sign_task_service().get_task(task_name, account_name)
            if task_cfg and task_cfg.get("execution_mode") == "range":
                tz = (
                    getattr(scheduler, "timezone", None)
                    or _resolve_scheduler_timezone()
                )
                comp_dt = _compute_range_task_compensation(task_cfg, tz=tz)
                if comp_dt:
                    with _JOB_MUTATION_LOCK:
                        if scheduler.get_job(job_id) is added_job:
                            _note_job_change(job_id)
                            _RANGE_COMPENSATION_RUNS[job_id] = comp_dt
                            added_job.modify(next_run_time=comp_dt)
                            logger.info(
                                "Scheduler: 动态更新任务 %s (账号=%s) 处于时间段窗口内且未成功执行，已安排补偿执行: %s",
                                task_name,
                                account_name,
                                comp_dt,
                            )
        except Exception as exc:
            logger.debug("Scheduler: 检查任务 %s 补偿异常: %s", job_id, exc)
    except (ValueError, KeyError, RuntimeError) as e:
        logger.error("Scheduler: 添加任务 %s 失败（参数或调度器错误）: %s", job_id, e)
    except Exception:
        logger.exception("Scheduler: 添加任务 %s 发生未知异常", job_id)


def has_sign_task_job(account_name: str, task_name: str) -> bool:
    """该账号下是否仍存在签到任务的调度 Job（含 range 一次性任务）。

    供删除路径做后置条件复验：配置删掉了但 Job 残留会让任务继续触发。
    无调度器或未持锁时返回 False（本实例不负责调度，无从残留）。
    """
    from backend.scheduler.instance_lock import has_scheduler_lock

    global scheduler
    if not scheduler or not has_scheduler_lock():
        return False

    job_id = f"sign-{account_name}-{task_name}"
    try:
        if scheduler.get_job(job_id) is not None:
            return True
        oneshot_prefix = f"range-oneshot-{account_name}-{task_name}-"
        return any(
            str(j.id or "").startswith(oneshot_prefix) for j in scheduler.get_jobs()
        )
    except Exception:
        return False


def remove_sign_task_job(account_name: str, task_name: str) -> None:
    """动态移除签到任务 Job"""
    from apscheduler.jobstores.base import JobLookupError

    from backend.scheduler.instance_lock import has_scheduler_lock

    global scheduler
    if not scheduler or not has_scheduler_lock():
        return

    logger = logging.getLogger("backend.scheduler")
    job_id = f"sign-{account_name}-{task_name}"
    try:
        with _JOB_MUTATION_LOCK:
            # 即使作业本来就不存在，也必须拦住旧快照中的新建操作。
            _note_job_change(job_id)
            _ADAPTIVE_NEXT_RUNS.pop(job_id, None)
            _RANGE_COMPENSATION_RUNS.pop(job_id, None)
            if scheduler.get_job(job_id):
                scheduler.remove_job(job_id)
                logger.info("Scheduler: 已移除任务 %s", job_id)
            oneshot_prefix = f"range-oneshot-{account_name}-{task_name}-"
            for j in scheduler.get_jobs():
                if str(j.id or "").startswith(oneshot_prefix):
                    try:
                        scheduler.remove_job(j.id)
                        logger.info("Scheduler: 已移除一次性任务 %s", j.id)
                    except JobLookupError:
                        pass
    except (JobLookupError, RuntimeError) as e:
        logger.error("Scheduler: 移除任务 %s 失败（调度器状态错误）: %s", job_id, e)
    except Exception:
        logger.exception("Scheduler: 移除任务 %s 发生未知异常", job_id)


def reschedule_sign_task_once(
    account_name: str,
    task_name: str,
    run_at: datetime,
) -> bool:
    """动态修改指定签到任务的下一次触发时间（单次调整，不影响 cron 原定义）。

    Returns:
        bool: True 表示成功调整，False 表示未找到任务或调度器未就绪。
    """
    global scheduler
    if not scheduler:
        return False

    logger = logging.getLogger("backend.scheduler")
    job_id = f"sign-{account_name}-{task_name}"
    try:
        with _JOB_MUTATION_LOCK:
            _note_job_change(job_id)
            _ADAPTIVE_NEXT_RUNS[job_id] = run_at
            job = scheduler.get_job(job_id)
            if job:
                job.modify(next_run_time=run_at)
                logger.info(
                    "Scheduler: 动态调整任务 %s 下次运行时间为: %s", job_id, run_at
                )
                return True
        logger.debug("Scheduler: 未找到任务 %s，无法动态调整运行时间", job_id)
        return False
    except Exception as e:
        logger.warning("Scheduler: 动态调整任务 %s 运行时间失败: %s", job_id, e)
        return False
