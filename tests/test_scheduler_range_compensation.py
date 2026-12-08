import asyncio
import threading
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import backend.scheduler as scheduler_mod
from backend.scheduler import (
    _RANGE_COMPENSATION_RUNS,
    _compute_range_task_compensation,
    _get_range_window,
    _job_run_sign_task,
    sync_jobs,
)


def _stub_scan(*tasks):
    from backend.services.sign_tasks import TaskConfigScan

    service = MagicMock()
    service.accept_task_config_scan.return_value = True
    return service, TaskConfigScan(list(tasks), 0, {})


def test_get_range_window_normal():
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 9, 21, 11, 14, 0, tzinfo=tz)
    res = _get_range_window("09:00", "18:00", now)
    assert res is not None
    start_dt, end_dt = res
    assert start_dt == datetime(2026, 9, 21, 9, 0, 0, tzinfo=tz)
    assert end_dt == datetime(2026, 9, 21, 18, 0, 0, tzinfo=tz)


def test_get_range_window_cross_midnight():
    tz = ZoneInfo("Asia/Shanghai")
    # Night before midnight
    now_night = datetime(2026, 9, 21, 23, 30, 0, tzinfo=tz)
    res = _get_range_window("22:00", "06:00", now_night)
    assert res is not None
    start_dt, end_dt = res
    assert start_dt == datetime(2026, 9, 21, 22, 0, 0, tzinfo=tz)
    assert end_dt == datetime(2026, 9, 22, 6, 0, 0, tzinfo=tz)

    # Early morning after midnight
    now_morning = datetime(2026, 9, 22, 3, 30, 0, tzinfo=tz)
    res2 = _get_range_window("22:00", "06:00", now_morning)
    assert res2 is not None
    start_dt2, end_dt2 = res2
    assert start_dt2 == datetime(2026, 9, 21, 22, 0, 0, tzinfo=tz)
    assert end_dt2 == datetime(2026, 9, 22, 6, 0, 0, tzinfo=tz)


def test_compute_range_task_compensation_outside_window():
    tz = ZoneInfo("Asia/Shanghai")
    cfg = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
    }
    # Before window
    now_before = datetime(2026, 9, 21, 8, 30, 0, tzinfo=tz)
    assert _compute_range_task_compensation(cfg, tz=tz, now=now_before) is None

    # After window
    now_after = datetime(2026, 9, 21, 18, 30, 0, tzinfo=tz)
    assert _compute_range_task_compensation(cfg, tz=tz, now=now_after) is None

    # Not range mode
    cfg_fixed = {"execution_mode": "fixed", "sign_at": "09:00"}
    now_mid = datetime(2026, 9, 21, 11, 14, 0, tzinfo=tz)
    assert _compute_range_task_compensation(cfg_fixed, tz=tz, now=now_mid) is None


def test_compute_range_task_compensation_already_succeeded():
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 9, 21, 11, 14, 0, tzinfo=tz)
    # Succeeded at 09:30 today
    cfg = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
        "last_run": {
            "time": "2026-09-21T09:30:00+08:00",
            "success": True,
        },
    }
    assert _compute_range_task_compensation(cfg, tz=tz, now=now) is None


def test_compute_range_task_compensation_not_run_or_failed():
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2026, 9, 21, 11, 14, 0, tzinfo=tz)

    # 1. Not run yet (last run yesterday)
    cfg_yesterday = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
        "last_run": {
            "time": "2026-09-20T14:30:00+08:00",
            "success": True,
        },
    }
    run_at = _compute_range_task_compensation(cfg_yesterday, tz=tz, now=now)
    assert run_at is not None
    assert now <= run_at <= datetime(2026, 9, 21, 18, 0, 0, tzinfo=tz)

    # 2. Failed earlier today in current window
    cfg_failed = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
        "last_run": {
            "time": "2026-09-21T09:42:00+08:00",
            "success": False,
        },
    }
    run_at_failed = _compute_range_task_compensation(cfg_failed, tz=tz, now=now)
    assert run_at_failed is not None
    assert now <= run_at_failed <= datetime(2026, 9, 21, 18, 0, 0, tzinfo=tz)


def test_compute_range_task_compensation_tight_remaining_window():
    tz = ZoneInfo("Asia/Shanghai")
    # 5 seconds remaining before 18:00
    now = datetime(2026, 9, 21, 17, 59, 55, tzinfo=tz)
    cfg = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
    }
    run_at = _compute_range_task_compensation(cfg, tz=tz, now=now)
    assert run_at is not None
    assert (run_at - now).total_seconds() <= 2.0


@pytest.mark.asyncio
async def test_job_run_sign_task_cross_midnight_delay_stays_in_window():
    """跨天窗口在凌晨迟到触发时，随机延迟必须落在窗口内，不得推出 range_end。"""
    _RANGE_COMPENSATION_RUNS.clear()
    tz = ZoneInfo("Asia/Shanghai")
    # 窗口 22:00→06:00，进程在凌晨 03:30 才迟到触发（misfire/重启）
    late_now = datetime(2026, 9, 22, 3, 30, 0, tzinfo=tz)

    mock_service = MagicMock()
    mock_service.get_task.return_value = {
        "name": "night_task",
        "account_name": "acc1",
        "execution_mode": "range",
        "range_start": "22:00",
        "range_end": "06:00",
    }
    mock_service.run_task_with_logs = AsyncMock(return_value={"success": True})

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=mock_service
    ):
        with patch("backend.scheduler._resolve_scheduler_timezone", return_value=tz):
            with patch("backend.scheduler.datetime") as mock_dt:
                mock_dt.now.side_effect = lambda t=None: late_now
                mock_dt.strptime = datetime.strptime
                mock_dt.fromisoformat = datetime.fromisoformat
                with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                    await _job_run_sign_task("acc1", "night_task")

    mock_sleep.assert_awaited_once()
    delay_seconds = mock_sleep.await_args.args[0]
    # 剩余窗口只有 2.5 小时（03:30 → 06:00），延迟不得越过它
    assert 0 <= delay_seconds <= (6 * 3600) - (3.5 * 3600) + 1
    mock_service.run_task_with_logs.assert_awaited_once_with(
        "acc1", "night_task", force=False
    )


@pytest.mark.asyncio
async def test_job_run_sign_task_bypasses_sleep_on_compensation():
    _RANGE_COMPENSATION_RUNS.clear()
    job_id = "sign-acc1-task1"
    _RANGE_COMPENSATION_RUNS[job_id] = datetime.now()

    mock_service = MagicMock()
    mock_service.get_task.return_value = {
        "name": "task1",
        "account_name": "acc1",
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
    }
    mock_service.run_task_with_logs = AsyncMock(return_value={"success": True})

    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=mock_service
    ):
        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await _job_run_sign_task("acc1", "task1")

            # Compensation should pop the job_id
            assert job_id not in _RANGE_COMPENSATION_RUNS
            # asyncio.sleep should NOT be called!
            mock_sleep.assert_not_called()
            # Task was executed
            mock_service.run_task_with_logs.assert_awaited_once_with(
                "acc1", "task1", force=False
            )


@pytest.mark.asyncio
async def test_sync_jobs_schedules_compensation_for_midday_restart():
    import threading

    _RANGE_COMPENSATION_RUNS.clear()
    tz = ZoneInfo("Asia/Shanghai")
    # Midday restart at 11:14
    now = datetime(2026, 9, 21, 11, 14, 0, tzinfo=tz)

    scheduler = AsyncIOScheduler(timezone=tz)
    scheduler_mod.scheduler = scheduler

    mock_service, snapshot = _stub_scan(
        {
            "name": "pixel_task",
            "account_name": "acc1",
            "enabled": True,
            "execution_mode": "range",
            "range_start": "09:00",
            "range_end": "18:00",
            "sign_at": "09:00",
            "last_run": {
                "time": "2026-09-20T10:00:00+08:00",  # run yesterday
                "success": True,
            },
        }
    )
    scan_threads = []

    def scan():
        scan_threads.append(threading.get_ident())
        return snapshot

    mock_service.scan_task_configs.side_effect = scan

    with patch("backend.scheduler.instance_lock.has_scheduler_lock", return_value=True):
        with patch(
            "backend.services.sign_tasks.get_sign_task_service",
            return_value=mock_service,
        ):
            with patch("backend.scheduler.datetime") as mock_dt:
                mock_dt.now.side_effect = lambda t=None: now
                mock_dt.strptime = datetime.strptime
                mock_dt.fromisoformat = datetime.fromisoformat

                await sync_jobs()

    assert scan_threads and scan_threads[0] != threading.get_ident()
    job_id = "sign-acc1-pixel_task"
    assert job_id in _RANGE_COMPENSATION_RUNS
    job = scheduler.get_job(job_id)
    assert job is not None
    # Verify next_run_time was modified to compensation time within today's window
    assert job.next_run_time == _RANGE_COMPENSATION_RUNS[job_id]
    assert now <= job.next_run_time <= datetime(2026, 9, 21, 18, 0, 0, tzinfo=tz)


@pytest.mark.asyncio
async def test_sync_jobs_discards_scan_when_scheduler_replaced(monkeypatch):
    from backend.scheduler import instance_lock

    original = AsyncIOScheduler(timezone="UTC")
    replacement = AsyncIOScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler_mod, "scheduler", original)
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)

    loop = asyncio.get_running_loop()

    def scan():
        loop.call_soon_threadsafe(setattr, scheduler_mod, "scheduler", replacement)
        return _stub_scan({"account_name": "acc", "name": "task", "sign_at": "08:00"})

    monkeypatch.setattr(scheduler_mod, "_load_sign_tasks_for_sync", scan)
    await sync_jobs()

    assert scheduler_mod.scheduler is replacement
    assert original.get_job("sign-acc-task") is None
    assert replacement.get_job("sign-acc-task") is None


@pytest.mark.asyncio
async def test_sync_jobs_preserves_job_updated_during_scan(monkeypatch):
    from backend.scheduler import instance_lock

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_mod, "scheduler", scheduler)
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)
    loop = asyncio.get_running_loop()

    def update_job():
        scheduler.add_job(
            _job_run_sign_task,
            trigger="cron",
            hour=9,
            id="sign-acc-task",
            args=["acc", "task"],
            replace_existing=True,
        )

    def scan():
        loop.call_soon_threadsafe(update_job)
        return _stub_scan({"account_name": "acc", "name": "task", "sign_at": "08:00"})

    try:
        update_job()
        monkeypatch.setattr(scheduler_mod, "_load_sign_tasks_for_sync", scan)
        await sync_jobs()
        assert scheduler.get_job("sign-acc-task").next_run_time.hour == 9
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_sync_jobs_does_not_create_cron_for_task_deleted_during_scan(
    isolated_env, monkeypatch
):
    from backend.scheduler import instance_lock
    from backend.services.sign_tasks import SignTaskService

    monkeypatch.setattr(scheduler_mod, "scheduler", None)
    service = SignTaskService()
    service.create_task(task_name="task", account_name="acc", sign_at="08:00", chats=[])

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_mod, "scheduler", scheduler)
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)
    loop = asyncio.get_running_loop()
    scan_read = asyncio.Event()
    release_scan = threading.Event()

    def scan():
        snapshot = service.scan_task_configs()
        loop.call_soon_threadsafe(scan_read.set)
        assert release_scan.wait(5)
        return service, snapshot

    monkeypatch.setattr(scheduler_mod, "_load_sign_tasks_for_sync", scan)
    pending = asyncio.create_task(sync_jobs())
    try:
        await asyncio.wait_for(scan_read.wait(), timeout=5)
        assert scheduler.get_job("sign-acc-task") is None
        assert service.delete_task("task", account_name="acc")
        release_scan.set()
        await pending
        assert scheduler.get_job("sign-acc-task") is None
    finally:
        release_scan.set()
        await asyncio.gather(pending, return_exceptions=True)
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_config_workflow", [False, True])
async def test_sync_jobs_discards_json_deleted_during_scan_and_does_not_refill_cache(
    isolated_env, monkeypatch, use_config_workflow
):
    from apscheduler.events import EVENT_JOB_ADDED

    from backend.scheduler import instance_lock
    from backend.services import config_workflows, sign_tasks
    from backend.services.config import get_config_service

    monkeypatch.setattr(scheduler_mod, "scheduler", None)
    monkeypatch.setattr(scheduler_mod, "_SYNC_JOBS_LOCK", asyncio.Lock())
    service = sign_tasks.SignTaskService()
    monkeypatch.setattr(sign_tasks, "_sign_task_service", service)
    service.create_task(task_name="task", account_name="acc", sign_at="08:00", chats=[])
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_mod, "scheduler", scheduler)
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)
    loop = asyncio.get_running_loop()
    config_read = asyncio.Event()
    config_deleted = asyncio.Event()
    release = threading.Event()
    added = []
    scheduler.add_listener(lambda event: added.append(event.job_id), EVENT_JOB_ADDED)
    load = service._load_task_config

    def paused_load(*args, **kwargs):
        loaded = load(*args, **kwargs)
        if loaded and not release.is_set():
            loop.call_soon_threadsafe(config_read.set)
            assert release.wait(5)
        return loaded

    invalidate = config_workflows._invalidate_sign_task_cache

    def notify_invalidation():
        invalidate()
        config_deleted.set()

    monkeypatch.setattr(service, "_load_task_config", paused_load)
    monkeypatch.setattr(
        config_workflows, "_invalidate_sign_task_cache", notify_invalidation
    )
    first = asyncio.create_task(sync_jobs())
    deletion = None
    try:
        await asyncio.wait_for(config_read.wait(), timeout=5)
        if use_config_workflow:
            deletion = asyncio.create_task(
                config_workflows.delete_sign_config("task", "acc")
            )
            await asyncio.wait_for(config_deleted.wait(), timeout=5)
        else:
            assert get_config_service().delete_sign_config("task", account_name="acc")
        release.set()
        await first
        assert scheduler.get_job("sign-acc-task") is None
        assert service.list_tasks() == []
        if deletion is not None:
            assert await deletion
        await sync_jobs()
        assert scheduler.get_job("sign-acc-task") is None
        assert service.list_tasks() == []
        assert "sign-acc-task" not in added
    finally:
        release.set()
        await asyncio.gather(
            first, *([deletion] if deletion else []), return_exceptions=True
        )
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
async def test_sync_jobs_revalidates_json_after_worker_returns_snapshot(
    isolated_env, monkeypatch
):
    import json

    from backend.scheduler import instance_lock
    from backend.services import sign_tasks

    monkeypatch.setattr(scheduler_mod, "scheduler", None)
    service = sign_tasks.SignTaskService()
    monkeypatch.setattr(sign_tasks, "_sign_task_service", service)
    service.create_task(task_name="task", account_name="acc", sign_at="12:00", chats=[])
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_mod, "scheduler", scheduler)
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)
    config_path = service.signs_dir / "acc" / "task" / "config.json"
    scan = scheduler_mod._scan_sign_tasks
    loop = asyncio.get_running_loop()
    triggers = []
    attempts = []

    def update_file():
        config = json.loads(config_path.read_text())
        config["sign_at"] = "18:00"
        config_path.write_text(json.dumps(config))

    def scan_then_change_file():
        attempts.append(1)
        snapshot = scan()
        loop.call_soon_threadsafe(update_file)
        return snapshot

    add_job = scheduler.add_job

    def record_add_job(func, trigger=None, **kwargs):
        if kwargs.get("id") == "sign-acc-task":
            triggers.append(str(trigger.fields[5]))
        return add_job(func, trigger, **kwargs)

    monkeypatch.setattr(scheduler, "add_job", record_add_job)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(scheduler_mod, "_scan_sign_tasks", scan_then_change_file)
            await sync_jobs()
        assert len(attempts) == sign_tasks.TASK_CONFIG_SCAN_ATTEMPTS
        assert scheduler.get_job("sign-acc-task") is None
        await sync_jobs()
        assert triggers == ["18"]
        assert str(scheduler.get_job("sign-acc-task").trigger.fields[5]) == "18"
        assert service.list_tasks()[0]["sign_at"] == "18:00"
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_scan", [False, True])
async def test_sync_jobs_preserves_in_place_reschedule_and_serializes_next_scan(
    monkeypatch, cancel_scan
):
    from backend.scheduler import instance_lock

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_mod, "scheduler", scheduler)
    monkeypatch.setattr(scheduler_mod, "_SYNC_JOBS_LOCK", asyncio.Lock())
    monkeypatch.setattr(instance_lock, "has_scheduler_lock", lambda: True)
    loop = asyncio.get_running_loop()
    first_read = asyncio.Event()
    second_read = asyncio.Event()
    release_first = threading.Event()
    release_second = threading.Event()
    reads = []

    def scan():
        first = not reads
        reads.append(first)
        loop.call_soon_threadsafe((first_read if first else second_read).set)
        assert (release_first if first else release_second).wait(5)
        return _stub_scan(
            {
                "account_name": "acc",
                "name": "task",
                "sign_at": "08:00" if first else "09:00",
            }
        )

    monkeypatch.setattr(scheduler_mod, "_load_sign_tasks_for_sync", scan)
    job = scheduler.add_job(
        _job_run_sign_task,
        "cron",
        hour=8,
        id="sign-acc-task",
        args=["acc", "task"],
    )
    first = asyncio.create_task(sync_jobs())
    second = None
    try:
        await asyncio.wait_for(first_read.wait(), timeout=5)
        assert scheduler.reschedule_job(job.id, trigger="cron", hour=9) is job
        if cancel_scan:
            first.cancel()
        second = asyncio.create_task(sync_jobs())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second_read.wait(), timeout=0.2)
        release_first.set()
        if cancel_scan:
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            await first
        await asyncio.wait_for(second_read.wait(), timeout=5)
        assert scheduler.get_job(job.id) is job
        assert str(job.trigger.fields[5]) == "9"
        release_second.set()
        await second
        assert [item.id for item in scheduler.get_jobs() if item.id == job.id] == [
            job.id
        ]
        assert str(scheduler.get_job(job.id).trigger.fields[5]) == "9"
    finally:
        release_first.set()
        release_second.set()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None),
            return_exceptions=True,
        )
        scheduler.shutdown(wait=False)


@pytest.mark.parametrize(
    "last_message",
    [
        "回答超时，今日不能再签到了，请明天再试",
        "你今天已签到或签到机会已用完 / 总分: 1349",
    ],
)
def test_daily_terminal_failure_is_not_compensated_after_restart(last_message):
    tz = ZoneInfo("Asia/Shanghai")
    cfg = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
        "last_run": {
            "time": "2026-09-21T07:33:30Z",
            "success": False,
            "last_target_message": last_message,
        },
    }
    assert (
        _compute_range_task_compensation(
            cfg, tz=tz, now=datetime(2026, 9, 21, 17, 0, tzinfo=tz)
        )
        is None
    )
    assert (
        _compute_range_task_compensation(
            cfg, tz=tz, now=datetime(2026, 9, 22, 11, 0, tzinfo=tz)
        )
        is not None
    )


@pytest.mark.asyncio
async def test_scheduled_job_skips_persisted_daily_terminal_failure():
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    service = MagicMock()
    service.get_task.return_value = {
        "enabled": True,
        "execution_mode": "range",
        "last_run": {
            "time": now.isoformat(),
            "success": False,
            "message": "你今天已签到或签到机会已用完",
        },
    }
    service.run_task_with_logs = AsyncMock()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        with patch(
            "backend.scheduler._resolve_scheduler_timezone",
            return_value=ZoneInfo("Asia/Shanghai"),
        ):
            await _job_run_sign_task("dahao", "emby-厂妹", is_direct=True)
    service.run_task_with_logs.assert_not_awaited()


def test_legacy_timeout_history_still_blocks_daily_compensation():
    tz = ZoneInfo("Asia/Shanghai")
    cfg = {
        "execution_mode": "range",
        "range_start": "09:00",
        "range_end": "18:00",
        "last_run": {
            "time": "2026-09-21T07:33:30Z",
            "success": False,
            "message": "执行超时",
            "last_target_message": "TimeoutError",
            "flow_logs": ["收到回复：回答超时，今日不能再签到了，请明天再试"],
        },
    }
    assert (
        _compute_range_task_compensation(
            cfg, tz=tz, now=datetime(2026, 9, 21, 17, 0, tzinfo=tz)
        )
        is None
    )
