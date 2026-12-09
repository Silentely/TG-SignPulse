import asyncio

import pytest

from tg_signer.runtime import (
    CancellationToken,
    ErrorCategory,
    ErrorClassifier,
    ExecutionContext,
    LifecycleState,
    ResourceManager,
    RunStatus,
    RuntimeContext,
    RuntimeSettingsProvider,
    TaskSupervisor,
    get_runtime_context,
    reset_runtime_context,
)


@pytest.mark.asyncio
async def test_cancellation_token_propagation_and_task_binding():
    parent = CancellationToken()
    child = parent.create_child()
    seen_reasons: list[str] = []
    child.add_callback(seen_reasons.append)

    def bad_cb(_reason: str) -> None:
        raise RuntimeError("boom")

    parent.add_callback(bad_cb)

    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        await asyncio.sleep(60)

    task = asyncio.create_task(worker())
    parent.bind_task(task)
    await started.wait()

    assert await parent.wait(timeout=0.01) is False
    assert parent.cancel("stop_now") is True
    assert parent.cancel("again") is False
    assert child.is_cancelled is True
    assert child.reason == "stop_now"
    assert seen_reasons == ["stop_now"]
    assert await parent.wait() is True

    with pytest.raises(asyncio.CancelledError):
        child.raise_if_cancelled()

    with pytest.raises(asyncio.CancelledError):
        await task

    # Already-cancelled parent propagates immediately to new child/callback/task
    late_child = parent.create_child()
    assert late_child.is_cancelled is True
    late_reasons: list[str] = []
    parent.add_callback(late_reasons.append)
    assert late_reasons == ["stop_now"]

    late_task = asyncio.create_task(asyncio.sleep(10))
    parent.bind_task(late_task)
    with pytest.raises(asyncio.CancelledError):
        await late_task


def test_error_classifier_categories():
    clf = ErrorClassifier()

    class FloodWait(Exception):
        def __init__(self, value: int) -> None:
            super().__init__(f"FLOOD_WAIT_{value}")
            self.value = value

    class Unauthorized(Exception):
        pass

    class Forbidden(Exception):
        pass

    class UncertainReceiptError(Exception):
        pass

    assert clf.classify(asyncio.CancelledError()).category == ErrorCategory.CANCELLED
    assert clf.classify(asyncio.TimeoutError()).category == ErrorCategory.TIMEOUT

    fw = clf.classify(FloodWait(42))
    assert fw.category == ErrorCategory.FLOOD_WAIT
    assert fw.retryable is True
    assert fw.retry_after_seconds == 42.0

    fw_msg = clf.classify(RuntimeError("Telegram FLOOD_WAIT: wait of 15 seconds"))
    assert fw_msg.category == ErrorCategory.FLOOD_WAIT
    assert fw_msg.retry_after_seconds == 15.0

    # 回归：即便异常带显式 retryable=True，也不能被泛化 retryable 分支吞掉，
    # 必须仍按 FloodWait 分类并保留 retry_after_seconds。
    ExplicitFlood = type(
        "ExplicitFloodWaitError",
        (Exception,),
        {"value": 7, "retryable": True, "failure_code": "x"},
    )
    fw_explicit = clf.classify(ExplicitFlood("FLOOD_WAIT"))
    assert fw_explicit.category == ErrorCategory.FLOOD_WAIT
    assert fw_explicit.retryable is True
    assert fw_explicit.retry_after_seconds == 7.0

    assert clf.classify(Unauthorized("AUTH_KEY_UNREGISTERED")).retryable is False
    assert (
        clf.classify(Unauthorized("AUTH_KEY_UNREGISTERED")).category
        == ErrorCategory.SESSION_INVALID
    )
    assert clf.classify(Forbidden("CHAT_WRITE_FORBIDDEN")).category == (
        ErrorCategory.PERMISSION_DENIED
    )
    assert clf.classify(UncertainReceiptError("uncertain")).category == (
        ErrorCategory.UNCERTAIN_SIDE_EFFECT
    )
    assert clf.classify(ConnectionError("connection reset")).retryable is True
    assert (
        clf.classify(ConnectionError("connection reset")).category
        == ErrorCategory.TRANSIENT_NETWORK
    )
    assert clf.classify(ValueError("bad input")).category == (
        ErrorCategory.NON_RETRYABLE_BUSINESS
    )
    assert (
        clf.classify(RuntimeError("something else")).category == ErrorCategory.UNKNOWN
    )


def test_runtime_settings_provider_precedence_and_types(monkeypatch):
    monkeypatch.setenv("TGSP_TEST_INT", "12")
    monkeypatch.setenv("TGSP_TEST_BOOL", "true")

    dynamic = {"timeout": "3.5", "flag": "off"}
    provider = RuntimeSettingsProvider(
        loader=lambda: dynamic,
        defaults={"timeout": 1.0, "fallback_only": "ok"},
    )

    assert provider.get_float("timeout", 0.5) == 3.5
    assert provider.get_bool("flag", True) is False
    assert provider.get_int("missing", 5, env_key="TGSP_TEST_INT") == 12
    assert provider.get_bool("missing_bool", False, env_key="TGSP_TEST_BOOL") is True
    assert provider.get("fallback_only") == "ok"

    provider.set_override("timeout", 9.0)
    assert provider.get_float("timeout", 0.5) == 9.0
    assert provider.get_int("bad_int", 7, minimum=10) == 10
    assert provider.get_float("bad_float", 2.0, minimum=5.0) == 5.0
    assert provider.snapshot()["timeout"] == 9.0

    provider.clear_override("timeout")
    assert provider.get_float("timeout", 0.5) == 3.5
    provider.clear_overrides()
    provider.set_loader(None)
    assert provider.get_float("timeout", 0.5) == 1.0


@pytest.mark.asyncio
async def test_resource_manager_lifo_isolation_and_timeout():
    mgr = ResourceManager(default_timeout=0.05)
    closed_order: list[str] = []

    def sync_close() -> None:
        closed_order.append("first")

    async def failing_close() -> None:
        closed_order.append("second_fail")
        raise RuntimeError("close failed")

    async def slow_close() -> None:
        closed_order.append("third_slow")
        await asyncio.sleep(5.0)

    mgr.register("first", sync_close)
    mgr.register("second", failing_close)
    mgr.register("third", slow_close, timeout=0.02)
    mgr.register("temp", lambda: None)
    assert mgr.unregister("temp") is True
    assert mgr.registered_names() == ["first", "second", "third"]

    results = await mgr.close_all()
    assert closed_order == ["third_slow", "second_fail", "first"]
    assert results["first"] == "ok"
    assert results["second"].startswith("error:")
    assert results["third"].startswith("timeout")
    assert mgr.registered_names() == []


@pytest.mark.asyncio
async def test_task_supervisor_spawn_replace_cancel_and_shutdown():
    sup = TaskSupervisor(name="test")
    gate = asyncio.Event()

    async def waiter() -> None:
        await gate.wait()

    t1 = sup.spawn(waiter(), name="job-a", group="jobs")
    assert sup.active_count() == 1
    assert sup.active_count(group="jobs") == 1
    assert sup.get("job-a") is t1
    assert len(sup.snapshot()) == 1

    with pytest.raises(ValueError):
        sup.spawn(waiter(), name="job-a", replace_existing=False)

    t2 = sup.spawn(waiter(), name="job-a", group="jobs", replace_existing=True)
    assert t2 is not t1
    with pytest.raises(asyncio.CancelledError):
        await t1

    # Failing task should be logged and auto-unregistered
    async def boom() -> None:
        raise RuntimeError("expected failure")

    t_err = sup.spawn(boom(), group="oneshot")
    await asyncio.sleep(0.02)
    assert t_err.done()
    assert sup.get(t_err.get_name()) is None

    # Cancel group + shutdown
    sup.spawn(waiter(), name="job-b", group="g2")
    assert sup.cancel_group("g2") == 1
    assert sup.cancel("nonexistent") is False

    summary = await sup.shutdown(timeout=1.0)
    assert summary["remaining"] == 0
    assert sup.is_closing is True

    with pytest.raises(RuntimeError):
        sup.spawn(waiter(), name="rejected")

    sup.reset()
    assert sup.is_closing is False


@pytest.mark.asyncio
async def test_run_manager_and_runtime_context_lifecycle():
    ctx_container = reset_runtime_context()
    assert get_runtime_context() is ctx_container
    assert isinstance(ctx_container, RuntimeContext)

    ctx_container.lifecycle.mark_starting()
    ctx_container.lifecycle.set_component_health("scheduler", "ok")
    ctx_container.lifecycle.mark_running()
    assert ctx_container.lifecycle.state == LifecycleState.RUNNING

    exec_ctx = ExecutionContext(account_name="acc1", task_name="daily")
    started = asyncio.Event()

    async def run_body() -> None:
        started.set()
        await asyncio.sleep(30)

    task = ctx_container.supervisor.spawn(run_body(), name="run-1", group="runs")
    handle = ctx_container.run_manager.register(exec_ctx, task)
    await started.wait()

    assert ctx_container.run_manager.get_by_run_id(exec_ctx.run_id) is handle
    assert ctx_container.run_manager.get_by_key(("acc1", "daily")) is handle
    assert ctx_container.run_manager.active_count_for_account("acc1") == 1

    # Identity mismatch should not remove active handle
    dummy_task = asyncio.create_task(asyncio.sleep(0))
    await dummy_task
    assert (
        ctx_container.run_manager.unregister_by_key(
            ("acc1", "daily"), expected_task=dummy_task
        )
        is False
    )

    assert ctx_container.run_manager.cancel_by_run_id(exec_ctx.run_id) is True
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (
        ctx_container.run_manager.complete(
            exec_ctx.run_id, status=RunStatus.CANCELLED, expected_task=task
        )
        is True
    )
    assert ctx_container.run_manager.active_count_for_account("acc1") == 0

    diag = ctx_container.diagnostics()
    assert diag["lifecycle"]["state"] == "running"

    closed: list[str] = []
    ctx_container.resources.register("dummy", lambda: closed.append("done"))
    shutdown_res = await ctx_container.lifecycle.shutdown(task_timeout=1.0)
    assert ctx_container.lifecycle.state == LifecycleState.STOPPED
    assert closed == ["done"]
    assert shutdown_res["resources"]["dummy"] == "ok"
    reset_runtime_context()
