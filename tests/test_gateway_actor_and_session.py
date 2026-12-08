from __future__ import annotations

import asyncio

import pytest

from tg_signer.core.gateway import (
    AccountClientSpec,
    AccountRateBudget,
    ActorReentrancyError,
    ConnectionState,
    FloodWaitActiveError,
    RateLimitManager,
    TelegramGateway,
)


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeClient:
    def __init__(
        self, spec: AccountClientSpec, *, fail_connect: Exception | None = None
    ):
        self.spec = spec
        self.is_connected = False
        self.closed = False
        self.fail_connect = fail_connect
        self.connect_calls = 0

    async def connect(self) -> bool:
        self.connect_calls += 1
        if self.fail_connect is not None:
            raise self.fail_connect
        self.is_connected = True
        return True

    async def get_chat(self, ref):
        return {"account": self.spec.account_name, "chat": ref}


@pytest.mark.asyncio
async def test_actor_serializes_writes_allows_bounded_reads_and_prevents_self_deadlock(
    tmp_path,
):
    clients: list[_FakeClient] = []

    def factory(spec: AccountClientSpec):
        c = _FakeClient(spec)
        clients.append(c)
        return c

    async def closer(client: _FakeClient):
        client.closed = True
        client.is_connected = False

    limiter = RateLimitManager(default_budget=AccountRateBudget(max_concurrent_reads=2))
    gw = TelegramGateway(
        rate_limiter=limiter,
        client_factory=factory,
        client_closer=closer,
    )
    spec = AccountClientSpec(account_name="acc_conc", workdir=tmp_path, in_memory=True)

    # 1. Concurrent writes must be strictly serialized (max_in_flight == 1)
    write_in_flight = 0
    max_write_in_flight = 0

    async def write_op(_client):
        nonlocal write_in_flight, max_write_in_flight
        write_in_flight += 1
        max_write_in_flight = max(max_write_in_flight, write_in_flight)
        await asyncio.sleep(0.02)
        write_in_flight -= 1
        return "w"

    res_w = await asyncio.gather(*(gw.execute_write(spec, write_op) for _ in range(4)))
    assert res_w == ["w"] * 4
    assert max_write_in_flight == 1

    # 2. Concurrent reads run with bounded concurrency (2 <= max_concurrent_reads)
    read_in_flight = 0
    max_read_in_flight = 0

    async def read_op(_client):
        nonlocal read_in_flight, max_read_in_flight
        read_in_flight += 1
        max_read_in_flight = max(max_read_in_flight, read_in_flight)
        await asyncio.sleep(0.03)
        read_in_flight -= 1
        return "r"

    res_r = await asyncio.gather(*(gw.execute_read(spec, read_op) for _ in range(4)))
    assert res_r == ["r"] * 4
    assert max_read_in_flight == 2

    # 3. Reentrant write from the same coroutine raises ActorReentrancyError instead of deadlocking
    async def reentrant_write(_client):
        return await gw.execute_write(spec, write_op)

    with pytest.raises(ActorReentrancyError):
        await gw.execute_write(spec, reentrant_write)

    await gw.shutdown()
    assert all(c.closed for c in clients)


@pytest.mark.asyncio
async def test_session_lifecycle_config_change_relogin_invalid_idle_reap_and_mode_isolation(
    tmp_path,
):
    clock = _FakeClock()
    created: list[_FakeClient] = []

    def factory(spec: AccountClientSpec):
        c = _FakeClient(spec)
        created.append(c)
        return c

    async def closer(client: _FakeClient):
        client.closed = True
        client.is_connected = False

    gw = TelegramGateway(client_factory=factory, client_closer=closer, clock=clock)

    # Separate file (monitor) and memory (execution) modes coexist without clobbering
    file_spec = AccountClientSpec(
        account_name="acc1", workdir=tmp_path, in_memory=False, api_id=1, api_hash="h1"
    )
    mem_spec = AccountClientSpec(
        account_name="acc1", workdir=tmp_path, in_memory=True, api_id=1, api_hash="h1"
    )
    file_actor = await gw.get_actor(file_spec)
    mem_actor = await gw.get_actor(mem_spec)
    assert file_actor.actor_key == "acc1::file"
    assert mem_actor.actor_key == "acc1::memory"
    assert file_actor is not mem_actor

    # Peer resolution via gateway caches through read path
    peer = await gw.resolve_peer(mem_spec, "@checkin_bot")
    assert peer == {"account": "acc1", "chat": "@checkin_bot"}
    assert mem_actor.connection_state == ConnectionState.CONNECTED

    # Config change (proxy/device/credentials) automatically closes old actor & rebuilds
    mem_spec_v2 = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=True,
        api_id=1,
        api_hash="h2",
    )
    mem_actor_v2 = await gw.get_actor(mem_spec_v2)
    assert mem_actor_v2 is not mem_actor
    assert mem_actor.connection_state == ConnectionState.CLOSED

    # Session invalidation blocks further calls until relogin
    async def auth_fail(_client):
        raise RuntimeError("AUTH_KEY_UNREGISTERED")

    with pytest.raises(RuntimeError, match="AUTH_KEY_UNREGISTERED"):
        await gw.execute_write(mem_spec_v2, auth_fail)
    assert mem_actor_v2.connection_state == ConnectionState.SESSION_INVALID

    with pytest.raises(ConnectionError, match="session is invalid"):
        await gw.execute_read(mem_spec_v2, lambda _c: asyncio.sleep(0))

    # Relogin clears invalid state and connects cleanly
    relogged = await gw.sessions.relogin_account(mem_spec_v2)
    assert relogged.connection_state == ConnectionState.CONNECTED

    # Reconnect replaces underlying client cleanly
    prev_client = created[-1]
    await relogged.reconnect()
    assert prev_client.closed is True
    assert relogged.connection_state == ConnectionState.CONNECTED

    # Active lease prevents idle reaping; releasing allows reaping after TTL
    await gw.acquire_lease(mem_spec_v2, "run_1")
    clock.advance(400.0)
    assert "acc1::memory" not in await gw.reap_idle(idle_ttl_seconds=300.0)

    await gw.release_lease(mem_spec_v2, "run_1")
    clock.advance(301.0)
    reaped = await gw.reap_idle(idle_ttl_seconds=300.0)
    assert "acc1::memory" in reaped
    assert gw.health_snapshot() == []

    # Account invalidation cleans up peers and actors
    await gw.get_actor(file_spec)
    assert await gw.invalidate_account("acc1") == 1


@pytest.mark.asyncio
async def test_actor_subscriptions_and_connect_error_state_transitions(tmp_path):
    clock = _FakeClock()

    # 1. Subscriptions prevent idle reaping
    gw = TelegramGateway(
        client_factory=lambda s: _FakeClient(s),
        client_closer=lambda _c: asyncio.sleep(0),
        clock=clock,
    )
    spec = AccountClientSpec(account_name="acc_sub", workdir=tmp_path, in_memory=False)
    actor = await gw.get_actor(spec)
    actor.register_subscription("sub_1")
    assert actor.subscription_count == 1
    assert actor.active_lease_count == 0
    clock.advance(500.0)
    assert await gw.reap_idle(idle_ttl_seconds=60.0) == []

    actor.unregister_subscription("sub_1")
    assert actor.subscription_count == 0
    clock.advance(61.0)
    assert await gw.reap_idle(idle_ttl_seconds=60.0) == ["acc_sub::file"]

    # 2. mark_session_invalid and read-path AUTH_KEY_UNREGISTERED transition
    actor2 = await gw.get_actor(spec)
    assert await gw.sessions.mark_session_invalid("acc_sub", "revoked") == 1
    assert actor2.connection_state == ConnectionState.SESSION_INVALID
    await gw.invalidate_account("acc_sub")

    # 3. Connect failure transitions to DISCONNECTED vs SESSION_INVALID
    gw_fail = TelegramGateway(
        client_factory=lambda s: _FakeClient(
            s, fail_connect=RuntimeError("AUTH_KEY_INVALID")
        ),
        client_closer=lambda _c: asyncio.sleep(0),
    )
    with pytest.raises(RuntimeError, match="AUTH_KEY_INVALID"):
        await gw_fail.execute_read(spec, lambda _c: asyncio.sleep(0))
    assert (
        gw_fail.health_snapshot()[0].connection_state == ConnectionState.SESSION_INVALID
    )
    await gw_fail.shutdown()


@pytest.mark.asyncio
async def test_socket_reset_after_write_does_not_replay_during_account_reconnect(
    tmp_path,
):
    clients = []
    accepted_writes = []

    def create_client(spec):
        client = _FakeClient(spec)
        clients.append(client)
        return client

    async def close_client(client):
        client.closed = True
        client.is_connected = False

    async def write_then_disconnect(client):
        accepted_writes.append(client)
        client.is_connected = False
        raise ConnectionResetError("socket closed before response")

    gateway = TelegramGateway(client_factory=create_client, client_closer=close_client)
    spec = AccountClientSpec(account_name="reconnecting", workdir=tmp_path)
    try:
        with pytest.raises(ConnectionResetError, match="before response"):
            await gateway.execute_write(spec, write_then_disconnect)
        assert accepted_writes == clients
        assert len(clients) == 1

        actor = await gateway.get_actor(spec)
        await actor.reconnect()
        assert actor.connection_state == ConnectionState.CONNECTED
        assert clients[0].closed is True
        assert len(clients) == 2

        async def read(client):
            assert client is clients[1]
            return await client.get_chat("@checkin_bot")

        assert await gateway.execute_read(spec, read) == {
            "account": "reconnecting",
            "chat": "@checkin_bot",
        }
        assert accepted_writes == [clients[0]]
    finally:
        await gateway.shutdown()
    assert all(client.closed for client in clients)


@pytest.mark.asyncio
async def test_long_flood_wait_on_actor_a_leaves_actor_b_unblocked(tmp_path):
    class _Flood(Exception):
        def __init__(self, sec: float):
            super().__init__(f"FLOOD_WAIT_{sec}")
            self.value = sec

    gw = TelegramGateway(
        client_factory=lambda s: _FakeClient(s),
        client_closer=lambda _c: asyncio.sleep(0),
    )
    spec_a = AccountClientSpec(account_name="acc_a", workdir=tmp_path, in_memory=True)
    spec_b = AccountClientSpec(account_name="acc_b", workdir=tmp_path, in_memory=True)

    async def hit_flood(_c):
        raise _Flood(120)

    with pytest.raises(FloodWaitActiveError):
        await gw.execute_write(spec_a, hit_flood)

    async def ok_b(_c):
        return "b_done"

    assert await gw.execute_write(spec_b, ok_b) == "b_done"
    health = {h.account_name: h for h in gw.health_snapshot()}
    assert health["acc_a"].remaining_cooldown_seconds > 0
    assert health["acc_b"].remaining_cooldown_seconds == 0
    await gw.shutdown()
