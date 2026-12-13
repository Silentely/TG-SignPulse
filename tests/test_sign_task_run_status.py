"""运行状态纯函数测试。"""

from __future__ import annotations

import asyncio

import pytest

from backend.services.sign_task_run_status import (
    PHASE_COOLDOWN,
    PHASE_FINALIZING,
    PHASE_STARTING,
    RUN_STATE_CANCELLED,
    RUN_STATE_FINISHED,
    RUN_STATE_RUNNING,
    RUN_STATE_TIMEOUT,
    build_run_status,
    build_runner_failure_result,
    idle_running_placeholder,
    is_timeout_error_message,
    make_task_key,
    resolve_effective_retry_count,
    resolve_stored_run_status,
    summarize_active_run,
)


def test_make_task_key():
    assert make_task_key("a", "t") == ("a", "t")
    assert make_task_key(None, None) == ("", "")  # type: ignore[arg-type]


def test_build_run_status_defaults():
    st = build_run_status(
        run_id="r1",
        state="running",
        default_started_at="2026-01-01T00:00:00Z",
    )
    assert st["run_id"] == "r1"
    assert st["state"] == "running"
    assert st["started_at"] == "2026-01-01T00:00:00Z"
    assert st["finished_at"] is None
    assert st["success"] is None
    assert st["phase"] == PHASE_STARTING


def test_build_run_status_terminal_clears_phase():
    st = build_run_status(
        run_id="r1",
        state=RUN_STATE_FINISHED,
        phase=PHASE_COOLDOWN,
        success=True,
        default_started_at="t0",
    )
    assert st["phase"] is None
    assert st["success"] is True


def test_build_run_status_timeout_and_fields():
    st = build_run_status(
        run_id="r1",
        state=RUN_STATE_TIMEOUT,
        success=False,
        error="任务执行超时（30秒），已强制终止",
        failure_category="timeout",
        timeout_seconds=30,
        retry_count_effective=2,
        account_name="acc",
        task_name="daily",
        default_started_at="t0",
    )
    assert st["state"] == RUN_STATE_TIMEOUT
    assert st["failure_category"] == "timeout"
    assert st["timeout_seconds"] == 30
    assert st["retry_count_effective"] == 2
    assert st["account_name"] == "acc"
    assert st["phase"] is None


def test_build_run_status_preserves_workflow_path_field():
    st = build_run_status(
        run_id="r1",
        state=RUN_STATE_FINISHED,
        success=True,
        workflow_path=["s1", "s2"],
    )
    assert st["workflow_path"] == ["s1", "s2"]


def test_idle_running_placeholder():
    st = idle_running_placeholder(started_at="t0")
    assert st["state"] == "running"
    assert st["run_id"] == ""
    assert st["started_at"] == "t0"
    assert st["phase"] == PHASE_STARTING


def test_resolve_stored_run_status_idle_and_stale():
    idle = resolve_stored_run_status(None, requested_run_id="r1")
    assert idle["state"] == "idle"
    assert idle["run_id"] == "r1"

    current = build_run_status(run_id="r2", state="finished", default_started_at="t")
    stale = resolve_stored_run_status(current, requested_run_id="r1")
    assert stale["state"] == "stale"
    same = resolve_stored_run_status(current, requested_run_id="r2")
    assert same["state"] == "finished"
    assert same["run_id"] == "r2"


def test_build_runner_failure_result():
    c = build_runner_failure_result(cancelled=True)
    assert c["error"] == "Task execution cancelled"
    assert c["timed_out"] is False
    assert c.get("failure_category") is None
    f = build_runner_failure_result(error="boom")
    assert f["error"] == "boom"
    assert f["success"] is False
    assert f.get("failure_category") is None
    t = build_runner_failure_result(
        error="任务执行超时（10秒），已强制终止",
    )
    assert t["timed_out"] is True
    assert t.get("failure_category") == "timeout"


def test_resolve_terminal_failure_category():
    from backend.services.sign_task_run_status import (
        RUN_STATE_CANCELLED,
        RUN_STATE_FINISHED,
        RUN_STATE_TIMEOUT,
        resolve_terminal_failure_category,
    )

    assert (
        resolve_terminal_failure_category(
            state=RUN_STATE_FINISHED, success=True, error="x"
        )
        is None
    )
    assert (
        resolve_terminal_failure_category(
            state=RUN_STATE_CANCELLED,
            success=False,
            error="Task execution cancelled",
        )
        is None
    )
    assert (
        resolve_terminal_failure_category(
            state=RUN_STATE_TIMEOUT, success=False, error="timeout"
        )
        == "timeout"
    )
    assert (
        resolve_terminal_failure_category(
            state=RUN_STATE_FINISHED,
            success=False,
            result_category="session_invalid",
            error="other",
        )
        == "session_invalid"
    )
    cat = resolve_terminal_failure_category(
        state=RUN_STATE_FINISHED,
        success=False,
        error="invalid session / needs relogin",
    )
    assert cat == "session_invalid"


def test_resolve_effective_retry_count():
    assert resolve_effective_retry_count({}, 5) == 5
    assert resolve_effective_retry_count(None, 4) == 4
    assert resolve_effective_retry_count({"retry_count": 2}, 9) == 2
    assert resolve_effective_retry_count({"retry_count": "7"}, 1) == 7
    assert resolve_effective_retry_count({"retry_count": "bad"}, 3) == 3
    # 夹紧
    assert resolve_effective_retry_count({"retry_count": 999}, 1, max_v=99) == 99


def test_summarize_active_run():
    running = build_run_status(
        run_id="r1",
        state=RUN_STATE_RUNNING,
        phase=PHASE_COOLDOWN,
        phase_detail="冷却 3 秒",
        wait_seconds=3,
        account_name="a",
        task_name="t",
        default_started_at="t0",
    )
    s = summarize_active_run(running)
    assert s is not None
    assert s["phase"] == PHASE_COOLDOWN
    assert s["wait_seconds"] == 3
    assert (
        summarize_active_run(
            build_run_status(
                run_id="x", state=RUN_STATE_FINISHED, default_started_at="t"
            )
        )
        is None
    )


def test_is_timeout_error_message():
    assert is_timeout_error_message("任务执行超时（30秒），已强制终止")
    assert not is_timeout_error_message("按钮未找到")


def test_list_active_runs_and_resolve_for_task():
    """SignTaskService 活跃 run 列表与任务挂载逻辑（不连 Telegram）。"""
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._run_statuses = {
        ("acc1", "daily"): build_run_status(
            run_id="r1",
            state=RUN_STATE_RUNNING,
            phase=PHASE_COOLDOWN,
            phase_detail="冷却",
            account_name="acc1",
            task_name="daily",
            started_at="2026-07-19T10:00:00+00:00",
            default_started_at="2026-07-19T10:00:00+00:00",
        ),
        ("acc2", "other"): build_run_status(
            run_id="r2",
            state=RUN_STATE_FINISHED,
            success=True,
            account_name="acc2",
            task_name="other",
            default_started_at="t",
        ),
    }

    runs = SignTaskService.list_active_runs(svc)
    assert len(runs) == 1
    assert runs[0]["task_name"] == "daily"
    assert runs[0]["phase"] == PHASE_COOLDOWN

    task = {
        "name": "daily",
        "account_name": "acc1",
        "account_names": ["acc1", "acc2"],
    }
    ar = SignTaskService._resolve_active_run_for_task(svc, task)
    assert ar is not None
    assert ar["run_id"] == "r1"

    attached = SignTaskService._attach_active_runs(
        svc,
        [task, {"name": "other", "account_name": "acc2", "account_names": ["acc2"]}],
    )
    assert attached[0]["active_run"] is not None
    assert attached[1]["active_run"] is None


def test_resolve_effective_retry_key_presence_contract():
    """仅键存在才用任务值；缺省键走全局（C3 契约）。"""
    assert resolve_effective_retry_count({"name": "x"}, 5) == 5
    assert resolve_effective_retry_count({"retry_count": 0}, 5) == 0
    assert resolve_effective_retry_count({"retry_count": None}, 5) == 5


def test_cancel_task_run_no_background():
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._run_statuses = {}
    svc._background_run_tasks = {}
    svc._active_tasks = {}
    svc._active_logs = {}
    res = SignTaskService.cancel_task_run(svc, "acc1", "daily")
    assert res["ok"] is False


def test_rename_account_references_migrates_runtime_maps():
    """改名后运行态 map 的 (account, task) 键必须一并迁移，
    否则新名查 status/cancel 会 miss、后台任务成为孤儿。"""
    from unittest.mock import MagicMock, patch

    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc.signs_dir = MagicMock()
    svc.signs_dir.glob.return_value = []
    svc.run_history_dir = MagicMock()
    svc.run_history_dir.glob.return_value = []
    # 六张运行态 map 各放一条旧账号键
    svc._active_logs = {("old_acc", "t1"): ["log"]}
    svc._active_tasks = {("old_acc", "t1"): True}
    svc._cleanup_tasks = {("old_acc", "t1"): MagicMock()}
    svc._run_statuses = {("old_acc", "t1"): {"run_id": "r1"}}
    svc._run_status_cleanup_tasks = {("old_acc", "t1"): MagicMock()}
    svc._background_run_tasks = {("old_acc", "t1"): MagicMock()}
    svc._account_last_run_end = {"old_acc": 123.0}
    svc._cache_refresh_deferred = 0

    with (
        patch(
            "backend.services.sign_task_crud.rebuild_index_from_history_files",
            return_value=None,
        ),
        patch.object(
            SignTaskService, "_refresh_tasks_cache_after_write", return_value=None
        ),
    ):
        SignTaskService.rename_account_references(svc, "old_acc", "new_acc")

    for mapping_name in (
        "_active_logs",
        "_active_tasks",
        "_cleanup_tasks",
        "_run_statuses",
        "_run_status_cleanup_tasks",
        "_background_run_tasks",
    ):
        mapping = getattr(svc, mapping_name)
        assert ("new_acc", "t1") in mapping
        assert ("old_acc", "t1") not in mapping
    assert svc._account_last_run_end == {"new_acc": 123.0}


def test_cancel_task_run_cancels_background():
    from unittest.mock import MagicMock

    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    bg = MagicMock()
    bg.done.return_value = False
    svc._run_statuses = {("acc1", "daily"): {"run_id": "r1", "state": "running"}}
    svc._background_run_tasks = {("acc1", "daily"): bg}
    svc._active_tasks = {("acc1", "daily"): True}
    svc._active_logs = {("acc1", "daily"): []}
    res = SignTaskService.cancel_task_run(svc, "acc1", "daily", run_id="r1")
    assert res["ok"] is True
    assert res["cancelled"] is True
    bg.cancel.assert_called_once()


def test_cancel_task_run_run_id_mismatch():
    from unittest.mock import MagicMock

    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    bg = MagicMock()
    bg.done.return_value = False
    svc._run_statuses = {("acc1", "daily"): {"run_id": "r1", "state": "running"}}
    svc._background_run_tasks = {("acc1", "daily"): bg}
    svc._active_tasks = {("acc1", "daily"): True}
    svc._active_logs = {}
    res = SignTaskService.cancel_task_run(svc, "acc1", "daily", run_id="other")
    assert res["ok"] is False
    assert res["cancelled"] is False
    bg.cancel.assert_not_called()


def _make_handle_registry_svc():
    """构造仅含运行态容器的 SignTaskService 替身（绕过 __init__ 的文件系统依赖）。"""
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._background_run_tasks = {}
    svc._active_tasks = {}
    svc._active_logs = {}
    svc._cleanup_tasks = {}
    svc._run_statuses = {}
    svc._run_status_cleanup_tasks = {}
    svc._account_last_run_end = {}
    return svc


@pytest.mark.asyncio
async def test_run_task_with_logs_registers_and_unregisters_handle():
    """调度器/ChatOps 直接调用 run_task_with_logs：必须登记句柄，取消接口才找得到。"""
    from unittest.mock import patch

    svc = _make_handle_registry_svc()
    seen = {}

    async def fake_execute(s, acc, task, run_id=None):
        seen["handle"] = s._background_run_tasks.get(s._task_key(acc, task))
        return {"success": True, "output": ""}

    with patch("backend.services.sign_task_runner.execute_sign_task", fake_execute):
        out = await svc.run_task_with_logs("acc1", "daily")

    assert out["success"] is True
    # 执行期间句柄即当前协程，cancel_task_run 据此可协作式取消
    assert seen["handle"] is asyncio.current_task()
    # 正常结束后摘除，避免残留指向已完成协程的句柄
    assert svc._background_run_tasks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected_state"),
    [
        ({"success": True}, RUN_STATE_FINISHED),
        ({"success": False, "error": "签到失败"}, RUN_STATE_FINISHED),
        ({"success": False, "timed_out": True}, RUN_STATE_TIMEOUT),
        (RuntimeError("收尾失败"), RUN_STATE_FINISHED),
        (asyncio.CancelledError(), RUN_STATE_CANCELLED),
    ],
)
async def test_scheduled_run_publishes_terminal_status_and_allows_next_run(
    monkeypatch, result, expected_state
):
    from backend.services.task_log_broadcaster import get_task_log_broadcaster

    svc = _make_handle_registry_svc()
    done_events = []
    broadcaster = get_task_log_broadcaster()
    monkeypatch.setattr(
        broadcaster,
        "publish_done_nowait",
        lambda key, event: done_events.append((key, event)),
    )
    monkeypatch.setattr(svc, "_schedule_run_status_cleanup", lambda *args: None)

    async def fake_execute(service, account, task, run_id, *, force):
        assert force is False
        # 走执行器的重入检查及真实运行状态写入，无需连接 Telegram。
        if service.is_task_running(task, account, run_id=run_id):
            return {"success": False, "error": "任务已经在运行中"}
        service._update_run_phase(account, task, run_id=run_id, phase=PHASE_FINALIZING)
        if run_id == "next-run":
            return {"success": True}
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(
        "backend.services.sign_task_runner.execute_sign_task", fake_execute
    )
    if isinstance(result, BaseException):
        with pytest.raises(type(result)):
            await svc.run_task_with_logs(
                "acc1", "daily", run_id="scheduled-run", force=False
            )
    else:
        assert (
            await svc.run_task_with_logs(
                "acc1", "daily", run_id="scheduled-run", force=False
            )
            == result
        )

    status = svc.get_task_run_status("acc1", "daily", run_id="scheduled-run")
    assert status["state"] == expected_state
    assert status["phase"] is None
    assert status["finished_at"]
    assert svc.list_active_runs() == []
    [(stream_key, done)] = done_events
    assert stream_key.run_id == "scheduled-run"
    assert done["state"] == expected_state
    assert done["is_running"] is False
    assert await svc.run_task_with_logs(
        "acc1", "daily", run_id="next-run", force=False
    ) == {"success": True}


@pytest.mark.asyncio
async def test_scheduled_replay_keeps_running_status_and_its_owner(monkeypatch):
    svc = _make_handle_registry_svc()
    finishing = asyncio.Event()
    release = asyncio.Event()

    async def fake_execute(service, account, task, run_id, *, force):
        service._update_run_phase(account, task, run_id=run_id, phase=PHASE_FINALIZING)
        finishing.set()
        await release.wait()
        return {"success": True}

    monkeypatch.setattr(
        "backend.services.sign_task_runner.execute_sign_task", fake_execute
    )
    monkeypatch.setattr(svc, "_schedule_run_status_cleanup", lambda *args: None)

    run = asyncio.create_task(svc.run_task_with_logs("acc1", "daily", force=False))
    try:
        await asyncio.wait_for(finishing.wait(), timeout=1)
        status = svc.get_task_run_status("acc1", "daily")
        assert status["run_id"]
        replay = await asyncio.wait_for(
            svc.run_task_with_logs(
                "acc1", "daily", run_id=status["run_id"], force=False
            ),
            timeout=1,
        )
        assert replay["error"] == "任务已经在运行中"
        assert svc.get_task_run_status("acc1", "daily") == status
        assert svc._background_run_tasks[("acc1", "daily")] is run
    finally:
        release.set()
        await run

    assert svc.get_task_run_status("acc1", "daily")["state"] == RUN_STATE_FINISHED
    assert svc.list_active_runs() == []


@pytest.mark.asyncio
async def test_run_task_with_logs_unregisters_handle_on_error():
    """执行抛错时 finally 同样摘除句柄，否则取消接口会命中已结束的运行。"""
    from unittest.mock import patch

    svc = _make_handle_registry_svc()

    async def boom(s, acc, task, run_id=None):
        raise RuntimeError("execute boom")

    with patch("backend.services.sign_task_runner.execute_sign_task", boom):
        with pytest.raises(RuntimeError, match="execute boom"):
            await svc.run_task_with_logs("acc1", "daily")

    assert svc._background_run_tasks == {}


@pytest.mark.asyncio
async def test_scheduler_triggered_run_cancelled_via_cancel_task_run():
    """调度触发的运行可被取消：句柄命中并 cancel，finally 回收句柄。"""
    from unittest.mock import patch

    svc = _make_handle_registry_svc()
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_execute(s, acc, task, run_id=None):
        started.set()
        await release.wait()
        return {"success": True, "output": ""}

    with patch("backend.services.sign_task_runner.execute_sign_task", fake_execute):
        runner = asyncio.ensure_future(svc.run_task_with_logs("acc1", "daily"))
        await started.wait()
        assert svc._background_run_tasks == {("acc1", "daily"): runner}

        res = svc.cancel_task_run("acc1", "daily")
        assert res["ok"] is True
        assert res["cancelled"] is True

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await runner

    assert svc._background_run_tasks == {}

    from backend.services.sign_task_run_status import (
        RUN_STATE_CANCELLED,
        RUN_STATE_FINISHED,
        RUN_STATE_IDLE,
        RUN_STATE_RUNNING,
        RUN_STATE_TIMEOUT,
        is_terminal_run_state,
    )

    assert is_terminal_run_state(RUN_STATE_FINISHED)
    assert is_terminal_run_state(RUN_STATE_CANCELLED)
    assert is_terminal_run_state(RUN_STATE_TIMEOUT)
    assert not is_terminal_run_state(RUN_STATE_RUNNING)
    assert not is_terminal_run_state(RUN_STATE_IDLE)


def test_prune_stale_does_not_drop_terminal_with_finished_at():
    """有 finished_at 的终态由 cleanup 定时器负责，prune 不立刻删。"""
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._active_tasks = {}
    svc._active_logs = {}
    svc._background_run_tasks = {}
    svc._cleanup_tasks = {}
    svc._run_status_cleanup_tasks = {}
    svc._account_last_run_end = {}
    svc._max_account_last_run_entries = 100
    svc._run_statuses = {
        ("a", "t"): build_run_status(
            run_id="r1",
            state=RUN_STATE_FINISHED,
            success=True,
            finished_at="2026-07-26T00:00:00+00:00",
            default_started_at="t0",
        ),
        ("b", "u"): build_run_status(
            run_id="r2",
            state=RUN_STATE_FINISHED,
            success=False,
            finished_at=None,
            default_started_at="t0",
        ),
    }
    SignTaskService._prune_stale_entries(svc)
    assert ("a", "t") in svc._run_statuses
    assert ("b", "u") not in svc._run_statuses


def test_build_cancel_run_response_and_mismatch():
    from backend.services.sign_task_run_status import (
        build_cancel_run_response,
        is_run_id_mismatch,
    )

    assert is_run_id_mismatch(None, "r1") is False
    assert is_run_id_mismatch({"run_id": "r1"}, None) is False
    assert is_run_id_mismatch({"run_id": "r1"}, "r1") is False
    assert is_run_id_mismatch({"run_id": "r1"}, "r2") is True
    resp = build_cancel_run_response(
        ok=False,
        cancelled=False,
        error="x",
        status={"run_id": "r1", "state": "running"},
        requested_run_id="r2",
    )
    assert resp["ok"] is False
    assert resp["cancelled"] is False
    assert resp["error"] == "x"
    assert resp["status"]["state"] == "stale"


def test_schedule_run_status_cleanup_replacement_survives_old_cancel():
    """旧 run_status 清理任务被取消后，其 finally 不得误删新注册的清理任务（竞态回归）。"""
    import asyncio

    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._active_tasks = {}
    svc._run_statuses = {}
    svc._run_status_cleanup_tasks = {}

    async def scenario():
        svc._schedule_run_status_cleanup("acc", "t")
        first = svc._run_status_cleanup_tasks[("acc", "t")]
        # 让 first 真正启动并悬挂在 sleep(600)，否则取消未启动任务不会执行 finally
        await asyncio.sleep(0)
        assert not first.done()

        # 第二次调度：取消 first 并注册 second
        svc._schedule_run_status_cleanup("acc", "t")
        second = svc._run_status_cleanup_tasks[("acc", "t")]
        assert second is not first

        # 让事件循环处理 first 的取消（CancelledError → finally → pop）
        for _ in range(5):
            await asyncio.sleep(0)

        assert first.cancelled()
        # 竞态 bug 下：second 的条目被 first 的 finally 误删，此处将断言失败
        assert svc._run_status_cleanup_tasks.get(("acc", "t")) is second
        assert not second.done()

        # 收尾：取消 second，避免悬挂任务
        second.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert second.done()

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_drain_background_runs():
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService()
    finished = []

    async def _mock_task(name: str, delay: float):
        await asyncio.sleep(delay)
        finished.append(name)

    t1 = asyncio.create_task(_mock_task("t1", 0.02))
    t2 = asyncio.create_task(_mock_task("t2", 0.04))

    svc._background_run_tasks[("acc", "t1")] = t1
    svc._background_run_tasks[("acc", "t2")] = t2

    await svc.drain_background_runs(timeout=2.0)
    assert finished == ["t1", "t2"]
    assert t1.done() and t2.done()


@pytest.mark.asyncio
async def test_drain_background_runs_timeout_cancels():
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService()

    async def _long_task():
        await asyncio.sleep(10.0)

    t = asyncio.create_task(_long_task())
    svc._background_run_tasks[("acc", "long")] = t

    await svc.drain_background_runs(timeout=0.05)
    assert t.cancelled() or t.done()


def test_start_task_run_registers_task_before_runner_first_yield(monkeypatch):
    import asyncio

    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._active_tasks = {}
    svc._run_statuses = {}
    svc._run_status_cleanup_tasks = {}
    svc._background_run_tasks = {}
    svc._draining = False

    async def fake_run_task_with_logs(*args, **kwargs):
        await asyncio.sleep(0)
        return {"success": True}

    monkeypatch.setattr(svc, "get_task", lambda *args, **kwargs: {"name": "task"})
    monkeypatch.setattr(svc, "run_task_with_logs", fake_run_task_with_logs)
    monkeypatch.setattr(svc, "_set_run_status", lambda *args, **kwargs: kwargs)
    monkeypatch.setattr(svc, "_schedule_run_status_cleanup", lambda *args: None)

    async def scenario():
        await svc.start_task_run("acc", "task")
        assert ("acc", "task") in svc._background_run_tasks
        for task in tuple(svc._background_run_tasks.values()):
            task.cancel()
        await asyncio.gather(
            *svc._background_run_tasks.values(), return_exceptions=True
        )

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_run_task_with_logs_rejects_new_runs_after_shutdown():
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._background_run_tasks = {}
    svc._draining = False
    svc.begin_shutdown()

    with pytest.raises(RuntimeError, match="正在停机"):
        await svc.run_task_with_logs("acc", "task")


def test_is_task_running_with_own_run_id():
    """验证 is_task_running 在自身 run_id 匹配时不会误判为外部冲突自锁。"""
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService.__new__(SignTaskService)
    svc._active_tasks = {}
    svc._run_statuses = {
        ("acc1", "daily"): {
            "run_id": "run-123",
            "state": "running",
        }
    }
    svc._task_key = lambda a, t: (a, t)

    # 1. 相同 run_id，不视为外部冲突
    assert not svc.is_task_running("daily", "acc1", run_id="run-123")

    # 2. 不同 run_id 或未提供 run_id，视为冲突
    assert svc.is_task_running("daily", "acc1", run_id="run-456")
    assert svc.is_task_running("daily", "acc1", run_id=None)

    # 3. 不带 account_name 时的检查
    assert not svc.is_task_running("daily", run_id="run-123")
    assert svc.is_task_running("daily", run_id="run-456")

    # 4. 若 active_tasks 为 True（已进入执行锁内部），始终判定为运行中
    svc._active_tasks[("acc1", "daily")] = True
    assert svc.is_task_running("daily", "acc1", run_id="run-123")
