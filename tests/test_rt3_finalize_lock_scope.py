"""RT-3 回归测试：账号锁租约作用域覆盖 _runner_finalize。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import pytest

from backend.services import sign_task_runner as runner_mod
from backend.services.sign_task_runner import execute_sign_task
from backend.utils.account_locks import AccountLockLease
from tests.test_sign_task_runner import (
    FakeSigner,
    FakeSvc,
    _FakeConfigService,
    _FakeSettings,
)

VALID_TASK_CFG = {
    "chats": [
        {
            "chat_id": 1001,
            "actions": [{"action": 1, "text": "/sign"}],
        }
    ]
}


def _patch_runner_env(monkeypatch, tmp_path):
    """隔离 runner 外部依赖，保留真实 asyncio.sleep 以便并发时序测试。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(runner_mod, "settings", _FakeSettings(session_dir))
    monkeypatch.setattr(
        "backend.services.sign_task_notify.check_account_before_task",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "backend.services.flood_backoff.get_flood_backoff_manager",
        lambda: type("_NoCool", (), {"is_cooling_down": lambda self, _a: (False, 0)})(),
    )
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfigService()
    )
    monkeypatch.setattr("backend.utils.tg_session.get_session_mode", lambda: "file")
    monkeypatch.setattr(
        "backend.utils.tg_session.load_account_session_string",
        lambda *a, **kw: "fake-session-str",
    )
    monkeypatch.setattr(
        "backend.services.sign_task_backend.BackendUserSigner", FakeSigner
    )
    monkeypatch.setattr(
        runner_mod, "_runner_record_artifact", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        runner_mod, "_runner_schedule_cleanup", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        runner_mod, "_runner_send_notifications", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        runner_mod, "_runner_adaptive_reschedule", AsyncMock(return_value=None)
    )
    FakeSigner.instances.clear()
    FakeSigner.behavior = None


@pytest.mark.asyncio
async def test_concurrent_same_account_tasks_serialize_across_finalize(
    monkeypatch, tmp_path, caplog
):
    """任务 A 在 finalize（补抓消息）处阻塞时，同账号任务 B 必须等 A finalize 完成才能进入 run，
    且无重复 release 告警，B 的冷却判断能看到 A 在锁内写入的 _account_last_run_end。"""
    _patch_runner_env(monkeypatch, tmp_path)

    svc = FakeSvc(task_cfg=VALID_TASK_CFG)
    svc._account_cooldown_seconds = 0.05

    events: List[str] = []
    finalize_entered = asyncio.Event()
    release_finalize = asyncio.Event()
    observed_leases: List[AccountLockLease] = []

    original_finalize = runner_mod._runner_finalize

    async def _wrapped_finalize(state):
        if not state.get("finalized"):
            observed_leases.append(state["account_lock"])
            assert state["lock_acquired"] is True
            assert state["account_lock"].owned is True
            events.append(f"{state['task_name']}:finalize_start")
            await original_finalize(state)
            events.append(f"{state['task_name']}:finalize_end")
        else:
            await original_finalize(state)

    async def _fetch_history(signer, task_cfg):
        if "task_a:finalize_start" in events and not release_finalize.is_set():
            events.append("task_a:fetch_start")
            finalize_entered.set()
            await release_finalize.wait()
            events.append("task_a:fetch_end")
        return "bot reply"

    svc._fetch_last_target_message_from_chat_history = _fetch_history

    async def _signer_behavior(_calls: int):
        # 根据当前活跃任务推断正在跑的是 A 还是 B
        current = "task_a" if "task_a:run" not in events else "task_b"
        events.append(f"{current}:run")

    FakeSigner.behavior = _signer_behavior

    cooldown_sleeps: List[float] = []
    real_sleep = asyncio.sleep

    async def _tracking_sleep(seconds: float):
        if seconds > 0:
            cooldown_sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(runner_mod, "_runner_finalize", _wrapped_finalize)
    monkeypatch.setattr(runner_mod.asyncio, "sleep", _tracking_sleep)

    with caplog.at_level(logging.WARNING, logger="backend.account_locks"):
        task_a = asyncio.create_task(
            execute_sign_task(svc, "acc1", "task_a", run_id="run-a")
        )
        await asyncio.wait_for(finalize_entered.wait(), timeout=2.0)

        # A 正在 finalize 补抓阶段持锁，启动同账号任务 B
        task_b = asyncio.create_task(
            execute_sign_task(svc, "acc1", "task_b", run_id="run-b")
        )
        await real_sleep(0.05)

        # B 在 A finalize 结束前绝对不能进入 run
        assert "task_b:run" not in events

        # 放行 A 的 finalize
        release_finalize.set()
        res_a, res_b = await asyncio.wait_for(
            asyncio.gather(task_a, task_b), timeout=3.0
        )

    assert res_a["success"] is True
    assert res_b["success"] is True

    # 严格顺序：A 的 finalize 完全结束后，B 才进入 run
    assert events.index("task_a:finalize_end") < events.index("task_b:run")
    # A 在锁内更新了 _account_last_run_end，因此 B 获取锁后看到了冷却等待
    assert len(cooldown_sleeps) >= 1
    assert svc.get_account_last_run_end("acc1") is not None

    # 结束后所有租约均已释放，且无重复释放告警
    for lease in observed_leases:
        assert lease.owned is False
    assert "跳过释放非本流程持有的账号锁" not in caplog.text


@pytest.mark.asyncio
async def test_exception_in_run_finalizes_once_under_lock_and_releases_once(
    monkeypatch, tmp_path, caplog
):
    """run 抛异常时：先在锁内 finalize（恰好一次），再释放锁（恰好一次）。"""
    _patch_runner_env(monkeypatch, tmp_path)
    svc = FakeSvc(task_cfg=VALID_TASK_CFG)

    finalize_calls = 0
    release_calls = 0
    finalize_saw_owned = None

    original_finalize = runner_mod._runner_finalize

    async def _wrapped_finalize(state):
        nonlocal finalize_calls, finalize_saw_owned
        if not state.get("finalized"):
            finalize_calls += 1
            finalize_saw_owned = (
                state["lock_acquired"],
                state["account_lock"].owned,
            )
        await original_finalize(state)

    original_release = AccountLockLease.release

    def _counting_release(self):
        nonlocal release_calls
        release_calls += 1
        return original_release(self)

    async def _boom(_calls: int):
        raise RuntimeError("boom in run")

    FakeSigner.behavior = _boom
    monkeypatch.setattr(runner_mod, "_runner_finalize", _wrapped_finalize)
    monkeypatch.setattr(AccountLockLease, "release", _counting_release)

    with caplog.at_level(logging.WARNING, logger="backend.account_locks"):
        result = await execute_sign_task(svc, "acc1", "task_err", run_id="run-err")

    assert result["success"] is False
    assert "boom in run" in (result.get("error") or "")
    assert finalize_calls == 1
    assert finalize_saw_owned == (True, True)
    assert release_calls == 1
    assert "跳过释放非本流程持有的账号锁" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_in_run_finalizes_once_under_lock_without_history(
    monkeypatch, tmp_path, caplog
):
    """run 被取消时：先在锁内 finalize（恰好一次、不写历史不发通知），再释放锁（恰好一次）。"""
    _patch_runner_env(monkeypatch, tmp_path)
    svc = FakeSvc(task_cfg=VALID_TASK_CFG)

    started = asyncio.Event()
    finalize_calls = 0
    release_calls = 0
    finalize_saw_owned = None

    original_finalize = runner_mod._runner_finalize

    async def _wrapped_finalize(state):
        nonlocal finalize_calls, finalize_saw_owned
        if not state.get("finalized"):
            finalize_calls += 1
            finalize_saw_owned = (
                state["lock_acquired"],
                state["account_lock"].owned,
            )
        await original_finalize(state)

    original_release = AccountLockLease.release

    def _counting_release(self):
        nonlocal release_calls
        release_calls += 1
        return original_release(self)

    async def _hang(_calls: int):
        started.set()
        await asyncio.Event().wait()

    FakeSigner.behavior = _hang
    monkeypatch.setattr(runner_mod, "_runner_finalize", _wrapped_finalize)
    monkeypatch.setattr(AccountLockLease, "release", _counting_release)

    with caplog.at_level(logging.WARNING, logger="backend.account_locks"):
        t = asyncio.create_task(
            execute_sign_task(svc, "acc1", "task_cancel", run_id="run-cancel")
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    assert finalize_calls == 1
    assert finalize_saw_owned == (True, True)
    assert release_calls == 1
    assert svc.saved == []
    assert "跳过释放非本流程持有的账号锁" not in caplog.text


@pytest.mark.asyncio
async def test_unacquired_lock_paths_finalize_once_without_holding_lock(
    monkeypatch, tmp_path
):
    """未获取锁路径（配置缺失 / 等待锁时取消）：finalize 仍在 execute_sign_task finally 执行一次且不持锁。"""
    _patch_runner_env(monkeypatch, tmp_path)

    # 场景 1：配置缺失（不进入 _runner_acquire_lock）
    svc_missing = FakeSvc(task_cfg=None)
    calls: List[Dict[str, Any]] = []
    original_finalize = runner_mod._runner_finalize

    async def _spy_finalize(state):
        if not state.get("finalized"):
            calls.append(
                {
                    "task": state["task_name"],
                    "lock_acquired": state["lock_acquired"],
                    "owned": state["account_lock"].owned,
                }
            )
        await original_finalize(state)

    monkeypatch.setattr(runner_mod, "_runner_finalize", _spy_finalize)

    res = await execute_sign_task(svc_missing, "acc1", "missing_cfg", run_id="r1")
    assert res["success"] is False
    assert calls == [{"task": "missing_cfg", "lock_acquired": False, "owned": False}]

    # 场景 2：等待账号锁时被取消
    svc_wait = FakeSvc(task_cfg=VALID_TASK_CFG)
    raw_lock = asyncio.Lock()
    svc_wait._account_locks["acc2"] = raw_lock
    await raw_lock.acquire()
    try:
        t = asyncio.create_task(
            execute_sign_task(svc_wait, "acc2", "wait_cancel", run_id="r2")
        )
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    finally:
        raw_lock.release()

    assert calls[-1] == {
        "task": "wait_cancel",
        "lock_acquired": False,
        "owned": False,
    }
