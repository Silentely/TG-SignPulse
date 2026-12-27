"""RT-6 回归测试：TaskSupervisor 关闭期拒绝、自管理消费者/aclose 排空与 on_shutdown remaining 收敛。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend.services import push_notifications
from backend.services.background_job import BackgroundJobStore
from backend.services.chatops_bot import TelegramChatOpsWorker
from backend.services.semantic.runtime import SemanticRuntime
from tg_signer.async_utils import spawn_logged_task
from tg_signer.core.gateway.update_dispatcher import UpdateDispatcher
from tg_signer.runtime import get_runtime_context, reset_runtime_context
from tg_signer.runtime.events import (
    EventLayer,
    ModularEventBus,
    create_event,
    get_event_bus,
    reset_event_bus,
)


@pytest.fixture(autouse=True)
def _reset_runtime():
    reset_runtime_context()
    reset_event_bus()
    yield
    reset_runtime_context()
    reset_event_bus()


@pytest.mark.asyncio
async def test_background_job_rejects_spawn_when_supervisor_closing(tmp_path: Path):
    store = BackgroundJobStore(tmp_path / "jobs")
    job_id = store.create_job(kind="demo")["job_id"]
    called = False

    async def _worker():
        nonlocal called
        called = True
        await asyncio.sleep(10)

    def _factory():
        nonlocal called
        called = True
        return _worker()

    runtime = get_runtime_context()
    await runtime.supervisor.shutdown(timeout=0.1)
    assert runtime.supervisor.is_closing is True

    before_tasks = set(asyncio.all_tasks())
    with pytest.raises(RuntimeError, match="shutting down"):
        store.start_background(job_id, _factory, name="closing-job")
    after_tasks = set(asyncio.all_tasks())

    assert called is False
    assert after_tasks - before_tasks == set()
    job = store.get_job(job_id)
    assert job is not None
    assert job["status"] == "failed"


@pytest.mark.asyncio
async def test_chatops_start_and_run_reject_when_supervisor_closing(monkeypatch):
    worker = TelegramChatOpsWorker()
    runtime = get_runtime_context()
    await runtime.supervisor.shutdown(timeout=0.1)

    before_tasks = set(asyncio.all_tasks())
    with pytest.raises(RuntimeError, match="shutting down"):
        worker.start()
    assert worker._running is False
    assert worker._task is None
    assert set(asyncio.all_tasks()) - before_tasks == set()

    sent_messages: list[str] = []

    async def _fake_send(**kwargs):
        sent_messages.append(str(kwargs.get("text") or ""))

    class _FakeSignTaskService:
        async def alist_tasks(self):
            return [{"name": "daily", "account_name": "acc1", "enabled": True}]

        async def run_task_with_logs(self, account_name, task_name):
            raise AssertionError("should not spawn during shutdown")

    monkeypatch.setattr(
        "backend.services.chatops_bot.send_telegram_bot_message", _fake_send
    )
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service",
        lambda: _FakeSignTaskService(),
    )

    before_run_tasks = set(asyncio.all_tasks())
    await worker.handle_command("123:token", "999", "/run daily", {})
    assert set(asyncio.all_tasks()) - before_run_tasks == set()
    assert len(worker._background_tasks) == 0
    assert any("正在关闭" in msg for msg in sent_messages)


@pytest.mark.asyncio
async def test_spawn_logged_task_uses_supervisor_and_rejects_on_closing():
    ran = asyncio.Event()

    async def _ok():
        ran.set()

    task = spawn_logged_task(_ok(), name="test-spawn-ok", group="test")
    await task
    assert ran.is_set()

    runtime = get_runtime_context()
    await runtime.supervisor.shutdown(timeout=0.1)

    async def _blocked():
        await asyncio.sleep(1)

    with pytest.raises(RuntimeError, match="shutting down"):
        spawn_logged_task(_blocked(), name="test-spawn-blocked", group="test")


@pytest.mark.asyncio
async def test_push_notifications_tracks_and_drains_aclose_tasks(monkeypatch):
    closed_events: list[asyncio.Event] = []

    class _SlowFakeClient:
        def __init__(self, **kwargs):
            self.is_closed = False
            self.closed_event = asyncio.Event()
            closed_events.append(self.closed_event)

        async def aclose(self):
            await asyncio.sleep(0.02)
            self.is_closed = True
            self.closed_event.set()

    monkeypatch.setattr(push_notifications.httpx, "AsyncClient", _SlowFakeClient)
    await push_notifications.close_shared_http_client()

    c1 = push_notifications._get_shared_telegram_client(proxy_url=None)
    c2 = push_notifications._get_shared_telegram_client(
        proxy_url="http://127.0.0.1:8080"
    )
    assert c1 is not c2
    assert len(push_notifications._pending_close_tasks) == 1

    await push_notifications.close_shared_http_client(timeout=2.0)
    assert c1.is_closed is True
    assert c2.is_closed is True
    assert len(push_notifications._pending_close_tasks) == 0


@pytest.mark.asyncio
async def test_semantic_runtime_close_drains_workers_and_closing_tasks(tmp_path: Path):
    rt = SemanticRuntime(tmp_path)
    rt.start_workers(num_workers=2)
    assert len(rt._workers) == 2

    closed = False

    class _FakeService:
        async def close(self):
            nonlocal closed
            await asyncio.sleep(0.02)
            closed = True

    rt._track_close_service(_FakeService())  # type: ignore[arg-type]
    assert len(rt._closing_tasks) == 1

    await rt.close()
    assert closed is True
    assert rt._workers == []
    assert len(rt._closing_tasks) == 0


@pytest.mark.asyncio
async def test_event_bus_and_dispatcher_close_drain_unsubscribed_worker_tasks():
    bus = ModularEventBus()
    blocker = asyncio.Event()

    async def _slow_handler(_ev):
        await blocker.wait()

    sub = bus.subscribe_handler(_slow_handler, name="slow-bus-sub")
    worker_task = sub._worker_task
    assert worker_task is not None

    bus.publish_nowait(create_event("test.evt", {}, layer=EventLayer.DOMAIN))
    await asyncio.sleep(0.01)

    # 同步 unsubscribe 只 cancel 不 await，close() 必须排空该 worker task
    bus.unsubscribe(sub)
    await bus.close()
    assert worker_task.done()
    assert len(bus._pending_worker_tasks) == 0

    dispatcher = UpdateDispatcher()
    sub2 = dispatcher.subscribe_callback("acc1", _slow_handler, name="slow-upd-sub")
    upd_task = sub2._worker_task
    assert upd_task is not None

    dispatcher.unsubscribe(sub2)
    await dispatcher.close()
    assert upd_task.done()
    assert len(dispatcher._pending_worker_tasks) == 0


@pytest.mark.asyncio
async def test_on_shutdown_logs_remaining_tasks_and_drains_event_bus(
    monkeypatch, caplog
):
    from backend import main as backend_main

    runtime = get_runtime_context()
    release_stubborn = asyncio.Event()

    async def _stubborn_task():
        deadline = asyncio.get_running_loop().time() + 1.0
        while not release_stubborn.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                break
            try:
                await asyncio.wait_for(release_stubborn.wait(), timeout=0.05)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                if release_stubborn.is_set():
                    raise
                continue

    stubborn = runtime.supervisor.spawn(
        _stubborn_task(), name="stubborn-shutdown-task", group="test"
    )
    await asyncio.sleep(0.01)

    # 注册一个全局 event_bus 消费者，验证停机时会被排空
    bus = get_event_bus()
    bus_sub = bus.subscribe_handler(lambda _ev: None, name="global-bus-consumer")
    bus_worker = bus_sub._worker_task
    assert bus_worker is not None

    # 加速测试：把 lifecycle.shutdown 的 task_timeout 缩短，并在二次收敛前释放 stubborn
    orig_lifecycle_shutdown = runtime.lifecycle.shutdown

    async def _fast_lifecycle_shutdown(*, task_timeout: float = 5.0):
        res = await orig_lifecycle_shutdown(task_timeout=0.05)
        release_stubborn.set()
        return res

    monkeypatch.setattr(runtime.lifecycle, "shutdown", _fast_lifecycle_shutdown)
    monkeypatch.setattr(
        backend_main, "shutdown_scheduler", lambda release_lock=False: None
    )
    monkeypatch.setattr(
        "backend.services.execution_queue_runtime.stop_execution_worker",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "backend.services.keyword_monitor.get_keyword_monitor_service",
        lambda: type("_M", (), {"stop": AsyncMock(return_value=None)})(),
    )
    monkeypatch.setattr(
        "backend.services.chatops_bot.get_chatops_worker",
        lambda: type("_C", (), {"stop": AsyncMock(return_value=None)})(),
    )
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service",
        lambda: type(
            "_S",
            (),
            {
                "begin_shutdown": lambda self: None,
                "drain_background_runs": AsyncMock(return_value=None),
            },
        )(),
    )
    monkeypatch.setattr(
        "tg_signer.core.plugin_host.cleanup_all_worker_processes", lambda: 0
    )
    monkeypatch.setattr(
        "tg_signer.core.gateway.runtime.shutdown_gateway_runtime",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "tg_signer.core.client.close_cached_clients",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "backend.scheduler.instance_lock.release_scheduler_lock", lambda: None
    )

    with caplog.at_level(logging.WARNING, logger="backend.shutdown"):
        await backend_main.on_shutdown()

    assert any(
        "remaining supervised task" in rec.getMessage()
        and "stubborn-shutdown-task" in rec.getMessage()
        for rec in caplog.records
    )
    assert stubborn.done()
    assert bus_worker.done()
    assert runtime.supervisor.is_closing is False
