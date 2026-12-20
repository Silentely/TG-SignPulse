import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram import errors

from backend.services.sign_task_runner import _runner_trigger_chained_task
from backend.services.sign_tasks import SignTaskService
from tg_signer.config import SendTextAction, SignChatV3, SignConfigV3
from tg_signer.core import UserSigner
from tg_signer.runtime import get_runtime_context, reset_runtime_context


@pytest.mark.asyncio
async def test_chained_task_unregisters_handle_without_type_error(
    tmp_path, monkeypatch
):
    reset_runtime_context()
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    svc = SignTaskService()
    called: list[tuple[str, str]] = []

    async def fake_start(account_name: str, task_name: str, **_kwargs):
        called.append((account_name, task_name))
        return {"success": True}

    svc.get_task = lambda name, account_name=None: {"name": name, "enabled": True}  # type: ignore[method-assign]
    svc.start_task_run = fake_start  # type: ignore[method-assign]
    state = {
        "svc": svc,
        "account_name": "acc1",
        "task_name": "task_a",
        "task_cfg": {
            "next_task_on_success": "task_b",
            "next_task_delay_seconds": 0.01,
        },
    }

    await _runner_trigger_chained_task(state)
    await asyncio.sleep(0.08)

    chain_key = svc._task_key("acc1", "chain-task_a-task_b")
    assert called == [("acc1", "task_b")]
    assert chain_key not in svc._background_run_tasks
    assert get_runtime_context().supervisor.active_count(group="sign_chains") == 0
    assert get_runtime_context().run_manager.get_by_key(chain_key) is None


@pytest.mark.asyncio
async def test_chained_task_skipped_during_shutdown(tmp_path, monkeypatch):
    reset_runtime_context()
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    svc = SignTaskService()
    svc.begin_shutdown()
    run_mock = AsyncMock()
    svc.get_task = lambda name, account_name=None: {"name": name, "enabled": True}  # type: ignore[method-assign]
    svc.start_task_run = run_mock  # type: ignore[method-assign]

    await _runner_trigger_chained_task(
        {
            "svc": svc,
            "account_name": "acc1",
            "task_name": "task_a",
            "task_cfg": {
                "next_task_on_success": "task_b",
                "next_task_delay_seconds": 0.01,
            },
        }
    )
    await asyncio.sleep(0.02)
    run_mock.assert_not_awaited()
    assert svc._background_run_tasks == {}


@pytest.mark.asyncio
async def test_normal_run_uses_async_context_manager_and_does_not_loop_on_only_once(
    tmp_path,
):
    class RefCountedFakeApp:
        def __init__(self, fail_exc: BaseException | None = None) -> None:
            self.is_connected = False
            self.enter_calls = 0
            self.exit_calls = 0
            self.start_calls = 0
            self.stop_calls = 0
            self._fail_exc = fail_exc

        async def __aenter__(self):
            self.enter_calls += 1
            self.is_connected = True
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            self.exit_calls += 1
            self.is_connected = False

        async def start(self):
            self.start_calls += 1

        async def stop(self):
            self.stop_calls += 1

        def add_handler(self, handler, group=0):
            return (handler, group)

        def remove_handler(self, *args):
            return None

    def make_signer(app: RefCountedFakeApp, run_chats_mock: AsyncMock) -> UserSigner:
        signer = object.__new__(UserSigner)
        config = SignConfigV3(
            sign_at="00:00:00",
            chats=[SignChatV3(chat_id=1, actions=[SendTextAction(text="/checkin")])],
            random_seconds=0,
        )
        signer.user = SimpleNamespace(id=1)
        signer._workdir = tmp_path
        signer.task_name = "test_task"
        signer.app = app
        signer.cfg_cls = SignConfigV3
        signer._peers_preheated = True
        signer.load_config = lambda cls: config
        signer.load_sign_record = lambda: {}
        signer.save_sign_record = lambda _r: None
        signer.ensure_ctx = lambda: SimpleNamespace(
            last_chat_error=None, chat_messages={}, sign_chats={}
        )
        signer._run_config_chats = run_chats_mock
        signer.log = lambda *args, **kwargs: None
        return signer

    # 1. Normal success: uses __aenter__/__aexit__, never raw start()/stop()
    app_ok = RefCountedFakeApp()
    signer_ok = make_signer(
        app_ok,
        AsyncMock(
            return_value=[
                {
                    "account_name": "acc1",
                    "chat_id": "1",
                    "thread_id": None,
                    "execution_status": "completed",
                    "business_status": "confirmed",
                }
            ]
        ),
    )
    await signer_ok.normal_run(only_once=True, force_rerun=True)
    assert app_ok.enter_calls == 1
    assert app_ok.exit_calls == 1
    assert app_ok.start_calls == 0
    assert app_ok.stop_calls == 0

    # 2. only_once=True with ConnectionError (OSError subclass) raises immediately
    app_net = RefCountedFakeApp()
    signer_net = make_signer(app_net, AsyncMock(side_effect=ConnectionError("reset")))
    with pytest.raises(ConnectionError, match="reset"):
        await asyncio.wait_for(
            signer_net.normal_run(only_once=True, force_rerun=True), timeout=2.0
        )
    assert app_net.enter_calls == 1
    assert app_net.exit_calls == 1

    # 3. only_once=True with Unauthorized raises immediately
    app_auth = RefCountedFakeApp()
    signer_auth = make_signer(
        app_auth, AsyncMock(side_effect=errors.Unauthorized("AUTH_KEY_UNREGISTERED"))
    )
    with pytest.raises(errors.Unauthorized):
        await asyncio.wait_for(
            signer_auth.normal_run(only_once=True, force_rerun=True), timeout=2.0
        )
    assert app_auth.enter_calls == 1
    assert app_auth.exit_calls == 1


def test_keyword_monitor_bounded_dicts_evict_oldest():
    from backend.services.keyword_monitor import runtime as km_runtime

    svc = km_runtime.KeywordMonitorService()
    for i in range(km_runtime._MAX_TASK_STATE_KEYS + 25):
        svc._append_task_log(f"acc_{i}", f"task_{i}", f"msg_{i}", active=True)

    assert len(svc._task_logs) == km_runtime._MAX_TASK_STATE_KEYS
    assert len(svc._task_status) == km_runtime._MAX_TASK_STATE_KEYS
    assert ("acc_0", "task_0") not in svc._task_logs

    rule_stub = SimpleNamespace(account_name="acc", task_name="task")
    for i in range(km_runtime._MAX_SKIP_LOG_KEYS + 15):
        svc._should_log_rule_event(rule_stub, f"ev_{i}", interval_seconds=30.0)
    assert len(svc._skip_log_times) == km_runtime._MAX_SKIP_LOG_KEYS

    for i in range(km_runtime._MAX_SEEN_KEYS + 10):
        svc._seen[f"acc:{i}"] = i + 1
    evicted = km_runtime._evict_oldest_keys(svc._seen, km_runtime._MAX_SEEN_KEYS)
    assert len(evicted) == 10
    assert len(svc._seen) == km_runtime._MAX_SEEN_KEYS


@pytest.mark.asyncio
async def test_background_job_and_deferred_cleanup_supervised_shutdown(tmp_path):
    from backend.services.background_job import BackgroundJobStore
    from tg_signer.async_utils import schedule_deferred_cleanup

    runtime_ctx = reset_runtime_context()
    try:
        mgr = BackgroundJobStore(root=tmp_path)
        job = mgr.create_job(kind="test")
        job_id = job["job_id"]

        started = asyncio.Event()

        async def long_job():
            started.set()
            await asyncio.sleep(60)

        bg_task = mgr.start_background(job_id, long_job, name="bg-test-1")
        await started.wait()

        registry: dict = {}
        schedule_deferred_cleanup(
            task_key=("acc", "t1"),
            delay_seconds=60.0,
            registry=registry,
            active={("acc", "t1"): False},
            target={("acc", "t1"): ["log"]},
            description="test-deferred",
        )

        assert runtime_ctx.supervisor.active_count(group="background_jobs") == 1
        assert runtime_ctx.supervisor.active_count(group="deferred_cleanup") == 1

        res = await runtime_ctx.lifecycle.shutdown(task_timeout=1.0)
        assert res["supervisor"]["remaining"] == 0
        assert bg_task.cancelled() or bg_task.done()
        assert registry == {}

        # After shutdown, deferred cleanup should not spawn new background tasks
        schedule_deferred_cleanup(
            task_key=("acc", "t2"),
            delay_seconds=60.0,
            registry=registry,
            active={("acc", "t2"): False},
            target={("acc", "t2"): ["log"]},
            description="test-deferred-after-shutdown",
        )
        assert registry == {}
    finally:
        reset_runtime_context()


@pytest.mark.asyncio
async def test_runtime_lifecycle_closes_semantic_and_monitor_resources(monkeypatch):
    from backend import main as backend_main

    runtime_ctx = reset_runtime_context()
    closed: list[str] = []

    class FakeSemantic:
        async def close(self) -> None:
            closed.append("semantic")

    async def fake_close_monitor() -> None:
        closed.append("monitor_http")

    monkeypatch.setattr(
        "backend.services.semantic.runtime.get_active_semantic_runtime",
        lambda: FakeSemantic(),
    )
    monkeypatch.setattr(
        "tg_signer.core.monitor.close_monitor_http_client",
        fake_close_monitor,
    )

    async def _close_semantic() -> None:
        from backend.services.semantic.runtime import get_active_semantic_runtime

        active = get_active_semantic_runtime()
        if active is not None:
            await active.close()

    runtime_ctx.resources.register("monitor_http_client", fake_close_monitor)
    runtime_ctx.resources.register("semantic_runtime", _close_semantic)

    # Ensure shutdown triggers runtime_ctx.lifecycle.shutdown() cleanly
    monkeypatch.setattr(backend_main, "shutdown_scheduler", lambda **_kw: None)
    await backend_main.on_shutdown()
    assert "semantic" in closed
    assert "monitor_http" in closed
