from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import Response


def _reset_app_state(main_mod) -> None:
    main_mod.app.state.ready = False
    main_mod.app.state.startup_completed = False
    main_mod.app.state.automation_status = "starting"
    main_mod.app.state.startup_components = {}
    main_mod.app.state.startup_errors = {}
    main_mod.app.state.catch_up_task = None


@pytest.mark.asyncio
async def test_primary_sync_jobs_failure_blocks_readiness_while_healthz_stays_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.main as main_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod

    _reset_app_state(main_mod)
    started: list[str] = []

    async def failing_sync_jobs() -> None:
        raise RuntimeError("sqlite locked during sync_jobs")

    km = MagicMock()

    async def ok_km() -> None:
        started.append("keyword_monitor")

    km.restart_from_tasks = ok_km

    co = MagicMock()
    co.start.side_effect = lambda: started.append("chatops")

    async def ok_catch_up() -> None:
        started.append("catch_up")

    monkeypatch.setattr(main_mod, "sync_jobs", failing_sync_jobs)
    monkeypatch.setattr(main_mod, "run_startup_catch_up", ok_catch_up)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: True)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: co)

    try:
        # Before post-startup completes: liveness ok, readiness 503 starting
        pre_resp = Response()
        assert main_mod.health_checkz() == {"status": "ok"}
        assert main_mod.ready_check(pre_resp) == {"status": "starting"}
        assert pre_resp.status_code == 503

        await main_mod._post_startup()
        if main_mod.app.state.catch_up_task is not None:
            await main_mod.app.state.catch_up_task

        assert started == ["keyword_monitor", "chatops", "catch_up"]
        assert main_mod.health_checkz() == {"status": "ok"}

        resp = Response()
        body = main_mod.ready_check(resp)
        assert resp.status_code == 503
        assert body["status"] == "not_ready"
        assert body["scheduler_lock_held"] is True
        assert body["scheduler_role"] == "primary"
        assert body["automation_status"] == "failed"
        assert body["startup_components"]["scheduler_sync"] == "failed"
        assert body["startup_components"]["keyword_monitor"] == "ok"
        assert body["startup_components"]["chatops"] == "ok"
        assert "scheduler_sync" in body["startup_errors"]
    finally:
        _reset_app_state(main_mod)


@pytest.mark.asyncio
async def test_primary_keyword_monitor_failure_reports_degraded_and_starts_remaining_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.main as main_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod

    _reset_app_state(main_mod)
    started: list[str] = []

    async def ok_sync_jobs() -> None:
        started.append("sync_jobs")

    km = MagicMock()

    async def failing_km() -> None:
        raise RuntimeError("telegram network error")

    km.restart_from_tasks = failing_km

    co = MagicMock()
    co.start.side_effect = lambda: started.append("chatops")

    async def ok_catch_up() -> None:
        started.append("catch_up")

    monkeypatch.setattr(main_mod, "sync_jobs", ok_sync_jobs)
    monkeypatch.setattr(main_mod, "run_startup_catch_up", ok_catch_up)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: True)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: co)

    try:
        await main_mod._post_startup()
        if main_mod.app.state.catch_up_task is not None:
            await main_mod.app.state.catch_up_task

        assert started == ["sync_jobs", "chatops", "catch_up"]
        assert main_mod.health_checkz() == {"status": "ok"}

        resp = Response()
        body = main_mod.ready_check(resp)
        assert resp.status_code == 200
        assert body["status"] == "degraded"
        assert body["scheduler_lock_held"] is True
        assert body["scheduler_role"] == "primary"
        assert body["automation_status"] == "degraded"
        assert body["startup_components"]["scheduler_sync"] == "ok"
        assert body["startup_components"]["keyword_monitor"] == "failed"
        assert body["startup_components"]["chatops"] == "ok"
        assert body["startup_components"]["startup_catch_up"] == "scheduled"
        assert "keyword_monitor" in body["startup_errors"]
    finally:
        _reset_app_state(main_mod)


@pytest.mark.asyncio
async def test_healthy_replica_reports_ready_standby_and_skips_primary_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.main as main_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod

    _reset_app_state(main_mod)
    started: list[str] = []

    async def replica_sync_jobs() -> None:
        started.append("sync_jobs_noop")

    km = MagicMock()
    km.restart_from_tasks = MagicMock(
        side_effect=AssertionError("replica must not start keyword_monitor")
    )
    co = MagicMock()
    co.start.side_effect = AssertionError("replica must not start chatops")

    async def unexpected_catch_up() -> None:
        raise AssertionError("replica must not run catch_up")

    monkeypatch.setattr(main_mod, "sync_jobs", replica_sync_jobs)
    monkeypatch.setattr(main_mod, "run_startup_catch_up", unexpected_catch_up)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: False)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: co)

    try:
        await main_mod._post_startup()
        assert main_mod.app.state.catch_up_task is None
        assert started == ["sync_jobs_noop"]
        assert main_mod.health_checkz() == {"status": "ok"}

        resp = Response()
        body = main_mod.ready_check(resp)
        assert resp.status_code == 200
        assert body["status"] == "ready"
        assert body["scheduler_lock_held"] is False
        assert body["scheduler_role"] == "replica"
        assert body["automation_status"] == "standby"
        assert body["startup_components"] == {
            "scheduler_sync": "skipped_replica",
            "keyword_monitor": "skipped_replica",
            "chatops": "skipped_replica",
            "startup_catch_up": "skipped_replica",
            "execution_worker": "skipped_replica",
        }
        assert body["startup_errors"] == {}
    finally:
        _reset_app_state(main_mod)


@pytest.mark.asyncio
async def test_healthy_primary_readiness_is_not_blocked_by_async_catch_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.main as main_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod

    _reset_app_state(main_mod)
    catch_up_gate = asyncio.Event()
    catch_up_done = False

    async def ok_sync_jobs() -> None:
        pass

    km = MagicMock()

    async def ok_km() -> None:
        pass

    km.restart_from_tasks = ok_km
    co = MagicMock()

    async def slow_catch_up() -> None:
        nonlocal catch_up_done
        await catch_up_gate.wait()
        catch_up_done = True

    monkeypatch.setattr(main_mod, "sync_jobs", ok_sync_jobs)
    monkeypatch.setattr(main_mod, "run_startup_catch_up", slow_catch_up)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: True)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: co)

    try:
        await main_mod._post_startup()

        # Readiness must already be ready even though catch-up is still waiting
        assert catch_up_done is False
        resp = Response()
        body = main_mod.ready_check(resp)
        assert resp.status_code == 200
        assert body["status"] == "ready"
        assert body["scheduler_role"] == "primary"
        assert body["automation_status"] == "ok"
        assert body["startup_components"]["startup_catch_up"] == "scheduled"
        assert body["startup_errors"] == {}

        catch_up_gate.set()
        assert main_mod.app.state.catch_up_task is not None
        await main_mod.app.state.catch_up_task
        assert catch_up_done is True
    finally:
        catch_up_gate.set()
        if main_mod.app.state.catch_up_task is not None:
            main_mod.app.state.catch_up_task.cancel()
        _reset_app_state(main_mod)
