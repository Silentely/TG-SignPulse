"""统一 Telegram Gateway 默认执行路径（Batch 4c）回归。

覆盖：开关与回退、借用绑定生命周期、账号级写串行、FloodWait 冷却隔离、
PeerResolver 缓存、重入保护、直连等价性与关闭路径解绑。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tg_signer.config import SignChatV3
from tg_signer.core import UserSigner
from tg_signer.core.gateway import runtime as gw_runtime
from tg_signer.core.gateway.account_actor import ConnectionState
from tg_signer.core.gateway.gateway import TelegramGateway
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec
from tg_signer.core.gateway.rate_limit import (
    AccountRateBudget,
    FloodWaitActiveError,
    RateLimitManager,
)
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    OperationReceipt,
    current_operation,
)


class _Flood(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"FLOOD_WAIT_{seconds}")
        self.value = seconds


class _FakeClient:
    def __init__(self) -> None:
        self.is_connected = True
        self.is_initialized = False
        self.closed = False
        self.sent: list[tuple] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def connect(self) -> bool:
        self.is_connected = True
        return True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def stop(self) -> None:
        self.is_connected = False

    async def send_message(self, chat_id, text, **kwargs):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.sent.append((chat_id, text, kwargs))
        self.in_flight -= 1
        return {"chat_id": chat_id, "text": text}


class _FailingSessions:
    async def get_actor(self, spec):  # pragma: no cover - 仅触发失败路径
        raise RuntimeError("gateway init boom")


class _FailingGateway:
    def __init__(self) -> None:
        self.sessions = _FailingSessions()
        self.peer_resolver = None

    async def shutdown(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_gateway_state(monkeypatch):
    gw_runtime.reset_gateway_runtime_for_tests()
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    yield
    gw_runtime.reset_gateway_runtime_for_tests()


def _spec(
    account: str = "acc_gw", *, in_memory: bool = True, **kwargs
) -> AccountClientSpec:
    return AccountClientSpec(
        account_name=account, workdir="/tmp/gw", in_memory=in_memory, **kwargs
    )


def _bindable(monkeypatch):
    monkeypatch.setattr(
        gw_runtime, "is_bindable_client", lambda client: isinstance(client, _FakeClient)
    )


def test_gateway_policy_default_env_and_registered_resolver(monkeypatch):
    # 布尔解析兼容布尔/数值/字符串与未知值（未知值回退默认）
    assert gw_runtime._parse_bool(True, False) is True
    assert gw_runtime._parse_bool(0, True) is False
    assert gw_runtime._parse_bool(2.0, False) is True
    assert gw_runtime._parse_bool("yes", False) is True
    assert gw_runtime._parse_bool("off", True) is False
    assert gw_runtime._parse_bool("banana", True) is True
    assert gw_runtime._parse_bool(object(), False) is False

    assert gw_runtime.is_gateway_enabled() is True

    monkeypatch.setenv("APP_GATEWAY_ENABLED", "false")
    assert gw_runtime.is_gateway_enabled() is False
    monkeypatch.setenv("APP_GATEWAY_ENABLED", "on")
    assert gw_runtime.is_gateway_enabled() is True

    # 宿主解析器优先于环境变量；显式覆盖优先于解析器。
    gw_runtime.set_gateway_policy_resolver(lambda: False)
    assert gw_runtime.is_gateway_enabled() is False
    gw_runtime.set_gateway_enabled_override(True)
    assert gw_runtime.is_gateway_enabled() is True

    # 解析器异常按默认开启处理，绝不阻断执行。
    gw_runtime.set_gateway_enabled_override(None)

    def _broken() -> bool:
        raise RuntimeError("policy boom")

    gw_runtime.set_gateway_policy_resolver(_broken)
    monkeypatch.delenv("APP_GATEWAY_ENABLED", raising=False)
    assert gw_runtime.is_gateway_enabled() is True


@pytest.mark.asyncio
async def test_binding_adopts_connected_client_serializes_writes_and_releases(
    monkeypatch,
):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()
    spec = _spec()

    binding = await runtime.ensure_binding(client, spec)
    assert binding is not None
    assert binding.actor.connection_state == ConnectionState.CONNECTED
    assert binding.actor.adopted is True
    assert binding.actor.active_lease_count == 1

    results = await asyncio.gather(
        *(
            binding.execute_write(lambda _i=i: client.send_message(1, f"m{_i}"))
            for i in range(5)
        )
    )
    assert [r["text"] for r in results] == [f"m{i}" for i in range(5)]
    assert client.max_in_flight == 1

    # 嵌套写不触发 ActorReentrancyError（外层已持有写锁，直接执行）
    async def outer():
        return await binding.execute_write(lambda: binding.execute_write(_inner))

    async def _inner():
        return "nested"

    assert await binding.execute_write(outer) == "nested"

    # 重新 ensure 复用同一绑定（不重复租约/重建 Actor）
    again = await runtime.ensure_binding(client, spec)
    assert again is binding
    assert binding.actor.active_lease_count == 1

    await runtime.release_client(client)
    assert binding.actor.connection_state == ConnectionState.DISCONNECTED
    assert binding.actor.adopted is False
    assert binding.actor.active_lease_count == 0
    # 借用模式绝不关闭客户端
    assert client.is_connected is True and client.closed is False
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_disabled_or_unbound_clients_fall_back_to_direct_path(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()

    gw_runtime.set_gateway_enabled_override(False)
    assert await runtime.ensure_binding(client, _spec()) is None
    assert (
        await runtime.execute_write_for_client(
            client, lambda: client.send_message(2, "x")
        )
    ) == {"chat_id": 2, "text": "x"}
    gw_runtime.set_gateway_enabled_override(True)

    # 未连接客户端不建立绑定，避免绕过既有 async with 连接校验
    client.is_connected = False
    assert await runtime.ensure_binding(client, _spec()) is None

    # 非 Client 测试替身（例如 MagicMock）不允许被绑定
    gw_runtime.set_gateway_enabled_override(True)
    monkeypatch.setattr(gw_runtime, "is_bindable_client", lambda _c: False)
    client.is_connected = True
    assert await runtime.ensure_binding(client, _spec()) is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_gateway_init_failure_falls_back_and_executes_callback_once(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime(gateway=_FailingGateway())
    client = _FakeClient()
    calls = 0

    async def op():
        nonlocal calls
        calls += 1
        return "ok"

    assert await runtime.ensure_binding(client, _spec()) is None
    assert await runtime.execute_write_for_client(client, op) == "ok"
    assert calls == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_flood_wait_on_account_a_does_not_block_b_and_records_cooldown(
    monkeypatch,
):
    _bindable(monkeypatch)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=1,
            inline_flood_wait_cap_seconds=5.0,
            base_backoff_seconds=0.1,
        ),
        sleep_fn=fake_sleep,
    )
    runtime = gw_runtime.GatewayRuntime(
        gateway=TelegramGateway(rate_limiter=limiter), rate_limiter=limiter
    )
    client_a = _FakeClient()
    client_b = _FakeClient()
    binding_a = await runtime.ensure_binding(client_a, _spec("acc_a"))
    binding_b = await runtime.ensure_binding(client_b, _spec("acc_b"))
    assert binding_a is not None and binding_b is not None

    async def hit_long_flood():
        raise _Flood(120)

    with pytest.raises(FloodWaitActiveError) as exc_info:
        await binding_a.execute_write(hit_long_flood, allow_retry=True)
    assert exc_info.value.retry_after_seconds == 120.0
    # 既有 FloodWait 解析链按整数 value 识别等待秒数
    assert exc_info.value.value == 120
    from tg_signer.utils import extract_flood_wait_seconds

    assert extract_flood_wait_seconds(exc_info.value) == 120
    assert slept == []  # 长 FloodWait 不在网关内阻塞

    # 账号 B 完全不受影响
    async def _ok():
        return "b_ok"

    assert await binding_b.execute_write(_ok) == "b_ok"
    health = {h.account_name: h for h in runtime.health_snapshot()}
    assert health["acc_a"].remaining_cooldown_seconds > 0
    assert health["acc_b"].remaining_cooldown_seconds == 0

    # 短 FloodWait 在网关内按真实秒数等待并重试一次
    client_c = _FakeClient()
    binding_c = await runtime.ensure_binding(client_c, _spec("acc_c"))
    attempts = 0

    async def short_flood_then_ok():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _Flood(2)
        return "ok_after_flood"

    assert (
        await binding_c.execute_write(short_flood_then_ok, allow_retry=True)
        == "ok_after_flood"
    )
    assert slept == [2]
    assert limiter.remaining_cooldown("acc_c") == 0.0
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_raw_write_serializes_without_retry_or_cooldown_classification(
    monkeypatch,
):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    binding = await runtime.ensure_binding(_FakeClient(), _spec("acc_raw"))
    assert binding is not None

    async def flood():
        raise _Flood(30)

    with pytest.raises(_Flood):
        await binding.execute_write_raw(flood)
    assert runtime.rate_limiter.remaining_cooldown("acc_raw") == 0.0

    from tg_signer.compat import raw
    from tg_signer.core.kurigram_compat import patched_invoke

    query = raw.functions.help.GetConfig()
    delegate = AsyncMock()

    async def rpc():
        await patched_invoke(
            binding.client, query, invoke_fn=delegate, retries=7, sleep_threshold=6
        )

    async def write():
        await binding.execute_write_raw(rpc)
        await rpc()

    await binding.execute_write(write)
    await rpc()
    assert [call.kwargs for call in delegate.await_args_list] == [
        {"retries": 7, "sleep_threshold": 6},
        {"retries": 1, "sleep_threshold": 0, "retry_delay": 0},
        {"retries": 7, "sleep_threshold": 6},
    ]
    await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["execute_read", "execute_write"])
@pytest.mark.parametrize("flood", [False, True])
async def test_managed_rpc_uses_one_sdk_attempt_per_gateway_attempt(
    monkeypatch, operation, flood
):
    from tg_signer.compat import Session, errors, raw
    from tg_signer.core.kurigram_compat import patched_invoke

    _bindable(monkeypatch)
    client = _FakeClient()
    client.no_updates = client.takeout_id = False
    client.fetch_peers = AsyncMock()
    session = Session.__new__(Session)
    session.is_started = asyncio.Event()
    session.is_started.set()
    session.send = AsyncMock(
        side_effect=errors.FloodWait(90) if flood else ConnectionResetError("reset")
    )
    client.session = session

    sleep = AsyncMock()
    limiter = RateLimitManager(sleep_fn=sleep)
    runtime = gw_runtime.GatewayRuntime(rate_limiter=limiter)
    binding = await runtime.ensure_binding(client, _spec("acc_rpc"))

    async def request():
        # 显式传入 SDK 重试/等待参数和自定义超时，模拟高层 SDK 方法。
        return await patched_invoke(
            client, raw.functions.help.GetConfig(), 10, 12.0, 100.0
        )

    try:
        with pytest.raises(FloodWaitActiveError if flood else TimeoutError) as caught:
            await getattr(binding, operation)(request)
        assert caught.value.gateway_retried is True
        assert session.send.await_count == (1 if flood else 2)
        assert all(
            call.kwargs["timeout"] == 12.0 for call in session.send.await_args_list
        )
        assert sleep.await_count == (0 if flood else 1)
        if flood:
            assert caught.value.retry_after_seconds == 90
            with pytest.raises(FloodWaitActiveError) as cooling_down:
                await getattr(binding, operation)(request)
            assert cooling_down.value.gateway_retried is True
            assert session.send.await_count == 1
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_peer_resolution_propagates_flood_wait_before_trying_alternative_peers(
    monkeypatch,
):
    from tg_signer.compat import errors
    from tg_signer.core.peer_resolver import resolve_peer_id

    _bindable(monkeypatch)
    client = _FakeClient()
    client.get_chat = AsyncMock(side_effect=errors.SlowmodeWait(90))
    client.get_dialogs = AsyncMock()
    runtime = gw_runtime.GatewayRuntime(rate_limiter=RateLimitManager())
    binding = await runtime.ensure_binding(client, _spec("acc_peer_flood"))
    try:
        with pytest.raises(FloodWaitActiveError) as caught:
            await binding.resolve_peer(-123, lambda ref: resolve_peer_id(client, ref))
        assert caught.value.retry_after_seconds == 90
        client.get_chat.assert_awaited_once_with(-123)
        client.get_dialogs.assert_not_called()
    finally:
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_worker_call_with_retry_routes_through_gateway_and_honors_switch(
    monkeypatch,
):
    _bindable(monkeypatch)
    signer = UserSigner.__new__(UserSigner)
    client = _FakeClient()
    signer.app = client
    signer._gateway_spec = _spec("acc_worker")
    signer.log = lambda *args, **kwargs: None

    async def ready():
        return None

    signer._ensure_app_ready = ready

    result = await signer._call_with_retry(
        lambda: client.send_message(10, "hello"), operation="send"
    )
    assert result == {"chat_id": 10, "text": "hello"}
    runtime = gw_runtime.get_gateway_runtime()
    binding = runtime.binding_for_client(client)
    assert binding is not None
    assert binding.actor.active_lease_count == 1

    # 关闭开关后新客户端直接执行，不创建绑定
    gw_runtime.set_gateway_enabled_override(False)
    direct_client = _FakeClient()
    signer.app = direct_client
    result = await signer._call_with_retry(
        lambda: direct_client.send_message(11, "direct"), operation="send"
    )
    assert result == {"chat_id": 11, "text": "direct"}
    assert runtime.binding_for_client(direct_client) is None


@pytest.mark.asyncio
async def test_peer_resolution_is_cached_per_account_via_gateway(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    binding = await runtime.ensure_binding(_FakeClient(), _spec("acc_peer"))
    assert binding is not None
    fetches = 0

    async def fetcher(ref):
        nonlocal fetches
        fetches += 1
        return {"ref": ref, "seq": fetches}

    first = await binding.resolve_peer("@bot", fetcher)
    second = await binding.resolve_peer("@BOT", fetcher)
    assert first == second and fetches == 1

    refreshed = await binding.resolve_peer("@bot", fetcher, force_refresh=True)
    assert refreshed["seq"] == 2
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_peer_cache_scope_is_per_client_and_part_of_cache_key(monkeypatch):
    _bindable(monkeypatch)
    c1 = _FakeClient()
    c2 = _FakeClient()
    assert gw_runtime.peer_cache_scope(c1) == gw_runtime.peer_cache_scope(c1)
    assert gw_runtime.peer_cache_scope(c1) != gw_runtime.peer_cache_scope(c2)

    runtime = gw_runtime.GatewayRuntime()
    binding = await runtime.ensure_binding(c1, _spec("acc_peer_scope"))
    fetches = 0

    async def fetcher(_ref):
        nonlocal fetches
        fetches += 1
        return fetches

    await binding.resolve_peer(
        "chat", fetcher, cache_key=(gw_runtime.peer_cache_scope(c1), "chat")
    )
    await binding.resolve_peer(
        "chat", fetcher, cache_key=(gw_runtime.peer_cache_scope(c2), "chat")
    )
    # 不同客户端作用域不得命中同一 peer 解析缓存（否则新客户端缺少预热）
    assert fetches == 2
    await binding.resolve_peer(
        "chat", fetcher, cache_key=(gw_runtime.peer_cache_scope(c1), "chat")
    )
    assert fetches == 2
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_critical_section_reentry_does_not_deadlock_close_path(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_reentry"))
    assert binding is not None

    async def close_from_inside():
        async with runtime._critical_section():
            # 关闭回调在同协程内重入 release_client 不得自锁
            await runtime.release_client(client)

    await asyncio.wait_for(close_from_inside(), timeout=1.0)
    assert runtime.binding_for_client(client) is None
    assert binding.actor.active_lease_count == 0


@pytest.mark.asyncio
async def test_released_binding_blocks_factory_and_requires_rebind(monkeypatch):
    _bindable(monkeypatch)

    def factory(_spec):
        raise AssertionError("factory must not be called for a released binding")

    runtime = gw_runtime.GatewayRuntime(gateway=TelegramGateway(client_factory=factory))
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_released"))
    assert binding is not None
    await runtime.release_client(client)

    with pytest.raises(ConnectionError, match="binding released"):
        await binding.actor.execute_write(lambda _c: asyncio.sleep(0))
    # 重新绑定后复用同一 Actor/客户端，不会出现第二套会话
    rebound = await runtime.ensure_binding(client, _spec("acc_released"))
    assert rebound is not None and rebound.actor is binding.actor
    assert await rebound.execute_write(lambda: client.send_message(12, "ok")) == {
        "chat_id": 12,
        "text": "ok",
    }
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_max_attempts_caps_retry_budget(monkeypatch):
    _bindable(monkeypatch)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=3, base_backoff_seconds=0.0
        ),
        sleep_fn=fake_sleep,
    )
    runtime = gw_runtime.GatewayRuntime(
        gateway=TelegramGateway(rate_limiter=limiter), rate_limiter=limiter
    )
    binding = await runtime.ensure_binding(_FakeClient(), _spec("acc_budget"))
    attempts = 0

    async def always_transient():
        nonlocal attempts
        attempts += 1
        raise ConnectionResetError("reset")

    with pytest.raises(ConnectionResetError):
        await binding.execute_write(always_transient, allow_retry=True, max_attempts=2)
    assert attempts == 2
    assert len(slept) == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_adopted_reconnect_reuses_same_client(monkeypatch):
    _bindable(monkeypatch)
    factory_calls = 0

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return _FakeClient()

    runtime = gw_runtime.GatewayRuntime(
        gateway=TelegramGateway(client_factory=factory, client_closer=lambda _c: None)
    )
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_reconnect_adopted"))
    assert binding is not None
    client.is_connected = False
    reconnected = await binding.actor.reconnect()
    assert reconnected is client
    assert client.is_connected is True
    assert factory_calls == 0
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_attempted_receipt_blocks_gateway_retry_and_resend(monkeypatch):
    _bindable(monkeypatch)
    signer = UserSigner.__new__(UserSigner)
    client = _FakeClient()
    signer.app = client
    signer._gateway_spec = _spec("acc_receipt")
    signer.log = lambda *args, **kwargs: None

    async def ready():
        return None

    signer._ensure_app_ready = ready
    attempts = 0

    async def flood_then_ok():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _Flood(2)
        return "ok"

    token = current_operation.set(
        OperationReceipt(
            operation_id="op",
            node_id="node",
            attempt=1,
            kind="send",
            state=OperationAttemptState.ATTEMPTED,
        )
    )
    try:
        with pytest.raises(FloodWaitActiveError):
            await signer._call_with_retry(flood_then_ok, operation="send")
    finally:
        current_operation.reset(token)
    # 已尝试过外部操作：绝不因短 FloodWait 自动重发
    assert attempts == 1


@pytest.mark.asyncio
async def test_resolve_chat_peer_uses_gateway_cache_and_falls_back(monkeypatch):
    from tg_signer.core import peer_resolver as peer_resolver_module

    _bindable(monkeypatch)
    calls: list[int] = []

    async def fake_resolve(_client, chat_id, **_kwargs):
        calls.append(chat_id)
        return SimpleNamespace(
            chat_id=chat_id, chat=None, method="direct", dialogs_scanned=0
        )

    monkeypatch.setattr(peer_resolver_module, "resolve_peer_id", fake_resolve)

    signer = UserSigner.__new__(UserSigner)
    client = _FakeClient()
    signer.app = client
    signer._gateway_spec = _spec("acc_peer_resolve")
    signer.log = lambda *args, **kwargs: None

    async def ready():
        return None

    signer._ensure_app_ready = ready
    chat = SignChatV3(chat_id=123456, actions=[])
    first = await signer._resolve_chat_peer(chat)
    second = await signer._resolve_chat_peer(chat)
    assert first is not None and second is not None
    assert calls == [123456]  # 同一客户端作用域内命中 peer 缓存

    # Gateway 关闭时回退直连（仍会重新解析）
    gw_runtime.set_gateway_enabled_override(False)
    fresh = SignChatV3(chat_id=654321, actions=[])
    await signer._resolve_chat_peer(fresh)
    assert calls[-1] == 654321


@pytest.mark.asyncio
async def test_confirmed_target_is_rechecked_before_actions_after_gateway_prewarm(
    monkeypatch,
):
    from pyrogram import raw
    from pyrogram.types import Chat

    from tg_signer.core.context import UserSignerWorkerContext
    from tg_signer.core.peer_resolver import TargetPeerInaccessible

    _bindable(monkeypatch)
    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)

    client = _FakeClient()
    client.get_chat = AsyncMock(return_value=Chat(id=-123, title="Group"))
    signer = UserSigner.__new__(UserSigner)
    signer.app = client
    signer._gateway_spec = _spec("acc_peer_revoked")
    signer.context = UserSignerWorkerContext(sign_chats={}, chat_messages={})
    signer.log = lambda *args, **kwargs: None
    signer._run_pulseflow_chat = AsyncMock()
    chat = SignChatV3(
        chat_id=-123,
        resolved_target={"username": "ExampleGroup"},
        actions=[{"action": 1, "text": "签到"}],
        execution_engine="v4",
    )

    await signer.preheat_chats([chat])
    # 确认两次预热在同一客户端上复用了真实 Gateway 的 TTL 缓存。
    await signer.preheat_chats([chat])
    client.get_chat.assert_awaited_once_with(-123)
    client.get_chat.return_value = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Group")
    )

    with pytest.raises(
        RuntimeError, match="当前账号无法访问已确认目标 chat_id=-123"
    ) as exc:
        await signer.sign_a_chat(chat)
    assert isinstance(exc.value.__cause__, TargetPeerInaccessible)
    assert [call.args for call in client.get_chat.await_args_list] == [(-123,), (-123,)]
    signer._run_pulseflow_chat.assert_not_awaited()
    assert not client.sent


@pytest.mark.asyncio
async def test_request_callback_answer_serializes_when_bound(monkeypatch):
    from tg_signer.core.kurigram_compat import managed_rpc_active

    _bindable(monkeypatch)
    callbacks: list[tuple] = []

    class _CallbackClient(_FakeClient):
        async def request_callback_answer(
            self, chat_id, message_id, callback_data=None, timeout=None, **kwargs
        ):
            assert managed_rpc_active()
            assert runtime.rate_limiter.write_lock("acc_callback").locked()
            callbacks.append((chat_id, message_id, callback_data, timeout))
            return SimpleNamespace(message="ok")

    client = _CallbackClient()
    runtime = gw_runtime.get_gateway_runtime()
    assert await runtime.ensure_binding(client, _spec("acc_callback")) is not None

    signer = UserSigner.__new__(UserSigner)
    signer.app = client
    signer._gateway_spec = _spec("acc_callback")
    signer.log = lambda *args, **kwargs: None
    signer.context = SimpleNamespace(
        last_callback_answer=None, last_callback_unconfirmed=False
    )

    async def ready():
        return None

    signer._ensure_app_ready = ready
    answer = await signer.request_callback_answer(client, 1, 2, "cb-data")
    assert answer.message == "ok"
    assert callbacks == [(1, 2, "cb-data", 5)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_binding", [False, True])
async def test_signer_callback_fallback_uses_shared_lock_and_cooldown(
    monkeypatch, stale_binding
):
    from tg_signer.compat import raw
    from tg_signer.core.kurigram_compat import managed_rpc_active, patched_invoke

    _bindable(monkeypatch)
    runtime = gw_runtime.get_gateway_runtime()
    limiter = runtime.rate_limiter
    spec = _spec("acc_callback_fallback")
    sdk = AsyncMock(side_effect=_Flood(5))
    receipt = OperationReceipt("op", "click", 1, "callback")
    client = _FakeClient()

    async def callback(*args, **kwargs):
        assert managed_rpc_active()
        assert limiter.write_lock(spec.account_name).locked()
        assert receipt.state is OperationAttemptState.ATTEMPTED
        await patched_invoke(client, raw.functions.help.GetConfig(), invoke_fn=sdk)

    client.request_callback_answer = AsyncMock(side_effect=callback)
    if stale_binding:
        binding = await runtime.ensure_binding(client, spec)
        binding.execute_write = AsyncMock(
            side_effect=ConnectionError("binding released")
        )

    signer = UserSigner.__new__(UserSigner)
    signer.app = client
    signer._gateway_spec = spec
    signer.log = lambda *args, **kwargs: None
    signer.context = SimpleNamespace(
        last_callback_answer=None, last_callback_unconfirmed=False
    )
    token = current_operation.set(receipt)
    try:
        async with limiter.write_lock(spec.account_name):
            queued = asyncio.create_task(
                signer.request_callback_answer(client, 1, 2, "cb-data")
            )
            await asyncio.sleep(0)
            assert not queued.done()
            assert receipt.state is OperationAttemptState.NOT_STARTED
            sdk.assert_not_awaited()
        with pytest.raises(FloodWaitActiveError):
            await asyncio.wait_for(queued, 2)
        with pytest.raises(FloodWaitActiveError):
            await signer.request_callback_answer(client, 1, 2, "cb-data")
    finally:
        current_operation.reset(token)
    assert 0 < limiter.remaining_cooldown(spec.account_name) <= 5
    client.request_callback_answer.assert_awaited_once_with(
        1, 2, callback_data="cb-data", timeout=5
    )
    sdk.assert_awaited_once()
    assert sdk.await_args.kwargs == {
        "retries": 1,
        "sleep_threshold": 0,
        "retry_delay": 0,
    }
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_resolve_peer_read_retry_reconnects_same_client(monkeypatch):
    _bindable(monkeypatch)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=1, base_backoff_seconds=0.0
        ),
        sleep_fn=fake_sleep,
    )
    runtime = gw_runtime.GatewayRuntime(
        gateway=TelegramGateway(rate_limiter=limiter), rate_limiter=limiter
    )
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_read_retry"))
    assert binding is not None
    calls = 0

    async def fetcher(_ref):
        nonlocal calls
        calls += 1
        return "peer"

    reconnects = 0

    async def reconnect():
        nonlocal reconnects
        reconnects += 1
        client.is_connected = True

    client.is_connected = False
    assert (
        await binding.resolve_peer(
            "peer", fetcher, on_retry=reconnect, force_refresh=True
        )
        == "peer"
    )
    # 借用连接瞬断：读路径先经 on_retry 重连同客户端，再执行解析
    assert reconnects == 1
    assert calls == 1
    assert binding.actor._client is client
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_safe_close_client_releases_gateway_binding(monkeypatch):
    from tg_signer.core.client import _safe_close_client

    _bindable(monkeypatch)
    runtime = gw_runtime.get_gateway_runtime()
    client = _FakeClient()
    spec = _spec("acc_close")
    binding = await runtime.ensure_binding(client, spec)
    assert binding is not None

    await _safe_close_client(client, timeout=0.1)
    assert runtime.binding_for_client(client) is None
    assert binding.actor.connection_state == ConnectionState.DISCONNECTED
    assert binding.actor.active_lease_count == 0


@pytest.mark.asyncio
async def test_rebinding_new_client_reuses_actor_and_helper_paths(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    spec = _spec("acc_rebind")
    first_client = _FakeClient()
    second_client = _FakeClient()
    first = await runtime.ensure_binding(first_client, spec)
    second = await runtime.ensure_binding(second_client, spec)
    assert first is not None and second is not None
    assert first.actor is second.actor
    # 新客户端接管借用所有权，旧绑定不再可用且旧客户端未被关闭
    assert runtime.binding_for_client(first_client) is None
    assert first_client.is_connected is True
    assert second.actor._client is second_client

    async def _read():
        return "read_ok"

    assert await second.execute_read(_read) == "read_ok"
    assert (
        await runtime.execute_write_for_client(
            second_client, lambda: second_client.send_message(3, "via-helper")
        )
    ) == {"chat_id": 3, "text": "via-helper"}

    async def _raw():
        return "raw_ok"

    assert await second.execute_write_raw(_raw) == "raw_ok"
    assert await runtime.execute_write_raw_for_client(second_client, _raw) == "raw_ok"

    # 原始写重入：外层已持有写锁时直接执行
    async def _raw_outer():
        return await second.execute_write_raw(_raw)

    assert await second.execute_write_raw(_raw_outer) == "raw_ok"

    # 未绑定客户端：helper 直接执行；release 为无操作
    assert await runtime.execute_write_raw_for_client(_FakeClient(), _raw) == "raw_ok"
    await runtime.release_client(_FakeClient())

    # 释放异常被隔离，关闭过程不抛出
    binding = runtime.binding_for_client(second_client)
    assert binding is not None

    async def _boom():
        raise RuntimeError("release boom")

    monkeypatch.setattr(binding, "release", _boom)
    await runtime.release_client(second_client)

    # gateway.shutdown 异常同样被隔离
    async def _shutdown_boom():
        raise RuntimeError("shutdown boom")

    monkeypatch.setattr(runtime.gateway, "shutdown", _shutdown_boom)
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_transient_disconnect_retries_on_same_client_with_on_retry(monkeypatch):
    _bindable(monkeypatch)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=1, base_backoff_seconds=0.0
        ),
        sleep_fn=fake_sleep,
    )
    runtime = gw_runtime.GatewayRuntime(
        gateway=TelegramGateway(rate_limiter=limiter), rate_limiter=limiter
    )
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_reconnect"))
    assert binding is not None
    reconnects = 0

    async def reconnect() -> None:
        nonlocal reconnects
        reconnects += 1
        client.is_connected = True

    # 借用连接瞬断：同层重试先重连同一客户端，再执行原操作（不新建会话）
    client.is_connected = False
    result = await binding.execute_write(
        lambda: client.send_message(8, "after-reconnect"),
        allow_retry=True,
        on_retry=reconnect,
    )
    assert result == {"chat_id": 8, "text": "after-reconnect"}
    assert reconnects == 1
    assert slept == [0.0]
    assert binding.actor._client is client
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_credential_change_rebuilds_actor_on_same_client(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    invalidated: list[str] = []
    runtime.gateway.adapter.invalidate_cache = invalidated.append
    client = _FakeClient()
    old_spec = _spec("acc_fp", api_id=1, api_hash="hash-a")
    new_spec = _spec("acc_fp", api_id=2, api_hash="hash-b")
    old_binding = await runtime.ensure_binding(client, old_spec)
    assert old_binding is not None

    new_binding = await runtime.ensure_binding(client, new_spec)
    assert new_binding is not None
    assert new_binding.actor is not old_binding.actor
    assert new_binding.actor.config_fingerprint == new_spec.config_fingerprint()
    assert new_binding.actor.adopted is True
    assert client.is_connected is True
    # 借用模式下配置指纹变化只重建 Actor，不得移除仍在使用的客户端缓存
    assert invalidated == []
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_mode_switch_same_client_drops_old_actor_binding(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()
    mem_spec = _spec("acc_mode", in_memory=True)
    file_spec = _spec("acc_mode", in_memory=False)
    mem_binding = await runtime.ensure_binding(client, mem_spec)
    assert mem_binding is not None

    file_binding = await runtime.ensure_binding(client, file_spec)
    assert file_binding is not None
    assert file_binding.actor.actor_key.endswith("::file")
    assert mem_binding.actor.active_lease_count == 0
    # 旧 Actor 绑定已移除，不会残留第二个所有权
    assert runtime._by_actor.get("acc_mode::memory") is None
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_adopted_disconnected_client_is_not_recreated_and_close_keeps_client(
    monkeypatch,
):
    _bindable(monkeypatch)
    factory_calls = 0

    def factory(_spec):
        nonlocal factory_calls
        factory_calls += 1
        return _FakeClient()

    gateway = TelegramGateway(client_factory=factory, client_closer=lambda _c: None)
    runtime = gw_runtime.GatewayRuntime(gateway=gateway)
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("acc_adopted"))
    assert binding is not None

    # 借用连接被外部生命周期关闭：不重建第二套连接，抛出可恢复的连接错误。
    client.is_connected = False
    with pytest.raises(ConnectionError, match="adopted client is disconnected"):
        await binding.actor.execute_write(lambda _c: asyncio.sleep(0))
    assert factory_calls == 0
    assert binding.actor.connection_state == ConnectionState.DISCONNECTED

    # 客户端重连后 ensure 恢复借用，旧绑定继续可用（不产生第二套连接）
    client.is_connected = True
    resumed = await runtime.ensure_binding(client, _spec("acc_adopted"))
    assert resumed is binding
    assert binding.actor.adopted is True
    assert factory_calls == 0
    assert await binding.execute_write(lambda: client.send_message(7, "resumed")) == {
        "chat_id": 7,
        "text": "resumed",
    }

    # 断开后借用所有权保留，便于同一客户端重连；显式解除后重复释放返回 False
    client.is_connected = False
    with pytest.raises(ConnectionError):
        await binding.actor.execute_write(lambda _c: asyncio.sleep(0))
    assert await binding.actor.release_adopted_client() is True
    assert await binding.actor.release_adopted_client() is False

    # 重新借用后：错误客户端不解除绑定；Actor 关闭借用连接时不得 stop 客户端
    client.is_connected = True
    await binding.actor.adopt_client(client)
    assert await binding.actor.release_adopted_client(_FakeClient()) is False
    await binding.actor.close()
    assert client.is_connected is True
    assert binding.actor.adopted is False
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_keyword_monitor_send_helper_routes_through_gateway(monkeypatch):
    from backend.services.keyword_monitor.runtime import KeywordMonitorService

    _bindable(monkeypatch)
    service = KeywordMonitorService()
    client = _FakeClient()
    service._gateway_specs[client] = _spec("acc_monitor")
    result = await service._call_client_with_retry(
        client,
        lambda: client.send_message(9, "keyword-hit"),
        operation="keyword monitor continue send_message",
    )
    assert result == {"chat_id": 9, "text": "keyword-hit"}
    assert gw_runtime.get_gateway_runtime().binding_for_client(client) is not None


@pytest.mark.asyncio
async def test_module_level_release_and_shutdown_helpers(monkeypatch):
    _bindable(monkeypatch)
    client = _FakeClient()
    runtime = gw_runtime.get_gateway_runtime()
    binding = await runtime.ensure_binding(client, _spec("acc_helpers"))
    assert binding is not None

    await gw_runtime.release_gateway_client(None)
    await gw_runtime.release_gateway_client(client)
    assert runtime.binding_for_client(client) is None

    await runtime.ensure_binding(client, _spec("acc_helpers"))
    await gw_runtime.shutdown_gateway_runtime()
    # 注册表清空后再调用安全无操作
    await gw_runtime.shutdown_gateway_runtime()
    await gw_runtime.release_gateway_client(client)

    # 无注册表时提前返回
    gw_runtime.reset_gateway_runtime_for_tests()
    await gw_runtime.release_gateway_client(client)


def test_is_bindable_client_rejects_non_client_objects():
    assert gw_runtime.is_bindable_client(object()) is False
    assert gw_runtime.is_bindable_client(None) is False


def test_build_account_client_spec_uses_same_credentials_and_proxy(monkeypatch):
    from tg_signer.core import client as core_client

    monkeypatch.setattr(
        core_client, "_ACCOUNT_CREDENTIAL_RESOLVER", lambda _name: (123456, "abc")
    )
    spec = gw_runtime.build_account_client_spec(
        "acc_spec",
        workdir="/tmp/gw",
        in_memory=True,
        proxy="socks5://127.0.0.1:1080",
    )
    assert spec.api_id == 123456 and spec.api_hash == "abc"
    assert spec.proxy == {
        "scheme": "socks5",
        "hostname": "127.0.0.1",
        "port": 1080,
        "username": None,
        "password": None,
    }
    assert spec.config_fingerprint()

    # 单边显式凭据失败时保留原始配置（绑定阶段仍会安全回退）
    monkeypatch.setattr(core_client, "_ACCOUNT_CREDENTIAL_RESOLVER", None)
    spec2 = gw_runtime.build_account_client_spec("acc_spec2", api_id=1, api_hash=None)
    assert spec2.api_id == 1 and spec2.api_hash is None

    # proxy=None / 空 dict 与 get_client 的 ``proxy or get_proxy()`` 口径一致
    monkeypatch.setenv("TG_PROXY", "socks5://10.0.0.1:1080")
    from_env = gw_runtime.build_account_client_spec("acc_spec3")
    from_empty = gw_runtime.build_account_client_spec("acc_spec3", proxy={})
    assert from_env.proxy == from_empty.proxy
    assert from_env.proxy["hostname"] == "10.0.0.1"
    monkeypatch.delenv("TG_PROXY", raising=False)


@pytest.mark.asyncio
async def test_unbound_write_rechecks_cooldown_after_lock():
    from tg_signer.core.gateway.rate_limit import FloodWaitActiveError, RateLimitManager

    limiter = RateLimitManager()

    async def unexpected_send():
        pytest.fail("冷却期间不应发送")

    async with limiter.write_lock("acc"):
        pending = asyncio.create_task(limiter.execute_unbound("acc", unexpected_send))
        await asyncio.sleep(0)
        assert not pending.done()
        limiter.record_flood_wait("acc", 60)
    with pytest.raises(FloodWaitActiveError):
        await pending


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [True, False])
async def test_unbound_rpc_single_attempt_and_cooldown(write, caplog):
    from tg_signer.compat import raw
    from tg_signer.core.gateway.account_actor import ActorReentrancyError
    from tg_signer.core.gateway.rate_limit import FloodWaitActiveError, RateLimitManager
    from tg_signer.core.kurigram_compat import managed_rpc_active, patched_invoke

    limiter = RateLimitManager()
    delegate = AsyncMock(side_effect=_Flood(5))

    async def rpc():
        assert managed_rpc_active()
        assert limiter.write_lock("acc").locked() is write
        if write:
            with pytest.raises(ActorReentrancyError):
                await limiter.execute_unbound("acc", rpc)
        await patched_invoke(
            _FakeClient(), raw.functions.help.GetConfig(), invoke_fn=delegate
        )

    with pytest.raises(FloodWaitActiveError) as error:
        await limiter.execute_unbound("acc", rpc, write=write, allow_retry=False)
    assert isinstance(error.value.__cause__, _Flood)
    assert not managed_rpc_active()
    assert not limiter.write_lock("acc").locked()
    assert 0 < limiter.remaining_cooldown("acc") <= 5
    with pytest.raises(FloodWaitActiveError):
        await limiter.execute_unbound("acc", rpc)
    delegate.assert_awaited_once()
    assert delegate.await_args.kwargs == {
        "retries": 1,
        "sleep_threshold": 0,
        "retry_delay": 0,
    }
    assert caplog.text.count("Gateway 未绑定") == 1


@pytest.mark.asyncio
async def test_bound_and_unbound_share_write_lock(monkeypatch):
    _bindable(monkeypatch)
    runtime = gw_runtime.GatewayRuntime()
    client = _FakeClient()
    binding = await runtime.ensure_binding(client, _spec("serial", in_memory=False))
    limiter = runtime.rate_limiter
    order = []

    async def send(i):
        order.append(i)
        await asyncio.sleep(0)
        order.append(i)

    await asyncio.gather(
        binding.execute_write(lambda: send(1)),
        limiter.execute_unbound("serial", lambda: send(2)),
        limiter.execute_unbound("serial", lambda: send(3)),
    )
    assert order == [1, 1, 2, 2, 3, 3]
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_disabled_gateway_does_not_warn_or_manage_monitor_rpc(caplog):
    from backend.services.keyword_monitor import KeywordMonitorService
    from tg_signer.core.kurigram_compat import managed_rpc_active

    gw_runtime.set_gateway_enabled_override(False)
    service = KeywordMonitorService()
    client = _FakeClient()
    service._gateway_specs[client] = _spec()

    async def direct():
        assert not managed_rpc_active()
        return 42

    assert await service._call_client_with_retry(client, direct, operation="send") == 42
    assert "Gateway 未绑定" not in caplog.text


@pytest.mark.asyncio
async def test_unbound_peer_warmup_uses_shared_lock_and_cooldown(monkeypatch):
    from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
    from tg_signer.core.kurigram_compat import managed_rpc_active

    _bindable(monkeypatch)
    runtime = gw_runtime.get_gateway_runtime()
    monkeypatch.setattr(runtime, "ensure_binding", AsyncMock(return_value=None))
    signer = UserSigner.__new__(UserSigner)
    signer.app = _FakeClient()
    signer._gateway_spec = _spec("warmup", in_memory=False)
    signer._ensure_app_ready = AsyncMock()
    signer.log = lambda *args, **kwargs: None
    limiter = runtime.rate_limiter
    chat = SignChatV3(chat_id=123456, actions=[])

    async def resolve(*args, **kwargs):
        assert managed_rpc_active()
        assert limiter.write_lock("warmup").locked()
        raise _Flood(3600)

    rpc = AsyncMock(side_effect=resolve)
    signer.app.get_chat = rpc
    async with limiter.write_lock("warmup"):
        pending = asyncio.create_task(
            signer._resolve_chat_peer(chat, raise_on_error=True)
        )
        await asyncio.sleep(0)
        rpc.assert_not_called()
    with pytest.raises(FloodWaitActiveError):
        await pending
    assert limiter.remaining_cooldown("warmup") > 0
    with pytest.raises(FloodWaitActiveError):
        await signer._resolve_chat_peer(chat, raise_on_error=True)
    rpc.assert_awaited_once()
    assert not managed_rpc_active()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_signer_callback_does_not_repeat_after_submission(monkeypatch, error):
    _bindable(monkeypatch)
    monkeypatch.setenv("TG_SIGNER_CALLBACK_MAX_RETRIES", "3")
    client = _FakeClient()
    client.request_callback_answer = AsyncMock(side_effect=error("unconfirmed"))
    runtime = gw_runtime.get_gateway_runtime()
    signer = UserSigner.__new__(UserSigner)
    signer.app = client
    signer._gateway_spec = _spec("acc_callback_once")
    signer.log = lambda *args, **kwargs: None
    signer.context = SimpleNamespace(last_callback_unconfirmed=False)
    await runtime.ensure_binding(client, signer._gateway_spec)

    assert await signer.request_callback_answer(client, 1, 2, "cb") is None
    client.request_callback_answer.assert_awaited_once()
    assert signer.context.last_callback_unconfirmed is (error is TimeoutError)
    await runtime.shutdown()
