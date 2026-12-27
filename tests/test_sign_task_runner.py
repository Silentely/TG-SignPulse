"""
backend/services/sign_task_runner.py 单元测试

覆盖范围：
- 运行中重入拦截
- 任务配置缺失的失败路径与失败通知
- 账号预检失效：跳过执行且不再发失败通知
- 成功主链路：阶段推进/冷却等待/凭据解析/补抓最后消息/成功通知
- database is locked 重试与最终失败
- 执行超时 → FailureCategory.TIMEOUT
- 回复含失败关键词且强失败 → 成功翻转
- 关键词监听刷新成功与失败分支
- file/string 双 session 模式与 SIGN_TASK_FORCE_IN_MEMORY 分支
- 补抓最后消息超时跳过分支

策略：svc 使用行为可编程的 FakeSvc；Telegram 相关 seam 全部 monkeypatch；
asyncio.sleep 默认替换为 no-op 加速，依赖真实超时的用例用 Event().wait() 悬挂。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pytest

from backend.services.sign_task_backend import BackendUserSigner
from backend.services.sign_task_run_status import (
    PHASE_CHECKING_ACCOUNT,
    PHASE_COOLDOWN,
    PHASE_FINALIZING,
    PHASE_RUNNING,
    PHASE_WAITING_LOCK,
)
from backend.services.sign_task_runner import execute_sign_task
from tg_signer.core import client as client_mod


class FakeSvc:
    """可编程的 SignTaskService 替身：仅提供 runner 依赖的行为"""

    def __init__(self, task_cfg: Optional[Dict[str, Any]] = None):
        self._account_locks: Dict[str, asyncio.Lock] = {}
        self._active_tasks: Dict[str, bool] = {}
        self._active_logs: Dict[str, List[str]] = {}
        self._cleanup_tasks: Dict[str, Any] = {}
        self._account_last_run_end: Dict[str, float] = {}
        self._account_cooldown_seconds = 0.0
        self._draining = False
        self.workdir = "/tmp/workdir"
        self.task_cfg = task_cfg
        self.requires_updates = False
        self.keyword_monitor = False
        self.proxy = None
        self.strong_failure = False
        self.fetch_last: Optional[str] = "抓到的最后消息"
        self.fetch_hangs = False
        # 观测点
        self.phases: List[str] = []
        self.saved: List[Dict[str, Any]] = []

    def is_task_running(self, task_name: str, account_name: str) -> bool:
        return False

    def _task_key(self, account_name: str, task_name: str) -> str:
        return f"{account_name}::{task_name}"

    MAX_ACTIVE_LOG_LINES = 2000

    @property
    def is_draining(self) -> bool:
        return bool(self._draining)

    def get_account_last_run_end(self, account_name: str) -> Optional[float]:
        return self._account_last_run_end.get(account_name)

    def set_account_last_run_end(
        self, account_name: str, timestamp: Optional[float] = None
    ) -> float:
        import time as _time

        ts = _time.time() if timestamp is None else float(timestamp)
        self._account_last_run_end[account_name] = ts
        return ts

    def init_active_logs(self, task_key) -> List[str]:
        buf: List[str] = []
        self._active_logs[task_key] = buf
        return buf

    def get_active_log_buffer(self, task_key) -> List[str]:
        return self._active_logs.setdefault(task_key, [])

    def get_active_log_lines(self, task_key) -> List[str]:
        return list(self._active_logs.get(task_key, []))

    def clear_active_logs(self, task_key=None) -> None:
        if task_key is None:
            self._active_logs.clear()
        else:
            self._active_logs.pop(task_key, None)

    def schedule_active_log_cleanup(
        self,
        task_key,
        *,
        delay_seconds: float = 60,
        description: Optional[str] = None,
    ) -> None:
        import logging

        from tg_signer.async_utils import schedule_deferred_cleanup

        schedule_deferred_cleanup(
            task_key=task_key,
            delay_seconds=delay_seconds,
            registry=self._cleanup_tasks,
            active=self._active_tasks,
            target=self._active_logs,
            logger=logging.getLogger("backend.sign_tasks"),
            description=description or f"active log cleanup {task_key}",
        )

    def append_active_log(
        self, task_key, line: str, run_id: Optional[str] = None
    ) -> None:
        self._active_logs.setdefault(task_key, []).append(line)

    def _append_active_log(
        self, task_key, line: str, run_id: Optional[str] = None
    ) -> None:
        self.append_active_log(task_key, line, run_id=run_id)

    def _update_run_phase(self, account_name: str, task_name: str, **kw: Any) -> None:
        self.phases.append(kw.get("phase"))

    def _resolve_task_dir(self, task_name: str, account_name: str):
        return "/fake/dir" if self.task_cfg is not None else None

    def get_task_storage_mode(self):
        return "json"

    def _load_task_config(self, task_dir, *, return_raw: bool = False, use_orm=False):
        if return_raw:
            return self.task_cfg, self.task_cfg or {}
        return self.task_cfg

    def _task_requires_updates(self, cfg) -> bool:
        return self.requires_updates

    def _task_has_keyword_monitor(self, cfg) -> bool:
        return self.keyword_monitor

    def _get_effective_proxy(self, account_name: str):
        return self.proxy

    def _is_invalid_session_error(self, e: Exception) -> bool:
        return False

    def _save_run_info(
        self,
        task_name,
        success,
        msg,
        account_name,
        flow_logs=None,
        workflow_path=None,
        **extra,
    ):
        entry = {
            "task": task_name,
            "success": success,
            "msg": msg,
            "account": account_name,
            "logs": list(flow_logs or []),
            "workflow_path": workflow_path,
        }
        entry.update(extra)
        self.saved.append(entry)

    def _message_indicates_strong_failure(self, msg: str) -> bool:
        return self.strong_failure

    async def _fetch_last_target_message_from_chat_history(self, signer, task_cfg):
        if self.fetch_hangs:
            await asyncio.Event().wait()  # 悬挂，等待外层 wait_for 取消
        return self.fetch_last

    def _prune_stale_entries(self) -> None:
        return None


class FakeApp:
    def __init__(self):
        self.is_connected = False
        self.stopped = False

    async def stop(self):
        self.is_connected = False
        self.stopped = True


class FakeSigner:
    """BackendUserSigner 替身：run_once 行为由类属性 behavior 编程"""

    instances: List["FakeSigner"] = []
    behavior = None  # async def behavior(run_calls: int) -> None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.run_calls = 0
        self.app = FakeApp()
        FakeSigner.instances.append(self)

    async def run_once(self, num_of_dialogs: int = 20):
        self.run_calls += 1
        if FakeSigner.behavior is not None:
            await FakeSigner.behavior(self.run_calls)


class _DummyTask:
    def done(self):
        return True

    def cancel(self):
        return None


class _FakeSettings:
    def __init__(self, session_dir):
        self._session_dir = session_dir

    def resolve_session_dir(self):
        return self._session_dir


class _FakeConfigService:
    def get_telegram_config(self):
        return {"api_id": "12345", "api_hash": "fake-hash"}


async def _noop_sleep(_seconds):
    return None


def _fake_create_logged_task(coro, **kwargs):
    # 后台协程立即执行（asyncio.sleep 已被 noop 化，不会真实等待），
    # 让清理类协程在测试内真实跑完并回收目标条目，而不是被关闭悬挂
    async def _run():
        await coro

    return asyncio.ensure_future(_run())


@pytest.fixture
def runner_env(monkeypatch, tmp_path):
    """统一装配 runner 的全部外部 seam，返回观测字典"""

    class Env:
        def __init__(self):
            self.check_account_result: Optional[str] = None
            self.notifications: List[tuple] = []
            self.success_notifications: List[dict] = []
            self.invalid_marks: List[dict] = []
            self.monitor_restarts = 0
            self.monitor_fails = False
            self.session_mode = "string"
            self.session_string: Optional[str] = "session-str"
            self.session_string_file: Optional[str] = None
            self.execution_timeout = 5.0
            self.fast_sleep = True

    env = Env()

    async def fake_check_account_before_task(**kwargs):
        return env.check_account_result

    async def fake_send_failure_notification(**kwargs):
        env.notifications.append(("failure", kwargs))

    async def fake_send_success_notification(**kwargs):
        env.success_notifications.append(kwargs)

    async def fake_mark_account_invalid(**kwargs):
        env.invalid_marks.append(kwargs)

    class _FakeMonitorService:
        async def restart_from_tasks(self):
            env.monitor_restarts += 1
            if env.monitor_fails:
                raise RuntimeError("monitor restart boom")

    async def _apply():
        return None

    monkeypatch.setattr(
        "backend.services.sign_task_notify.check_account_before_task",
        fake_check_account_before_task,
    )
    monkeypatch.setattr(
        "backend.services.sign_task_notify.send_failure_notification",
        fake_send_failure_notification,
    )
    monkeypatch.setattr(
        "backend.services.sign_task_notify.send_success_notification",
        fake_send_success_notification,
    )
    monkeypatch.setattr(
        "backend.services.sign_task_notify.mark_account_invalid",
        fake_mark_account_invalid,
    )
    monkeypatch.setattr(
        "backend.services.keyword_monitor.get_keyword_monitor_service",
        lambda: _FakeMonitorService(),
    )
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfigService()
    )
    monkeypatch.setattr(
        "backend.services.sign_task_backend.BackendUserSigner", FakeSigner
    )
    monkeypatch.setattr(
        "backend.services.runtime_settings.get_execution_timeout",
        lambda: env.execution_timeout,
    )
    monkeypatch.setattr(
        "backend.services.runtime_settings.get_flow_retry_attempts", lambda: 3
    )
    monkeypatch.setattr(
        "backend.services.sign_task_runner.settings", _FakeSettings(tmp_path)
    )

    async def fake_verify_proxy(self, acc, p):
        return None

    monkeypatch.setattr(
        "backend.services.telegram.accounts.TelegramAccountsMixin.verify_account_proxy",
        fake_verify_proxy,
    )
    monkeypatch.setattr(
        "backend.utils.tg_session.get_session_mode", lambda: env.session_mode
    )
    monkeypatch.setattr(
        "backend.utils.tg_session.get_account_session_string",
        lambda account: env.session_string,
    )
    monkeypatch.setattr(
        "backend.utils.tg_session.load_session_string_file",
        lambda session_dir, account: env.session_string_file,
    )
    monkeypatch.setattr(
        "tg_signer.async_utils.create_logged_task", _fake_create_logged_task
    )
    monkeypatch.delenv("TG_API_ID", raising=False)
    monkeypatch.delenv("TG_API_HASH", raising=False)

    # asyncio.sleep 加速在最后装配，允许单测关闭
    original_sleep = asyncio.sleep

    def _install_fast_sleep():
        monkeypatch.setattr(asyncio, "sleep", _noop_sleep)

    env._install_fast_sleep = _install_fast_sleep  # type: ignore[attr-defined]
    env._original_sleep = original_sleep  # type: ignore[attr-defined]
    _install_fast_sleep()

    FakeSigner.instances = []
    FakeSigner.behavior = None

    yield env

    FakeSigner.instances = []
    FakeSigner.behavior = None


class TestEarlyReturn:
    """运行中重入拦截"""

    @pytest.mark.asyncio
    async def test_already_running_returns_immediately(self, runner_env):
        class RunningSvc(FakeSvc):
            def is_task_running(self, task_name, account_name):
                return True

        svc = RunningSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert "已经在运行中" in result["error"]
        assert result["failure_category"] is None
        assert svc.saved == []


class TestConfigMissing:
    """任务配置缺失的失败路径"""

    @pytest.mark.asyncio
    async def test_missing_config_fails_and_notifies(self, runner_env):
        svc = FakeSvc(task_cfg=None)
        result = await execute_sign_task(svc, "acc", "ghost")
        assert result["success"] is False
        assert "does not exist" in result["error"]
        assert result["timed_out"] is False
        # 失败通知已发、运行记录已写、清理状态收敛
        assert len(runner_env.notifications) == 1
        assert svc.saved[0]["success"] is False
        assert svc._active_tasks[svc._task_key("acc", "ghost")] is False


class TestAccountPrecheck:
    """账号预检失效：跳过执行主体且不再发失败通知"""

    @pytest.mark.asyncio
    async def test_invalid_account_skips_execution(self, runner_env):
        runner_env.check_account_result = "AuthKeyUnregistered"
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert "登录已失效" in result["error"]
        # 未进入执行阶段，未发失败通知（账号失效自有专门通道）
        assert FakeSigner.instances == []
        assert runner_env.notifications == []
        assert PHASE_FINALIZING not in svc.phases


class TestSuccessPath:
    """成功主链路"""

    @pytest.mark.asyncio
    async def test_happy_path_full_flow(self, runner_env):
        svc = FakeSvc(task_cfg={"name": "t", "actions": []})
        result = await execute_sign_task(svc, "acc", "t", run_id="r-1")
        assert result["success"] is True
        assert result["timed_out"] is False
        # 阶段推进完整
        for phase in (
            PHASE_CHECKING_ACCOUNT,
            PHASE_WAITING_LOCK,
            PHASE_RUNNING,
            PHASE_FINALIZING,
        ):
            assert phase in svc.phases
        # signer 按预期装配并以 string 模式拿到会话
        signer = FakeSigner.instances[0]
        assert signer.run_calls == 1
        assert signer.kwargs["session_string"] == "session-str"
        assert signer.kwargs["in_memory"] is True
        assert signer.kwargs["api_id"] == 12345  # 走 config 路径（env 已清除）
        # 补抓最后消息并写入日志流
        assert "任务对象最后一条消息: 抓到的最后消息" in result["output"]
        # 成功通知与运行记录
        assert runner_env.success_notifications[0]["message"] == "抓到的最后消息"
        assert svc.saved[0]["success"] is True
        assert svc._active_tasks[svc._task_key("acc", "t")] is False

    @pytest.mark.asyncio
    async def test_cooldown_wait_updates_phase(self, runner_env):
        import time as _time

        svc = FakeSvc(task_cfg={"name": "t"})
        svc._account_cooldown_seconds = 10.0
        svc._account_last_run_end["acc"] = _time.time()
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert PHASE_COOLDOWN in svc.phases
        assert "等待账号冷却" in result["output"]

    @pytest.mark.asyncio
    async def test_keyword_monitor_refresh_success_log(self, runner_env):
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.keyword_monitor = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert runner_env.monitor_restarts == 1
        assert "关键词监听说明" in result["output"]

    @pytest.mark.asyncio
    async def test_keyword_monitor_refresh_failure_logged(self, runner_env):
        runner_env.monitor_fails = True
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.keyword_monitor = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "关键词后台监听刷新失败" in result["output"]


class TestSessionModes:
    """session 模式分支"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shared", [True, False])
    async def test_existing_file_session(
        self, runner_env, tmp_path, monkeypatch, shared
    ):
        monkeypatch.delenv("SIGN_TASK_FORCE_IN_MEMORY", raising=False)
        if not shared:
            monkeypatch.setenv("SIGN_TASK_SHARE_FILE_CLIENT", "0")
        runner_env.session_mode = "file"
        runner_env.session_string_file = "backup"
        (tmp_path / "acc.session").touch()
        await execute_sign_task(FakeSvc(task_cfg={"name": "t"}), "acc", "t")
        kwargs = FakeSigner.instances[0].kwargs
        assert kwargs["in_memory"] is (not shared)
        assert kwargs["session_string"] == (None if shared else "backup")
        if shared:
            assert kwargs["no_updates"] is False

    @pytest.mark.asyncio
    async def test_file_mode_with_fallback_string(self, runner_env):
        runner_env.session_mode = "file"
        runner_env.session_string_file = "file-fallback-str"
        svc = FakeSvc(task_cfg={"name": "t"})
        await execute_sign_task(svc, "acc", "t")
        signer = FakeSigner.instances[0]
        assert signer.kwargs["session_string"] == "file-fallback-str"
        assert signer.kwargs["in_memory"] is True

    @pytest.mark.asyncio
    async def test_file_mode_without_string(self, runner_env):
        runner_env.session_mode = "file"
        runner_env.session_string_file = None
        svc = FakeSvc(task_cfg={"name": "t"})
        await execute_sign_task(svc, "acc", "t")
        signer = FakeSigner.instances[0]
        assert signer.kwargs["session_string"] is None
        assert signer.kwargs["in_memory"] is False

    @pytest.mark.asyncio
    async def test_force_in_memory_disabled_env(self, runner_env, monkeypatch):
        # 显式关闭 in-memory：即使存在 .session_string 也不用
        runner_env.session_mode = "file"
        runner_env.session_string_file = "file-fallback-str"
        monkeypatch.setenv("SIGN_TASK_FORCE_IN_MEMORY", "0")
        svc = FakeSvc(task_cfg={"name": "t"})
        await execute_sign_task(svc, "acc", "t")
        signer = FakeSigner.instances[0]
        assert signer.kwargs["session_string"] is None
        assert signer.kwargs["in_memory"] is False

    @pytest.mark.asyncio
    async def test_string_mode_missing_session_fails(self, runner_env):
        runner_env.session_string = None
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert "session_string 不存在" in result["error"]
        # 账号被判失效并走专门标记通道
        assert len(runner_env.invalid_marks) == 1


class TestDatabaseLockedRetry:
    """database is locked 重试"""

    @pytest.mark.asyncio
    async def test_retry_until_success(self, runner_env):
        async def behavior(run_calls: int):
            if run_calls < 3:
                raise Exception("database is locked")

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert FakeSigner.instances[0].run_calls == 3
        assert "Session 被锁定" in result["output"]

    @pytest.mark.asyncio
    async def test_retry_exhausted_fails(self, runner_env):
        async def behavior(run_calls: int):
            raise Exception("database is locked")

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert FakeSigner.instances[0].run_calls == 5  # 五次尝试后抛出
        assert len(runner_env.notifications) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("marker", ["gateway_retried", "non_retryable"])
    async def test_does_not_retry_a_marked_gateway_failure(self, runner_env, marker):
        async def behavior(run_calls: int):
            error = OSError("database is locked")
            setattr(error, marker, True)
            raise error

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert FakeSigner.instances[0].run_calls == 1
        assert "Session 被锁定" not in result["output"]


class TestTimeout:
    """执行超时"""

    @pytest.mark.asyncio
    async def test_wait_for_timeout(self, runner_env):
        runner_env.execution_timeout = 0.05

        async def behavior(run_calls: int):
            await asyncio.Event().wait()  # 悬挂等待外层取消

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert result["timed_out"] is True
        assert result["failure_category"] == "timeout"
        assert "超时" in result["error"]
        assert len(runner_env.notifications) == 1


class TestCancel:
    """用户取消：不写失败历史、不发失败通知，但收尾（释放任务标记/清理）仍执行"""

    @pytest.mark.asyncio
    async def test_cancel_skips_history_and_notifications(self, runner_env):
        started = asyncio.Event()
        release = asyncio.Event()

        async def behavior(run_calls: int):
            started.set()
            await release.wait()  # 悬挂，等待外层 cancel

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        task = asyncio.create_task(execute_sign_task(svc, "acc", "t"))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 取消不落历史、不发任何通知
        assert svc.saved == []
        assert runner_env.notifications == []
        assert runner_env.success_notifications == []
        # 收尾仍执行：任务标记释放；清理任务随后回收 active_logs
        assert svc._active_tasks.get("acc::t") is False
        await asyncio.sleep(0)  # 让清理任务跑完
        assert "acc::t" not in svc._active_logs

    @pytest.mark.asyncio
    async def test_cancellation_releases_account_lock_and_cleans_state(
        self, runner_env
    ):
        started = asyncio.Event()
        release = asyncio.Event()

        async def behavior(run_calls: int):
            started.set()
            await release.wait()

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "task_cancel_lock"})
        account_name = "acc_lock_test"
        task_name = "task_cancel_lock"
        task_key = svc._task_key(account_name, task_name)

        account_lock = asyncio.Lock()
        svc._account_locks[account_name] = account_lock

        task = asyncio.create_task(
            execute_sign_task(svc, account_name, task_name, run_id="run_c1")
        )
        await asyncio.wait_for(started.wait(), timeout=5)

        assert account_lock.locked() is True
        assert svc._active_tasks.get(task_key) is True

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not account_lock.locked()
        assert svc._active_tasks[task_key] is False

        next_acquired = False
        async with account_lock:
            next_acquired = True
        assert next_acquired is True

    @pytest.mark.asyncio
    async def test_waiting_task_cancelled_does_not_release_running_task_lock(
        self, runner_env
    ):
        """回归验证：任务 B 等锁期间被取消，绝不误释放任务 A 持有的锁；且任务 A 完成前锁保持 locked，A 的 release 仅发生一次。"""
        task_a_started = asyncio.Event()
        task_a_can_finish = asyncio.Event()

        async def behavior_a(run_calls: int):
            task_a_started.set()
            await task_a_can_finish.wait()

        FakeSigner.behavior = behavior_a
        svc = FakeSvc(task_cfg={"name": "task_a"})
        account_name = "acc_shared_lock"

        # 两个任务共享同一个底层的账号锁
        real_lock = asyncio.Lock()
        svc._account_locks[account_name] = real_lock

        # 启动任务 A
        task_a = asyncio.create_task(
            execute_sign_task(svc, account_name, "task_a", run_id="run_a")
        )
        await asyncio.wait_for(task_a_started.wait(), timeout=5)

        # 此时任务 A 正在运行并持锁
        assert real_lock.locked() is True

        # 启动任务 B（同账号不同任务，排队等锁）
        task_b = asyncio.create_task(
            execute_sign_task(svc, account_name, "task_b", run_id="run_b")
        )
        # 让 event loop 转一下，确保任务 B 已经进入等待锁状态
        await asyncio.sleep(0.05)

        # 验证此时锁依然由 A 持有
        assert real_lock.locked() is True

        # 取消等待中的任务 B
        task_b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_b

        # 关键断言 1：B 被取消后，底层锁必须依然处于 locked 状态（属于 A，未被 B 误释放）
        assert real_lock.locked() is True

        # 允许任务 A 完成
        task_a_can_finish.set()
        res_a = await task_a
        assert res_a["success"] is True

        # 关键断言 2：任务 A 完成后，锁正常释放，且 release 只发生了一次
        assert real_lock.locked() is False


class TestStrongFailureFlip:
    """回复含失败关键词且强失败 → 成功翻转"""

    @pytest.mark.asyncio
    async def test_reply_failure_keywords_flip_success(self, runner_env):
        import logging

        async def behavior(run_calls: int):
            logging.getLogger("tg-signer").info(
                "收到来自「签到Bot」的消息: Message: text: 签到失败，请稍后再试"
            )

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.strong_failure = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert "机器人回复疑似失败" in result["error"]
        assert "机器人回复疑似失败" in result["output"]
        assert len(runner_env.notifications) == 1

    @pytest.mark.asyncio
    async def test_reply_without_strong_failure_stays_success(self, runner_env):
        import logging

        async def behavior(run_calls: int):
            logging.getLogger("tg-signer").info(
                "收到来自「签到Bot」的消息: Message: text: 本次没有失败关键词判定"
            )

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.strong_failure = False
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        # last_reply 提取自日志行
        assert result["error"] == ""

    @pytest.mark.asyncio
    async def test_reply_broad_keywords_no_longer_flip_success(self, runner_env):
        """narrowed keyword list should not flip on generic words like 错误/异常"""
        import logging

        async def behavior(run_calls: int):
            logging.getLogger("tg-signer").info(
                "收到来自「签到Bot」的消息: Message: text: 验证码错误，但签到成功"
            )

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        # strong_failure=True 会让 _message_indicates_strong_failure 返回 True，
        # 但 runner 侧 failure_keywords 已不再含"错误"/"异常"，因此不应翻转。
        svc.strong_failure = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "机器人回复疑似失败" not in result.get("error", "")

    @pytest.mark.asyncio
    async def test_multiline_reply_preserves_error_flip(self, runner_env):
        import logging

        async def behavior(run_calls: int):
            logging.getLogger("tg-signer").info(
                "收到来自「签到Bot」的消息: Message: \n  text: 签到状态汇总\n签到失败：用户未实名认证\n  InlineKeyboard: 重试 | "
            )

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.strong_failure = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        assert "机器人回复疑似失败" in result.get("error", "")
        assert "签到失败：用户未实名认证" in result.get("error", "")


class TestFetchLastTargetTimeout:
    """补抓最后消息超时跳过"""

    @pytest.mark.asyncio
    async def test_fetch_timeout_is_skipped(self, runner_env, monkeypatch):
        monkeypatch.setenv("SIGN_TASK_LAST_TARGET_FETCH_TIMEOUT", "0.05")
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.fetch_hangs = True
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "补抓任务对象最后消息超时" in result["output"]
        # 无最后消息行
        assert "任务对象最后一条消息" not in result["output"]

    @pytest.mark.asyncio
    async def test_fetch_generic_error_falls_back_empty(self, runner_env):
        async def _boom(self, signer, task_cfg):
            raise RuntimeError("fetch boom")

        svc = FakeSvc(task_cfg={"name": "t"})
        svc._fetch_last_target_message_from_chat_history = _boom.__get__(svc)
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "任务对象最后一条消息" not in result["output"]

    @pytest.mark.asyncio
    async def test_fetch_timeout_disabled_zero(self, runner_env, monkeypatch):
        # timeout<=0 时不包 wait_for，直接 await
        monkeypatch.setenv("SIGN_TASK_LAST_TARGET_FETCH_TIMEOUT", "0")
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "任务对象最后一条消息: 抓到的最后消息" in result["output"]


class TestMiscBranches:
    """其余零散分支收尾"""

    @pytest.mark.asyncio
    async def test_proxy_applied_to_signer(self, runner_env):
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.proxy = "http://127.0.0.1:7890"
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        proxy = FakeSigner.instances[0].kwargs["proxy"]
        assert proxy is not None
        assert isinstance(proxy, dict)

    @pytest.mark.asyncio
    async def test_existing_account_lock_is_reused(self, runner_env):
        svc = FakeSvc(task_cfg={"name": "t"})
        pre_existing = asyncio.Lock()
        svc._account_locks["acc"] = pre_existing
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        # 锁被复用而非重建
        assert svc._account_locks["acc"] is pre_existing

    @pytest.mark.asyncio
    async def test_reply_image_branch_extracted(self, runner_env, monkeypatch):
        import logging

        async def behavior(run_calls: int):
            logging.getLogger("tg-signer").info(
                "收到来自「签到Bot」的消息: Message: text: \n图片: reward.png"
            )

        FakeSigner.behavior = behavior
        # text: 空内容的日志行必然被 extract_last_target_message 的 text 循环捞走，
        # 为隔离 runner 自身的回复解析结果，打桩提取器与补抓返回空
        # （runner 为函数内局部导入，运行时取模块属性，打桩模块即生效）
        monkeypatch.setattr(
            "backend.utils.task_logs.extract_last_target_message", lambda logs: ""
        )
        svc = FakeSvc(task_cfg={"name": "t"})
        svc.fetch_last = None
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert result["error"] == ""
        # last_reply 走 [图片] 分支，进入成功通知
        assert runner_env.success_notifications[0]["message"] == "[图片] reward.png"

    @pytest.mark.asyncio
    async def test_pending_cleanup_task_cancelled(self, runner_env):
        class _PendingTask:
            def __init__(self):
                self.cancelled = False

            def done(self):
                return False

            def cancel(self):
                self.cancelled = True

        pending = _PendingTask()
        svc = FakeSvc(task_cfg={"name": "t"})
        svc._cleanup_tasks[svc._task_key("acc", "t")] = pending
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert pending.cancelled is True

    @pytest.mark.asyncio
    async def test_schedule_cleanup_replacement_survives_old_cancel(self):
        """旧清理任务被取消后，其 finally 不得误删新注册的清理任务（竞态回归）。"""
        from backend.services.sign_task_runner import _runner_schedule_cleanup

        svc = FakeSvc(task_cfg={"name": "t"})
        state = {
            "svc": svc,
            "task_name": "t",
            "account_name": "acc",
            "task_key": svc._task_key("acc", "t"),
        }

        # 第一次调度：注册清理任务 A（真实 asyncio 任务，60s 延迟）
        await _runner_schedule_cleanup(state)
        first = svc._cleanup_tasks[state["task_key"]]
        # 让 A 真正启动并悬挂在 sleep(60)，否则取消未启动的任务不会执行 finally
        await asyncio.sleep(0)
        assert not first.done()

        # 第二次调度：取消 A 并注册 B；A 的 finally 会在下一轮事件循环执行
        await _runner_schedule_cleanup(state)
        second = svc._cleanup_tasks[state["task_key"]]
        assert second is not first

        # 让事件循环处理 A 的取消（CancelledError → finally → pop）
        for _ in range(5):
            await asyncio.sleep(0)

        assert first.cancelled()
        # 竞态 bug 下：B 的条目被 A 的 finally 误删，此处将断言失败
        assert svc._cleanup_tasks.get(state["task_key"]) is second
        assert not second.done()

        # 收尾：取消 B，避免悬挂任务
        second.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert second.done()

    @pytest.mark.asyncio
    async def test_signer_app_stopped_on_finalize(self, runner_env):
        async def behavior(run_calls: int):
            # 模拟执行过程中连接处于打开状态
            FakeSigner.instances[-1].app.is_connected = True

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        signer = FakeSigner.instances[-1]
        assert signer.app.stopped is True
        assert signer.app.is_connected is False

    @pytest.mark.asyncio
    async def test_shared_client_with_refs_not_stopped_on_finalize(self, runner_env):
        """引用计数 >0 说明其它协程（如关键词监听）仍在使用同一客户端，收尾不得断开。"""

        async def behavior(run_calls: int):
            signer = FakeSigner.instances[-1]
            signer.app.is_connected = True
            signer.app.key = "/shared/session"
            client_mod._CLIENT_REFS["/shared/session"] = 1

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        signer = FakeSigner.instances[-1]
        assert signer.app.stopped is False
        assert signer.app.is_connected is True

    @pytest.mark.asyncio
    async def test_unreferenced_client_still_stopped_on_finalize(self, runner_env):
        """无引用的私有客户端仍按原语义断开，避免连接泄漏。"""

        async def behavior(run_calls: int):
            signer = FakeSigner.instances[-1]
            signer.app.is_connected = True
            signer.app.key = "/private/session"

        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        signer = FakeSigner.instances[-1]
        assert signer.app.stopped is True
        assert signer.app.is_connected is False

    @pytest.mark.asyncio
    async def test_cleanup_scheduled_before_client_stop(self, runner_env):
        """清理与运行标记复位必须先于 stop()：stop() 抛 CancelledError 时日志仍能回收。"""
        observed: list = []

        async def behavior(run_calls: int):
            signer = FakeSigner.instances[-1]
            signer.app.is_connected = True

            async def stop():
                observed.append(
                    {
                        "cleanup_registered": task_key in svc_ref[0]._cleanup_tasks,
                        "active_flag": svc_ref[0]._active_tasks.get(task_key),
                    }
                )

            signer.app.stop = stop  # type: ignore[method-assign]

        svc_ref: list = []
        FakeSigner.behavior = behavior
        svc = FakeSvc(task_cfg={"name": "t"})
        svc_ref.append(svc)
        task_key = svc._task_key("acc", "t")
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        # 乱序（先 stop 再清理）时 cleanup_registered 为 False，断言失败
        assert observed == [{"cleanup_registered": True, "active_flag": False}]

    @pytest.mark.asyncio
    async def test_flood_wait_instance_registers_cooldown(
        self, runner_env, monkeypatch
    ):
        """run_once 抛 FloodWait 实例时必须登记冷却。

        `str(FloodWait(400))` 不含类名，仅靠关键词匹配会漏判实例，
        账号因此拿不到限频冷却保护，会被连续重试打满。
        """
        from unittest.mock import MagicMock

        from pyrogram.errors import FloodWait

        async def behavior(run_calls: int):
            raise FloodWait(400)

        FakeSigner.behavior = behavior
        mgr = MagicMock()
        mgr.is_cooling_down = MagicMock(return_value=(False, 0))
        monkeypatch.setattr(
            "backend.services.flood_backoff.get_flood_backoff_manager", lambda: mgr
        )
        svc = FakeSvc(task_cfg={"name": "t"})
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is False
        mgr.record_flood_wait.assert_called_once()
        assert mgr.record_flood_wait.call_args.kwargs["wait_seconds"] == 400

    @pytest.mark.asyncio
    async def test_cooldown_elapsed_no_wait_log(self, runner_env):
        import time as _time

        svc = FakeSvc(task_cfg={"name": "t"})
        svc._account_cooldown_seconds = 10.0
        svc._account_last_run_end["acc"] = _time.time() - 60  # 冷却已过
        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert "等待账号冷却" not in result["output"]


class TestNotificationFailureCategory:
    """失败通知携带失败分类（通知阶段计算并传参）。"""

    @pytest.mark.asyncio
    async def test_failure_category_computed_and_passed(self, runner_env, monkeypatch):
        from backend.services.sign_task_runner import _runner_send_notifications

        captured: Dict[str, Any] = {}

        async def _fake_send_failure(**kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(
            "backend.services.sign_task_notify.send_failure_notification",
            _fake_send_failure,
        )
        state = {
            "account_name": "acc",
            "task_name": "t",
            "success": False,
            "account_invalid_detected": False,
            "task_notify_on_failure": True,
            "error_msg": "FloodWait 60",
            "output_str": "",
            "last_reply": "",
            "last_target_message": None,
            "final_logs": [],
            "timed_out": False,
            "failure_category": None,
        }
        await _runner_send_notifications(state)
        assert captured.get("failure_category") == "flood_wait"
        # 计算结果回写 state，供历史/状态查询复用
        assert state["failure_category"] == "flood_wait"

    @pytest.mark.asyncio
    async def test_existing_category_preserved(self, runner_env, monkeypatch):
        from backend.services.sign_task_runner import _runner_send_notifications

        captured: Dict[str, Any] = {}

        async def _fake_send_failure(**kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(
            "backend.services.sign_task_notify.send_failure_notification",
            _fake_send_failure,
        )
        state = {
            "account_name": "acc",
            "task_name": "t",
            "success": False,
            "account_invalid_detected": False,
            "task_notify_on_failure": True,
            "error_msg": "一些错误",
            "output_str": "",
            "last_reply": "",
            "last_target_message": None,
            "final_logs": [],
            "timed_out": False,
            "failure_category": "ai_error",
        }
        await _runner_send_notifications(state)
        assert captured.get("failure_category") == "ai_error"


@pytest.mark.asyncio
async def test_unowned_system_log_dropped_from_task_stream():
    """验证在无任务 ContextVar 的环境下，向全局 tg-signer logger 打出的系统级日志被 TaskLogHandler 拦截丢弃，不污染任务日志"""
    import logging

    from backend.services.sign_task_backend import TaskLogHandler, current_run_context
    from backend.services.sign_tasks import get_sign_task_service

    svc = get_sign_task_service()
    task_name = "test_drop_orphan_task"
    account_name = "test_drop_orphan_acc"
    task_key = (account_name, task_name)
    run_id = "orphan_test_run"
    run_key = (account_name, task_name, run_id)

    svc._active_logs[task_key] = []
    tg_logger = logging.getLogger("tg-signer")
    tg_logger.setLevel(logging.INFO)
    handler = TaskLogHandler(
        svc._active_logs[task_key],
        max_lines=2000,
        sink=lambda line: svc._append_active_log(task_key, line, run_id),
        target_run_key=run_key,
    )
    handler.setLevel(logging.INFO)
    tg_logger.addHandler(handler)

    try:
        # ContextVar is None (no task context)
        tg_logger.info("orphan system warning 12345")
        active_logs = svc.get_active_logs(task_name, account_name)
        assert not any("orphan system warning 12345" in line for line in active_logs)
        assert not any(
            "orphan system warning 12345" in line for line in svc._active_logs[task_key]
        )

        # When context is set to this task, logs should be recorded
        token = current_run_context.set(run_key)
        try:
            tg_logger.info("owned task log 67890")
            active_logs = svc.get_active_logs(task_name, account_name)
            assert any("owned task log 67890" in line for line in active_logs)
        finally:
            current_run_context.reset(token)

        # Once reset, subsequent unowned logs are dropped again
        tg_logger.info("another orphan warning 99999")
        active_logs = svc.get_active_logs(task_name, account_name)
        assert not any("another orphan warning 99999" in line for line in active_logs)
    finally:
        tg_logger.removeHandler(handler)
        svc._active_logs.pop(task_key, None)


@pytest.mark.asyncio
async def test_concurrent_tasks_log_isolation_multithread():
    """验证任务 A 与任务 B 并发运行时（含 run_in_executor 子线程），相互日志隔离且无泄漏"""
    import asyncio
    import logging

    from backend.services.sign_task_backend import TaskLogHandler, current_run_context
    from backend.services.sign_tasks import get_sign_task_service

    svc = get_sign_task_service()
    tg_logger = logging.getLogger("tg-signer")

    key_a = ("acc_a", "task_a", "run_a")
    key_b = ("acc_b", "task_b", "run_b")
    task_key_a = ("acc_a", "task_a")
    task_key_b = ("acc_b", "task_b")

    svc._active_logs[task_key_a] = []
    svc._active_logs[task_key_b] = []
    tg_logger.setLevel(logging.INFO)

    handler_a = TaskLogHandler(
        svc._active_logs[task_key_a],
        sink=lambda line: svc._append_active_log(task_key_a, line, "run_a"),
        target_run_key=key_a,
    )
    handler_a.setLevel(logging.INFO)
    handler_b = TaskLogHandler(
        svc._active_logs[task_key_b],
        sink=lambda line: svc._append_active_log(task_key_b, line, "run_b"),
        target_run_key=key_b,
    )
    handler_b.setLevel(logging.INFO)
    tg_logger.addHandler(handler_a)
    tg_logger.addHandler(handler_b)

    loop = asyncio.get_running_loop()

    def thread_worker(msg: str):
        tg_logger.info(msg)

    async def run_worker_a():
        token = current_run_context.set(key_a)
        try:
            for i in range(5):
                tg_logger.info(f"Task A step {i}")
                # 生产真实线程路径：使用 asyncio.to_thread 传递执行（不手动 copy_context 包装）
                await asyncio.to_thread(thread_worker, f"Task A thread {i}")
                await asyncio.sleep(0.01)

            # 等价兜底键测试：普通线程池在无 contextvar 时通过 extra 兜底键仍能正确归属
            def fallback_a(msg: str):
                tg_logger.info(msg, extra={"task_key": task_key_a, "run_id": "run_a"})

            await loop.run_in_executor(None, fallback_a, "Task A fallback thread")
        finally:
            current_run_context.reset(token)

    async def run_worker_b():
        token = current_run_context.set(key_b)
        try:
            for i in range(5):
                tg_logger.info(f"Task B step {i}")
                # 生产真实线程路径：使用 asyncio.to_thread 传递执行（不手动 copy_context 包装）
                await asyncio.to_thread(thread_worker, f"Task B thread {i}")
                await asyncio.sleep(0.01)

            # 等价兜底键测试：普通线程池在无 contextvar 时通过 extra 兜底键仍能正确归属
            def fallback_b(msg: str):
                tg_logger.info(
                    msg,
                    extra={
                        "account_name": "acc_b",
                        "task_name": "task_b",
                        "run_id": "run_b",
                    },
                )

            await loop.run_in_executor(None, fallback_b, "Task B fallback thread")
        finally:
            current_run_context.reset(token)

    try:
        await asyncio.gather(run_worker_a(), run_worker_b())

        logs_a = svc.get_active_logs("task_a", "acc_a")
        logs_b = svc.get_active_logs("task_b", "acc_b")

        # 线程内 emit 的日志 run_id == 发起任务的 run_id
        active_by_run = getattr(svc, "_active_logs_by_run", {})
        if active_by_run:
            logs_run_a = active_by_run.get((task_key_a[0], task_key_a[1], "run_a"), [])
            logs_run_b = active_by_run.get((task_key_b[0], task_key_b[1], "run_b"), [])
            assert any("Task A thread" in line for line in logs_run_a)
            assert any("Task B thread" in line for line in logs_run_b)
            assert not any("Task B thread" in line for line in logs_run_a)
            assert not any("Task A thread" in line for line in logs_run_b)
        assert len([line for line in logs_a if "Task B" in line]) == 0
        assert len([line for line in logs_b if "Task A" in line]) == 0
        assert any("Task A step" in line for line in logs_a)
        assert any("Task A thread" in line for line in logs_a)
        assert any("Task B step" in line for line in logs_b)
        assert any("Task B thread" in line for line in logs_b)
        assert any("Task A fallback thread" in line for line in logs_a)
        assert any("Task B fallback thread" in line for line in logs_b)
        assert not any("Task B fallback thread" in line for line in logs_a)
        assert not any("Task A fallback thread" in line for line in logs_b)
    finally:
        tg_logger.removeHandler(handler_a)
        tg_logger.removeHandler(handler_b)
        svc._active_logs.pop(task_key_a, None)
        svc._active_logs.pop(task_key_b, None)


class TestSkipSucceededToday:
    """非手动触发时按账号跳过「今天已成功」"""

    @pytest.mark.asyncio
    async def test_non_force_skips_account_succeeded_today(self, runner_env):
        today_iso = datetime.now().isoformat()
        svc = FakeSvc(
            task_cfg={
                "name": "t",
                "last_run": {"success": True, "time": today_iso},
            }
        )

        result = await execute_sign_task(svc, "acc", "t", force=False)

        assert result["success"] is True
        assert result["skipped"] is True
        # 跳过的账号不应被实例化 signer，也就不会向机器人重复签到
        assert FakeSigner.instances == []
        logs = "\n".join(svc._active_logs.get("acc::t", []))
        assert "acc" in logs and "当日已成功" in logs
        # 跳过不写新历史、不发通知
        assert svc.saved == []
        assert runner_env.success_notifications == []

    @pytest.mark.asyncio
    async def test_force_still_executes_account_succeeded_today(self, runner_env):
        today_iso = datetime.now().isoformat()
        svc = FakeSvc(
            task_cfg={
                "name": "t",
                "last_run": {"success": True, "time": today_iso},
            }
        )

        result = await execute_sign_task(svc, "acc", "t", force=True)

        assert result["success"] is True
        assert result["skipped"] is False
        assert len(FakeSigner.instances) == 1
        assert FakeSigner.instances[0].run_calls == 1

    @pytest.mark.asyncio
    async def test_non_force_runs_when_last_success_was_yesterday(self, runner_env):
        yesterday_iso = (datetime.now() - timedelta(days=1)).isoformat()
        svc = FakeSvc(
            task_cfg={
                "name": "t",
                "last_run": {"success": True, "time": yesterday_iso},
            }
        )

        result = await execute_sign_task(svc, "acc", "t", force=False)

        assert result["skipped"] is False
        assert len(FakeSigner.instances) == 1


class TestSignTaskServicePublicApiAndDecoupling:
    """B-1 回归测试：公开活跃日志/冷却/draining API 与共享上下文符号解耦。"""

    def test_shared_symbols_reexported_from_sign_task_context(self):
        from backend.services import sign_task_context, sign_task_runner, sign_tasks

        assert (
            sign_tasks.ACTIVE_LOG_CLEANUP_DELAY_SECONDS
            == sign_task_context.ACTIVE_LOG_CLEANUP_DELAY_SECONDS
        )
        assert (
            sign_task_runner.ACTIVE_LOG_CLEANUP_DELAY_SECONDS
            == sign_task_context.ACTIVE_LOG_CLEANUP_DELAY_SECONDS
        )
        assert (
            sign_tasks._task_retry_count_var is sign_task_context._task_retry_count_var
        )
        assert (
            sign_task_runner._task_retry_count_var
            is sign_task_context._task_retry_count_var
        )

    def test_active_logs_public_api_read_write_clear(self):
        from backend.services.sign_tasks import SignTaskService

        svc = SignTaskService()
        task_key = svc._task_key("acc_pub", "task_pub")
        try:
            buf = svc.init_active_logs(task_key)
            assert buf == []
            assert svc.get_active_log_buffer(task_key) is buf

            svc.append_active_log(task_key, "line-1", run_id="r1")
            svc.append_active_log(task_key, "line-2", run_id="r1")

            snapshot = svc.get_active_log_lines(task_key)
            assert snapshot == ["line-1", "line-2"]
            # 返回的是快照拷贝，外部修改不影响内部缓冲
            snapshot.append("mutated")
            assert svc.get_active_log_lines(task_key) == ["line-1", "line-2"]

            svc.clear_active_logs(task_key)
            assert svc.get_active_log_lines(task_key) == []
        finally:
            svc.clear_active_logs(task_key)

    @pytest.mark.asyncio
    async def test_draining_rejects_new_runs_and_skips_chain(self, monkeypatch):
        from backend.services.sign_task_runner import _runner_trigger_chained_task
        from backend.services.sign_tasks import SignTaskService

        svc = SignTaskService()
        assert svc.is_draining is False
        svc.begin_shutdown()
        assert svc.is_draining is True
        try:
            with pytest.raises(RuntimeError, match="正在停机"):
                await svc.start_task_run("acc_drain", "task_drain")

            with pytest.raises(RuntimeError, match="正在停机"):
                await svc.run_task_with_logs("acc_drain", "task_drain")

            # 链式触发在 draining 期间应跳过，不 spawn 新任务
            spawned = []

            class _FakeSupervisor:
                is_closing = False

                def spawn(self, coro, **kwargs):
                    spawned.append(kwargs)
                    coro.close()
                    return None

            class _FakeRuntimeCtx:
                supervisor = _FakeSupervisor()

            monkeypatch.setattr(
                "tg_signer.runtime.get_runtime_context", lambda: _FakeRuntimeCtx()
            )
            monkeypatch.setattr(
                svc, "get_task", lambda name, account_name=None: {"enabled": True}
            )
            await _runner_trigger_chained_task(
                {
                    "svc": svc,
                    "account_name": "acc_drain",
                    "task_name": "task_a",
                    "success": True,
                    "raw_task_cfg": {"next_task_on_success": "task_b"},
                    "visited_chain": [],
                }
            )
            assert spawned == []
        finally:
            svc.resume_admission()
            assert svc.is_draining is False

    @pytest.mark.asyncio
    async def test_account_last_run_end_public_accessor_enforces_cooldown(
        self, runner_env
    ):
        import time as _time

        svc = FakeSvc(task_cfg={"name": "t"})
        svc._account_cooldown_seconds = 10.0
        recorded = svc.set_account_last_run_end("acc", _time.time())
        assert svc.get_account_last_run_end("acc") == recorded

        result = await execute_sign_task(svc, "acc", "t")
        assert result["success"] is True
        assert PHASE_COOLDOWN in svc.phases
        assert svc.get_account_last_run_end("acc") >= recorded


@pytest.mark.asyncio
async def test_file_task_keeps_monitor_binding_until_last_exit(
    runner_env, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from backend.services import sign_task_backend
    from tests.test_keyword_monitor_dedup import setup_file_monitor
    from tg_signer.config import SendTextAction, SignChatV3, SignConfigV3
    from tg_signer.core import client as pool
    from tg_signer.core import peer_resolver

    runner_env.session_mode = "file"
    runner_env.session_string_file = "backup"
    runner_env.execution_timeout = 15
    service, handlers, _, runtime = setup_file_monitor(tmp_path, monkeypatch, True)
    monkeypatch.delenv("SIGN_TASK_SHARE_FILE_CLIENT", raising=False)
    config = SignConfigV3(
        sign_at="0 0 * * *",
        chats=[SignChatV3(chat_id=1001, actions=[SendTextAction(text="check")])],
    )
    signer_cls = BackendUserSigner
    monkeypatch.setattr(sign_task_backend, "BackendUserSigner", signer_cls)
    monkeypatch.setattr(signer_cls, "load_config", lambda self, *args: config)
    monkeypatch.setattr(signer_cls, "load_sign_record", lambda self: {})

    async def login(self, *args, **kwargs):
        self.user = SimpleNamespace(id=123)

    monkeypatch.setattr(signer_cls, "login", login)
    monkeypatch.setattr(
        peer_resolver,
        "resolve_peer_id",
        AsyncMock(
            return_value=SimpleNamespace(
                chat_id=1001, chat=None, method="direct", dialogs_scanned=0
            )
        ),
    )
    await service.restart_from_tasks()
    client = service._handler_refs[0][1]
    spec = service._gateway_specs[client]
    binding = await runtime.ensure_binding(client, spec)
    assert binding is not None
    assert pool._CLIENT_REFS[client.key] == 1
    observed = []

    async def send(app, *args, **kwargs):
        observed.append(app)
        assert binding.actor.is_write_held()
        assert app is client
        assert not app.no_updates
        assert pool._CLIENT_REFS[client.key] == 2
        assert [k for k in pool._CLIENT_INSTANCES if k.startswith(str(tmp_path))] == [
            client.key
        ]
        assert await runtime.ensure_binding(client, spec) is binding
        actors = runtime.gateway.sessions.health_snapshot()
        assert [actor.actor_key for actor in actors if actor.account_name == "acc"] == [
            "acc::file"
        ]
        await service.stop()
        assert pool._CLIENT_REFS[client.key] == 1
        assert client.is_connected
        assert await runtime.ensure_binding(client, spec) is binding
        return SimpleNamespace(id=42, chat=SimpleNamespace(id=1001), text="check")

    monkeypatch.setattr(pool.Client, "send_message", send)
    svc = FakeSvc(task_cfg={"name": "t"})
    # 隔离外层调度锁，在签到仍持有 Client 引用时执行真实监听停止。
    svc._account_locks = {"acc": asyncio.Lock()}
    svc.workdir = tmp_path
    result = await execute_sign_task(svc, "acc", "t")
    assert observed == [client], result
    assert result["success"], result
    assert not handlers
    assert client.key not in pool._CLIENT_INSTANCES
    assert client.key not in pool._CLIENT_REFS
    assert binding.actor.active_lease_count == 0
    await runtime.shutdown()
