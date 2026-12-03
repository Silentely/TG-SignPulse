from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from filelock import FileLock, Timeout


class _FakeTelegramClient:
    """Fake Telegram client that tracks active ownership and detects overlap."""

    def __init__(self) -> None:
        self.active_owners: set[str] = set()
        self.overlap_detected = False
        self.executions: list[str] = []

    async def execute_sign(self, owner: str, gate: asyncio.Event | None = None) -> None:
        if self.active_owners and owner not in self.active_owners:
            self.overlap_detected = True
        self.active_owners.add(owner)
        try:
            if gate is not None:
                await gate.wait()
            self.executions.append(owner)
        finally:
            self.active_owners.discard(owner)


@pytest.mark.asyncio
async def test_shutdown_releases_lock_only_after_producers_stopped_and_tasks_drained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.main as main_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod
    import backend.services.push_notifications as push_mod
    import backend.services.sign_tasks as sign_tasks_mod
    import tg_signer.core.plugin_host as plugin_host_mod

    lock_file = tmp_path / ".scheduler.lock"
    monkeypatch.setenv("APP_SCHEDULER_LOCK", "1")
    monkeypatch.setattr(lock_mod, "_lock_path", lambda: lock_file)
    lock_mod.release_scheduler_lock()

    events: list[str] = []
    tg_client = _FakeTelegramClient()
    inflight_gate = asyncio.Event()
    inflight_started = asyncio.Event()

    # Instance 1 acquires real scheduler lock
    assert lock_mod.try_acquire_scheduler_lock() is True

    # Fake APScheduler on Instance 1
    fake_sched = MagicMock()
    fake_sched.running = True
    fake_sched.shutdown.side_effect = lambda wait=False: events.append(
        "old_scheduler_stopped"
    )
    monkeypatch.setattr(sched_mod, "scheduler", fake_sched)

    # Start an in-flight sign task belonging to Instance 1
    async def inflight_work() -> None:
        inflight_started.set()
        await tg_client.execute_sign("old-primary", gate=inflight_gate)
        events.append("old_inflight_task_finished")

    inflight_task = asyncio.create_task(inflight_work())
    await inflight_started.wait()

    # Fake SignTaskService
    fake_sign_svc = MagicMock()
    fake_sign_svc.begin_shutdown.side_effect = lambda: events.append(
        "old_begin_shutdown"
    )

    async def fake_drain(timeout: float = 15.0) -> None:
        # Allow in-flight task to finish after a short delay while draining
        await asyncio.sleep(0.05)
        inflight_gate.set()
        await inflight_task
        events.append("old_drain_finished")

    fake_sign_svc.drain_background_runs = fake_drain

    # Fake KeywordMonitorService & ChatOpsWorker
    fake_km = MagicMock()

    async def stop_km() -> None:
        await asyncio.sleep(0.02)
        events.append("old_keyword_monitor_stopped")

    fake_km.stop = stop_km

    fake_co = MagicMock()

    async def stop_co() -> None:
        await asyncio.sleep(0.02)
        events.append("old_chatops_stopped")

    fake_co.stop = stop_co

    async def fake_close_http() -> None:
        pass

    monkeypatch.setattr(sign_tasks_mod, "get_sign_task_service", lambda: fake_sign_svc)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: fake_km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: fake_co)
    monkeypatch.setattr(push_mod, "close_shared_http_client", fake_close_http)
    monkeypatch.setattr(plugin_host_mod, "cleanup_all_worker_processes", lambda: 0)

    # Instance 2 polls the shared lock file continuously to detect premature release
    new_instance_lock = FileLock(str(lock_file), timeout=0)
    stop_polling = asyncio.Event()

    async def new_instance_poller() -> None:
        while not stop_polling.is_set():
            try:
                new_instance_lock.acquire(timeout=0)
            except Timeout:
                await asyncio.sleep(0.005)
                continue
            try:
                events.append("new_instance_acquired_lock")
                await tg_client.execute_sign("new-primary")
                events.append("new_instance_task_executed")
            finally:
                new_instance_lock.release()
            return

    poller_task = asyncio.create_task(new_instance_poller())
    try:
        await main_mod.on_shutdown()
        await asyncio.wait_for(poller_task, timeout=2.0)

        assert tg_client.overlap_detected is False, (
            f"New instance acquired lock and ran while old primary was still active! events={events}"
        )
        assert tg_client.executions == ["old-primary", "new-primary"]
        assert events.index("old_begin_shutdown") < events.index(
            "old_scheduler_stopped"
        )
        assert events.index("old_scheduler_stopped") < events.index(
            "old_keyword_monitor_stopped"
        )
        assert events.index("old_keyword_monitor_stopped") < events.index(
            "old_chatops_stopped"
        )
        assert events.index("old_chatops_stopped") < events.index("old_drain_finished")
        assert events.index("old_drain_finished") < events.index(
            "new_instance_acquired_lock"
        )
    finally:
        stop_polling.set()
        inflight_gate.set()
        if not poller_task.done():
            poller_task.cancel()
        if not inflight_task.done():
            inflight_task.cancel()
        lock_mod.release_scheduler_lock()
        sched_mod.scheduler = None


@pytest.mark.asyncio
async def test_shutdown_stops_remaining_services_and_releases_lock_when_keyword_monitor_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.main as main_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod
    import backend.services.push_notifications as push_mod
    import backend.services.sign_tasks as sign_tasks_mod
    import tg_signer.core.plugin_host as plugin_host_mod

    lock_file = tmp_path / ".scheduler.lock"
    monkeypatch.setenv("APP_SCHEDULER_LOCK", "1")
    monkeypatch.setattr(lock_mod, "_lock_path", lambda: lock_file)
    lock_mod.release_scheduler_lock()

    assert lock_mod.try_acquire_scheduler_lock() is True

    events: list[str] = []

    fake_sched = MagicMock()
    fake_sched.running = True
    fake_sched.shutdown.side_effect = lambda wait=False: events.append(
        "old_scheduler_stopped"
    )
    monkeypatch.setattr(sched_mod, "scheduler", fake_sched)

    fake_sign_svc = MagicMock()
    fake_sign_svc.begin_shutdown.side_effect = lambda: events.append(
        "old_begin_shutdown"
    )

    async def fake_drain(timeout: float = 15.0) -> None:
        # Lock must STILL be held during drain even though keyword_monitor failed!
        assert lock_mod.has_scheduler_lock() is True
        events.append("old_drain_finished")

    fake_sign_svc.drain_background_runs = fake_drain

    fake_km = MagicMock()

    async def failing_stop_km() -> None:
        events.append("old_keyword_monitor_failed")
        raise RuntimeError("keyword monitor disconnect error")

    fake_km.stop = failing_stop_km

    fake_co = MagicMock()

    async def stop_co() -> None:
        assert lock_mod.has_scheduler_lock() is True
        events.append("old_chatops_stopped")

    fake_co.stop = stop_co

    async def fake_close_http() -> None:
        pass

    monkeypatch.setattr(sign_tasks_mod, "get_sign_task_service", lambda: fake_sign_svc)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: fake_km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: fake_co)
    monkeypatch.setattr(push_mod, "close_shared_http_client", fake_close_http)
    monkeypatch.setattr(plugin_host_mod, "cleanup_all_worker_processes", lambda: 0)

    try:
        await main_mod.on_shutdown()

        # ChatOps stop and drain MUST still have run despite keyword_monitor error
        assert "old_keyword_monitor_failed" in events
        assert "old_chatops_stopped" in events
        assert "old_drain_finished" in events
        assert lock_mod.has_scheduler_lock() is False

        # New instance can now cleanly acquire the released lock
        new_lock = FileLock(str(lock_file), timeout=0)
        new_lock.acquire(timeout=0)
        new_lock.release()
    finally:
        lock_mod.release_scheduler_lock()
        sched_mod.scheduler = None
