from __future__ import annotations

import asyncio

import pytest

from backend.services.sign_task_context import TaskExecutionContext, TaskPhase


def test_task_context_complete_transition_matrix():
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1", run_id="r1")
    assert ctx.phase == TaskPhase.STARTING

    # 1. Disallowed skips
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.RUNNING)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.FINALIZING)

    # 2. Advance to WAITING_LOCK
    ctx.transition_to(TaskPhase.WAITING_LOCK)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.FINALIZING)  # must not skip RUNNING

    # 3. Advance to RUNNING
    ctx.transition_to(TaskPhase.RUNNING)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.FINISHED)  # must not skip FINALIZING

    # 4. Advance to FINALIZING
    ctx.transition_to(TaskPhase.FINALIZING)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.RUNNING)  # cannot go backward

    # 5. Advance to terminal FINISHED
    ctx.transition_to(TaskPhase.FINISHED)

    # 6. Terminal immutability
    for terminal_target in (
        TaskPhase.STARTING,
        TaskPhase.RUNNING,
        TaskPhase.FAILED,
        TaskPhase.CANCELLED,
    ):
        with pytest.raises(ValueError):
            ctx.transition_to(terminal_target)

    # 7. Blackboard dict mutation blocked
    with pytest.raises(TypeError):
        ctx["phase"] = TaskPhase.RUNNING


def test_task_context_transition_to_failed():
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1")
    ctx.transition_to(TaskPhase.WAITING_LOCK)
    ctx.transition_to(TaskPhase.RUNNING)
    ctx.transition_to(TaskPhase.FINALIZING)
    ctx.transition_to(TaskPhase.FAILED)
    assert ctx.phase == TaskPhase.FAILED

    for terminal_target in (
        TaskPhase.STARTING,
        TaskPhase.WAITING_LOCK,
        TaskPhase.RUNNING,
        TaskPhase.FINALIZING,
        TaskPhase.FINISHED,
        TaskPhase.CANCELLED,
    ):
        with pytest.raises(ValueError):
            ctx.transition_to(terminal_target)


def test_task_context_transition_to_cancelled():
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1")
    ctx.transition_to(TaskPhase.WAITING_LOCK)
    ctx.transition_to(TaskPhase.RUNNING)
    ctx.transition_to(TaskPhase.FINALIZING)
    ctx.transition_to(TaskPhase.CANCELLED)
    assert ctx.phase == TaskPhase.CANCELLED
    for terminal_target in (
        TaskPhase.STARTING,
        TaskPhase.WAITING_LOCK,
        TaskPhase.RUNNING,
        TaskPhase.FINALIZING,
        TaskPhase.FINISHED,
        TaskPhase.FAILED,
    ):
        with pytest.raises(ValueError):
            ctx.transition_to(terminal_target)


def test_task_context_disallowed_backward_and_skip_transitions():
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1")
    # Skips from STARTING directly to terminal
    for target in (TaskPhase.FINISHED, TaskPhase.FAILED, TaskPhase.CANCELLED):
        with pytest.raises(ValueError):
            ctx.transition_to(target)

    ctx.transition_to(TaskPhase.WAITING_LOCK)
    # Backward from WAITING_LOCK to STARTING
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.STARTING)
    # Skips from WAITING_LOCK directly to terminal
    for target in (TaskPhase.FINISHED, TaskPhase.FAILED, TaskPhase.CANCELLED):
        with pytest.raises(ValueError):
            ctx.transition_to(target)

    ctx.transition_to(TaskPhase.RUNNING)
    # Backward from RUNNING
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.STARTING)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.WAITING_LOCK)
    # Skips from RUNNING directly to terminal
    for target in (TaskPhase.FAILED, TaskPhase.CANCELLED):
        with pytest.raises(ValueError):
            ctx.transition_to(target)

    ctx.transition_to(TaskPhase.FINALIZING)
    # Backward from FINALIZING
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.STARTING)
    with pytest.raises(ValueError):
        ctx.transition_to(TaskPhase.WAITING_LOCK)


def test_task_context_read_adapter_and_dict_compatibility():
    ctx = TaskExecutionContext(
        account_name="my_acc",
        task_name="my_task",
        run_id="run-123",
    )

    # __getitem__ access
    assert ctx["account_name"] == "my_acc"
    assert ctx["task_name"] == "my_task"
    assert ctx["run_id"] == "run-123"
    assert ctx["phase"] == TaskPhase.STARTING

    with pytest.raises(KeyError):
        _ = ctx["unknown_key"]

    # get() method
    assert ctx.get("account_name") == "my_acc"
    assert ctx.get("unknown_key") is None
    assert ctx.get("unknown_key", "default_val") == "default_val"

    # __contains__
    assert "account_name" in ctx
    assert "unknown_key" not in ctx

    # Direct attribute mutation is permitted
    ctx.error_msg = "test error"
    assert ctx.error_msg == "test error"
    assert ctx["error_msg"] == "test error"
    assert ctx.get("error_msg") == "test error"

    # Dict mutation via __setitem__ is blocked
    with pytest.raises(TypeError):
        ctx["error_msg"] = "should fail"


@pytest.mark.asyncio
async def test_runner_phases_lifecycle_transitions():
    from unittest.mock import AsyncMock, MagicMock, patch

    from backend.services.sign_task_runner import (
        _runner_acquire_lock,
        _runner_finalize,
    )

    svc = MagicMock()
    svc._active_logs = {}
    svc._cleanup_tasks = {}
    svc._active_tasks = {}
    svc._account_last_run_end = {}
    svc._account_cooldown_seconds = 0.0
    svc.is_draining = False
    svc.get_account_last_run_end.return_value = None
    svc.get_active_log_lines.return_value = []

    account_lock = asyncio.Lock()

    ctx = TaskExecutionContext(
        account_name="test_acc",
        task_name="test_task",
        run_id="run-test",
        task_key="test_acc:test_task",
        svc=svc,
        account_lock=account_lock,
    )

    assert ctx.phase == TaskPhase.STARTING

    async def _run_ok(state):
        assert state.phase == TaskPhase.RUNNING
        assert state.lock_acquired is True
        assert state.account_lock.owned is True
        state.success = True

    # Step through acquire lock -> run_task -> finalize (all under account lock)
    with (
        patch(
            "backend.services.sign_task_runner._runner_setup_logging",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_resolve_credentials",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_instantiate_signer",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_prepare_execution",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_execute_with_retry",
            side_effect=_run_ok,
        ),
        patch(
            "backend.services.sign_task_runner._runner_schedule_cleanup",
            new_callable=AsyncMock,
        ),
    ):
        await _runner_acquire_lock(ctx)

    assert ctx.phase == TaskPhase.FINISHED
    assert ctx.finalized is True
    assert ctx.lock_acquired is False
    assert ctx.account_lock.owned is False

    # Re-invoking finalize is idempotent
    await _runner_finalize(ctx)
    assert ctx.phase == TaskPhase.FINISHED


@pytest.mark.asyncio
async def test_runner_phases_lifecycle_transitions_failed():
    from unittest.mock import AsyncMock, MagicMock, patch

    from backend.services.sign_task_runner import (
        _runner_acquire_lock,
    )

    svc = MagicMock()
    svc._active_logs = {}
    svc._cleanup_tasks = {}
    svc._active_tasks = {}
    svc._account_last_run_end = {}
    svc._account_cooldown_seconds = 0.0
    svc.is_draining = False
    svc.get_account_last_run_end.return_value = None
    svc.get_active_log_lines.return_value = []

    account_lock = asyncio.Lock()

    ctx = TaskExecutionContext(
        account_name="test_acc",
        task_name="test_task",
        run_id="run-test",
        task_key="test_acc:test_task",
        svc=svc,
        account_lock=account_lock,
    )

    async def _run_fail(state):
        assert state.phase == TaskPhase.RUNNING
        assert state.lock_acquired is True
        raise RuntimeError("Task crashed")

    with (
        patch(
            "backend.services.sign_task_runner._runner_setup_logging",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_resolve_credentials",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_instantiate_signer",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_prepare_execution",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_execute_with_retry",
            side_effect=_run_fail,
        ),
        patch(
            "backend.services.sign_task_runner._runner_schedule_cleanup",
            new_callable=AsyncMock,
        ),
    ):
        await _runner_acquire_lock(ctx)

    assert ctx.phase == TaskPhase.FAILED
    assert ctx.finalized is True
    assert ctx.lock_acquired is False
    assert ctx.account_lock.owned is False


@pytest.mark.asyncio
async def test_runner_phases_lifecycle_transitions_cancelled():
    from unittest.mock import AsyncMock, MagicMock, patch

    from backend.services.sign_task_runner import (
        _runner_acquire_lock,
    )

    svc = MagicMock()
    svc._active_logs = {}
    svc._cleanup_tasks = {}
    svc._active_tasks = {}
    svc._account_last_run_end = {}
    svc._account_cooldown_seconds = 0.0
    svc.is_draining = False
    svc.get_account_last_run_end.return_value = None
    svc.get_active_log_lines.return_value = []

    account_lock = asyncio.Lock()

    ctx = TaskExecutionContext(
        account_name="test_acc",
        task_name="test_task",
        run_id="run-test",
        task_key="test_acc:test_task",
        svc=svc,
        account_lock=account_lock,
    )

    async def _run_cancel(state):
        assert state.phase == TaskPhase.RUNNING
        assert state.lock_acquired is True
        raise asyncio.CancelledError()

    with (
        patch(
            "backend.services.sign_task_runner._runner_setup_logging",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_resolve_credentials",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_instantiate_signer",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_prepare_execution",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.sign_task_runner._runner_execute_with_retry",
            side_effect=_run_cancel,
        ),
        patch(
            "backend.services.sign_task_runner._runner_schedule_cleanup",
            new_callable=AsyncMock,
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await _runner_acquire_lock(ctx)

    assert ctx.phase == TaskPhase.CANCELLED
    assert ctx.cancelled is True
    assert ctx.finalized is True
    assert ctx.lock_acquired is False
    assert ctx.account_lock.owned is False


def test_task_context_early_exit_finishes_to_terminal():
    """启动阶段即失败（未到 RUNNING）也能落终态。

    回归：早期 _runner_finalize 只在 phase==RUNNING 时推进 FINALIZING，
    导致配置加载失败等早退路径的 ctx 永远停在 STARTING/WAITING_LOCK。
    """
    # STARTING 直接收尾
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1")
    ctx.start_finalizing()
    assert ctx.phase == TaskPhase.FINALIZING
    ctx.finish(cancelled=False, success=False)
    assert ctx.phase == TaskPhase.FAILED

    # WAITING_LOCK 收尾（如锁等待中被取消）
    ctx2 = TaskExecutionContext(account_name="acc1", task_name="task1")
    ctx2.transition_to(TaskPhase.WAITING_LOCK)
    ctx2.start_finalizing()
    ctx2.finish(cancelled=True, success=False)
    assert ctx2.phase == TaskPhase.CANCELLED


def test_task_context_finish_requires_finalizing():
    """未进入 FINALIZING 直接 finish 应抛错；已终态则幂等。"""
    ctx = TaskExecutionContext(account_name="acc1", task_name="task1")
    with pytest.raises(ValueError):
        ctx.finish(cancelled=False, success=False)

    ctx.start_finalizing()
    ctx.finish(cancelled=False, success=True)
    assert ctx.phase == TaskPhase.FINISHED
    # 终态幂等
    ctx.finish(cancelled=True, success=False)
    assert ctx.phase == TaskPhase.FINISHED
