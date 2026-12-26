"""RT-8 锁协议回归测试。

验证：
1. FloodWait 休眠、退避等待与 on_retry 重连钩子均已移出 AccountActor._write_lock；
2. 并发写请求在 FloodWait 冷却期快速失败（不随 sleep 拉长）；
3. AccountActor.close / reconnect 在释放 _connect_lock 后才调用 _client_closer；
4. GatewayRuntime._lock 仅保护最小临界区，不嵌套 _connect_lock 或 Actor 关闭；
5. 并发 ensure_binding / release_client / invalidate_account（含非借用 Actor）无 ABBA 死锁。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tg_signer.core.gateway import runtime as gw_runtime
from tg_signer.core.gateway.account_actor import AccountActor, ConnectionState
from tg_signer.core.gateway.gateway import TelegramGateway
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec
from tg_signer.core.gateway.rate_limit import (
    AccountRateBudget,
    FloodWaitActiveError,
    RateLimitManager,
)
from tg_signer.core.gateway.session_manager import SessionManager


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FloodWait(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"FLOOD_WAIT_{seconds}")
        self.value = seconds


class _FakeClient:
    def __init__(self, *, connected: bool = True) -> None:
        self.is_connected = connected
        self.is_initialized = False
        self.closed = False

    async def connect(self) -> bool:
        self.is_connected = True
        return True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def stop(self) -> None:
        self.is_connected = False


@pytest.fixture(autouse=True)
def _reset_gateway_state(monkeypatch):
    gw_runtime.reset_gateway_runtime_for_tests()
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    yield
    gw_runtime.reset_gateway_runtime_for_tests()


def _spec(account: str = "acc_rt8", *, in_memory: bool = True, **kwargs):
    return AccountClientSpec(
        account_name=account, workdir="/tmp/rt8", in_memory=in_memory, **kwargs
    )


@pytest.mark.asyncio
async def test_flood_wait_sleep_releases_write_lock_and_concurrent_writes_fail_fast():
    clock = _FakeClock()
    sleep_entered = asyncio.Event()
    allow_wake = asyncio.Event()
    write_lock_locked_during_sleep: list[bool] = []
    write_held_during_sleep: list[bool] = []

    actor_holder: list[AccountActor] = []

    async def controlled_sleep(seconds: float) -> None:
        actor = actor_holder[0]
        write_lock_locked_during_sleep.append(actor._write_lock.locked())
        write_held_during_sleep.append(actor.is_write_held())
        sleep_entered.set()
        await allow_wake.wait()
        clock.advance(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=2,
            inline_flood_wait_cap_seconds=300.0,
            base_backoff_seconds=0.1,
        ),
        clock=clock,
        sleep_fn=controlled_sleep,
    )
    client = _FakeClient()
    actor = AccountActor(
        actor_key="acc_fw::memory",
        spec=_spec("acc_fw"),
        rate_limiter=limiter,
        client_factory=lambda _s: client,
        client_closer=lambda _c: asyncio.sleep(0),
        clock=clock,
    )
    actor_holder.append(actor)

    w1_in_fn = asyncio.Event()
    w1_proceed = asyncio.Event()
    w1_attempts = 0
    w2_fn_calls = 0

    async def w1_op(_c: Any) -> str:
        nonlocal w1_attempts
        w1_attempts += 1
        if w1_attempts == 1:
            w1_in_fn.set()
            await w1_proceed.wait()
            raise _FloodWait(120)
        return "w1_ok"

    async def w2_op(_c: Any) -> str:
        nonlocal w2_fn_calls
        w2_fn_calls += 1
        return "w2_ok"

    # 启动 W1 并在其持有写锁时并发排队 W2
    t1 = asyncio.create_task(actor.execute_write(w1_op, allow_retry=True))
    await w1_in_fn.wait()
    t2_queued = asyncio.create_task(actor.execute_write(w2_op, allow_retry=True))
    await asyncio.sleep(0)  # 让 t2_queued 进入等待 _write_lock

    # 放行 W1 触发 120s FloodWait
    w1_proceed.set()
    await asyncio.wait_for(sleep_entered.wait(), timeout=2.0)

    # 1. W1 休眠期间不得持有 _write_lock，且不被误判为空闲
    assert write_lock_locked_during_sleep == [False]
    assert write_held_during_sleep == [False]
    assert actor._write_lock.locked() is False
    assert actor.is_idle(0.0) is False
    assert limiter.remaining_cooldown("acc_fw") == pytest.approx(120.0)

    # 2. 先前排队等锁的 W2 应立刻快速失败，不等待 W1 的 120s sleep，也不调用 w2_op
    with pytest.raises(FloodWaitActiveError):
        await asyncio.wait_for(t2_queued, timeout=1.0)
    assert w2_fn_calls == 0

    # 3. 休眠期间新来的 W3 同样立刻快速失败
    with pytest.raises(FloodWaitActiveError):
        await asyncio.wait_for(
            actor.execute_write(w2_op, allow_retry=True), timeout=1.0
        )
    assert w2_fn_calls == 0

    # 4. W1 醒来后重新获取写锁并成功重试
    allow_wake.set()
    assert await asyncio.wait_for(t1, timeout=2.0) == "w1_ok"
    assert w1_attempts == 2
    assert limiter.remaining_cooldown("acc_fw") == 0.0
    assert actor._write_lock.locked() is False


@pytest.mark.asyncio
async def test_on_retry_and_backoff_run_outside_write_lock():
    clock = _FakeClock()
    hook_entered = asyncio.Event()
    allow_hook_finish = asyncio.Event()
    sleep_lock_states: list[bool] = []
    hook_lock_states: list[bool] = []

    actor_holder: list[AccountActor] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_lock_states.append(actor_holder[0]._write_lock.locked())
        clock.advance(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=2,
            inline_flood_wait_cap_seconds=30.0,
            base_backoff_seconds=0.1,
        ),
        clock=clock,
        sleep_fn=fake_sleep,
    )
    client = _FakeClient()
    actor = AccountActor(
        actor_key="acc_retry::memory",
        spec=_spec("acc_retry"),
        rate_limiter=limiter,
        client_factory=lambda _s: client,
        client_closer=lambda _c: asyncio.sleep(0),
        clock=clock,
    )
    actor_holder.append(actor)

    async def on_retry() -> None:
        hook_lock_states.append(actor._write_lock.locked())
        assert actor.is_write_held() is False
        hook_entered.set()
        await allow_hook_finish.wait()

    attempts = 0

    async def flaky_op(_c: Any) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionResetError("transient drop")
        return "recovered"

    t1 = asyncio.create_task(
        actor.execute_write(flaky_op, allow_retry=True, on_retry=on_retry)
    )
    await asyncio.wait_for(hook_entered.wait(), timeout=2.0)

    # on_retry 期间写锁已释放：同账号另一写操作可以无阻塞完成
    assert hook_lock_states == [False]
    assert actor._write_lock.locked() is False

    async def other_write(_c: Any) -> str:
        return "concurrent_ok"

    assert (
        await asyncio.wait_for(
            actor.execute_write(other_write, allow_retry=False), timeout=1.0
        )
        == "concurrent_ok"
    )

    allow_hook_finish.set()
    assert await asyncio.wait_for(t1, timeout=2.0) == "recovered"
    assert sleep_lock_states == [False]


@pytest.mark.asyncio
async def test_clear_cooldown_does_not_erase_newer_longer_cooldown():
    clock = _FakeClock()
    sleep_entered = asyncio.Event()
    allow_wake = asyncio.Event()

    async def controlled_sleep(seconds: float) -> None:
        sleep_entered.set()
        await allow_wake.wait()
        clock.advance(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=2,
            inline_flood_wait_cap_seconds=30.0,
        ),
        clock=clock,
        sleep_fn=controlled_sleep,
    )
    actor = AccountActor(
        actor_key="acc_cd::memory",
        spec=_spec("acc_cd"),
        rate_limiter=limiter,
        client_factory=lambda _s: _FakeClient(),
        client_closer=lambda _c: asyncio.sleep(0),
        clock=clock,
    )

    calls = 0

    async def op(_c: Any) -> str:
        nonlocal calls
        calls += 1
        raise _FloodWait(2)

    t1 = asyncio.create_task(actor.execute_write(op, allow_retry=True))
    await asyncio.wait_for(sleep_entered.wait(), timeout=2.0)

    # 休眠期间外部登记了更长的 60s 冷却
    limiter.record_flood_wait("acc_cd", 60.0)
    allow_wake.set()

    with pytest.raises(FloodWaitActiveError):
        await asyncio.wait_for(t1, timeout=2.0)
    # 醒来后不应清除 60s 冷却，也不应发出第二次 RPC
    assert calls == 1
    assert limiter.remaining_cooldown("acc_cd") == pytest.approx(58.0)


@pytest.mark.asyncio
async def test_non_adopted_actor_close_and_reconnect_invoke_closer_outside_connect_lock(
    monkeypatch,
):
    monkeypatch.setattr(
        gw_runtime, "is_bindable_client", lambda c: isinstance(c, _FakeClient)
    )
    runtime = gw_runtime.GatewayRuntime()
    closer_saw_connect_lock_locked: list[bool] = []
    actor_holder: list[AccountActor] = []

    async def closer(client: _FakeClient) -> None:
        closer_saw_connect_lock_locked.append(actor_holder[0]._connect_lock.locked())
        # 模拟 _safe_close_client.finally -> release_gateway_client -> Runtime._lock
        await runtime.release_client(client)
        client.closed = True
        client.is_connected = False

    actor = AccountActor(
        actor_key="acc_close::memory",
        spec=_spec("acc_close"),
        rate_limiter=runtime.rate_limiter,
        client_factory=lambda _s: _FakeClient(connected=True),
        client_closer=closer,
    )
    actor_holder.append(actor)

    first = await actor.ensure_connected()
    assert actor.adopted is False

    # reconnect() 关闭旧客户端时必须在 _connect_lock 之外调用 closer
    second = await asyncio.wait_for(actor.reconnect(), timeout=2.0)
    assert first.closed is True
    assert second is not first

    # close() 关闭非借用客户端时也必须在 _connect_lock 之外调用 closer
    await asyncio.wait_for(actor.close(), timeout=2.0)
    assert second.closed is True
    assert actor.connection_state == ConnectionState.CLOSED
    assert closer_saw_connect_lock_locked == [False, False]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_no_lock_order_inversion_between_runtime_lock_and_connect_lock(
    monkeypatch,
):
    """断言整个绑定/释放/回收生命周期内无 Runtime._lock <-> _connect_lock 相互嵌套。"""
    monkeypatch.setattr(
        gw_runtime, "is_bindable_client", lambda c: isinstance(c, _FakeClient)
    )

    runtime_ref: list[gw_runtime.GatewayRuntime] = []
    violations: list[str] = []

    async def safe_like_closer(client: _FakeClient) -> None:
        rt = runtime_ref[0]
        # 模拟 _safe_close_client 异步收尾并回调 release_gateway_client
        await asyncio.sleep(0)
        if rt._lock.locked():
            # 允许并发协程独立持锁，但当前协程不应带着 _connect_lock 重入
            pass
        await rt.release_client(client)
        client.closed = True
        client.is_connected = False

    sessions = SessionManager(
        client_factory=lambda _s: _FakeClient(connected=True),
        client_closer=safe_like_closer,
    )
    gw = TelegramGateway(session_manager=sessions)
    runtime = gw_runtime.GatewayRuntime(gateway=gw, rate_limiter=gw.rate_limiter)
    runtime_ref.append(runtime)

    # 包装 get_actor 与 AccountActor 的 _connect_lock 方法，检测是否在 Runtime._lock 内调用
    orig_get_actor = sessions.get_actor

    async def checked_get_actor(spec, *, invalidate_client_cache: bool = True):
        if runtime._lock.locked():
            violations.append("get_actor_called_under_runtime_lock")
        actor = await orig_get_actor(
            spec, invalidate_client_cache=invalidate_client_cache
        )
        if not getattr(actor, "_rt8_wrapped", False):
            actor._rt8_wrapped = True  # type: ignore[attr-defined]
            orig_adopt = actor.adopt_client
            orig_release = actor.release_adopted_client
            orig_close = actor.close

            async def wrapped_adopt(client: Any) -> int:
                if runtime._lock.locked():
                    violations.append("adopt_client_called_under_runtime_lock")
                return await orig_adopt(client)

            async def wrapped_release(
                client: Any = None, *, expected_generation: int | None = None
            ) -> bool:
                if runtime._lock.locked():
                    violations.append(
                        "release_adopted_client_called_under_runtime_lock"
                    )
                return await orig_release(
                    client, expected_generation=expected_generation
                )

            async def wrapped_close() -> None:
                if runtime._lock.locked():
                    violations.append("actor_close_called_under_runtime_lock")
                await orig_close()

            actor.adopt_client = wrapped_adopt  # type: ignore[method-assign]
            actor.release_adopted_client = wrapped_release  # type: ignore[method-assign]
            actor.close = wrapped_close  # type: ignore[method-assign]
        return actor

    sessions.get_actor = checked_get_actor  # type: ignore[method-assign]

    c1 = _FakeClient()
    c2 = _FakeClient()
    s1 = _spec("acc_order", api_id=1, api_hash="h1")
    s2 = _spec("acc_order", api_id=1, api_hash="h2")

    b1 = await runtime.ensure_binding(c1, s1)
    assert b1 is not None
    # 配置变更触发旧绑定释放与旧 Actor 关闭
    b2 = await runtime.ensure_binding(c1, s2)
    assert b2 is not None and b2 is not b1
    # 同账号新客户端替换旧客户端
    b3 = await runtime.ensure_binding(c2, s2)
    assert b3 is not None and b3 is not b2
    await runtime.release_client(c2)
    await runtime.invalidate_account("acc_order")
    await runtime.shutdown()

    assert violations == []


@pytest.mark.asyncio
async def test_concurrent_invalidate_account_and_ensure_binding_with_non_adopted_actor_no_abba(
    monkeypatch,
):
    """并发执行 ensure_binding 与 invalidate_account（含非借用 Actor）无 ABBA 死锁。"""
    monkeypatch.setattr(
        gw_runtime, "is_bindable_client", lambda c: isinstance(c, _FakeClient)
    )

    runtime_ref: list[gw_runtime.GatewayRuntime] = []
    closer_entered_count = 0

    async def safe_close_reentering_runtime(client: _FakeClient) -> None:
        nonlocal closer_entered_count
        closer_entered_count += 1
        # 故意放大交错窗口：挂起一次再回调 release_client 取 Runtime._lock
        await asyncio.sleep(0.005)
        await runtime_ref[0].release_client(client)
        client.closed = True
        client.is_connected = False

    sessions = SessionManager(
        client_factory=lambda _s: _FakeClient(connected=True),
        client_closer=safe_close_reentering_runtime,
    )
    gw = TelegramGateway(session_manager=sessions)
    runtime = gw_runtime.GatewayRuntime(gateway=gw, rate_limiter=gw.rate_limiter)
    runtime_ref.append(runtime)

    # 先通过公开 API 创建并连接一个非借用 Actor（adopted=False）
    spec_v1 = _spec("acc_abba", api_id=1, api_hash="v1")
    spec_v2 = _spec("acc_abba", api_id=1, api_hash="v2")
    non_adopted_actor = await gw.get_actor(spec_v1)
    await non_adopted_actor.ensure_connected()
    assert non_adopted_actor.adopted is False

    async def _worker_bind(idx: int) -> None:
        client = _FakeClient()
        for round_idx in range(8):
            sp = spec_v1 if (idx + round_idx) % 2 == 0 else spec_v2
            binding = await runtime.ensure_binding(client, sp)
            if binding is not None:
                await asyncio.sleep(0)
                if round_idx % 3 == 0:
                    await runtime.release_client(client)

    async def _worker_invalidate() -> None:
        for _ in range(8):
            # 每轮前再造一个非借用连接，确保 invalidate_account 持续触发 _client_closer
            actor = await gw.get_actor(spec_v1)
            if not actor.adopted:
                try:
                    await actor.ensure_connected()
                except ConnectionError:
                    pass
            await runtime.invalidate_account("acc_abba")
            await asyncio.sleep(0.002)

    await asyncio.wait_for(
        asyncio.gather(
            _worker_bind(0),
            _worker_bind(1),
            _worker_invalidate(),
        ),
        timeout=5.0,
    )

    assert closer_entered_count >= 1
    await runtime.invalidate_account("acc_abba")
    assert runtime.health_snapshot() == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_stale_release_client_does_not_clobber_concurrent_rebind(monkeypatch):
    """锁外 release_client 延迟完成时，不得误解除并发 ensure_binding 新建的绑定。"""
    monkeypatch.setattr(
        gw_runtime, "is_bindable_client", lambda c: isinstance(c, _FakeClient)
    )
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()
    spec = _spec("acc_gen")

    b1 = await runtime.ensure_binding(client, spec)
    assert b1 is not None
    actor = b1.actor

    release_paused = asyncio.Event()
    allow_release_finish = asyncio.Event()
    orig_release = b1.release

    async def delayed_release() -> None:
        release_paused.set()
        await allow_release_finish.wait()
        await orig_release()

    b1.release = delayed_release  # type: ignore[method-assign]

    t_rel = asyncio.create_task(runtime.release_client(client))
    await asyncio.wait_for(release_paused.wait(), timeout=2.0)

    # 旧 release 已摘表但尚未执行 binding.release()；此时并发重建同一客户端绑定
    b2 = await runtime.ensure_binding(client, spec)
    assert b2 is not None and b2 is not b1
    assert b2.actor is actor
    assert actor.adopted is True

    # 放行旧 release：通过代际号校验，不得解除 b2 的借用绑定
    allow_release_finish.set()
    await asyncio.wait_for(t_rel, timeout=2.0)

    assert actor.adopted is True
    assert actor.active_lease_count == 1
    assert runtime.binding_for_client(client) is b2
    await runtime.shutdown()
