from __future__ import annotations

import pytest

from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec, KurigramAdapter
from tg_signer.core.gateway.peer_resolver import PeerResolver
from tg_signer.core.gateway.rate_limit import (
    AccountRateBudget,
    FloodWaitActiveError,
    RateLimitManager,
)
from tg_signer.runtime.errors import ErrorCategory


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FloodWait(Exception):
    def __init__(self, value: float) -> None:
        super().__init__(f"FLOOD_WAIT_{value}")
        self.value = value


@pytest.mark.asyncio
async def test_flood_wait_on_account_a_does_not_block_account_b():
    clock = _FakeClock()
    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)
        clock.advance(sec)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=1,
            inline_flood_wait_cap_seconds=5.0,
            base_backoff_seconds=0.1,
        ),
        clock=clock,
        sleep_fn=fake_sleep,
    )

    async def trigger_long_flood():
        raise _FloodWait(90)

    with pytest.raises(FloodWaitActiveError) as exc_info:
        await limiter.execute("acc_a", trigger_long_flood)
    assert exc_info.value.account_name == "acc_a"
    assert exc_info.value.retry_after_seconds == 90.0
    assert slept == []  # Long FloodWait must NOT sleep inline
    assert limiter.remaining_cooldown("acc_a") == pytest.approx(90.0)

    # Account B is completely unaffected
    async def acc_b_ok():
        return "b_ok"

    assert await limiter.execute("acc_b", acc_b_ok) == "b_ok"
    assert limiter.remaining_cooldown("acc_b") == 0.0

    # Account A is rejected immediately during cooldown without hitting network
    calls = 0

    async def should_not_run():
        nonlocal calls
        calls += 1
        return "x"

    with pytest.raises(FloodWaitActiveError):
        await limiter.execute("acc_a", should_not_run)
    assert calls == 0
    assert limiter.get_stats("acc_a")["rejected_cooldown"] == 1

    # After cooldown expires, account A works again
    clock.advance(91.0)
    assert limiter.remaining_cooldown("acc_a") == 0.0
    assert await limiter.execute("acc_a", acc_b_ok) == "b_ok"


@pytest.mark.asyncio
async def test_short_flood_wait_and_single_layer_transient_retry():
    clock = _FakeClock()
    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)
        clock.advance(sec)

    limiter = RateLimitManager(
        default_budget=AccountRateBudget(
            max_gateway_retries=1,
            inline_flood_wait_cap_seconds=5.0,
            base_backoff_seconds=0.25,
        ),
        clock=clock,
        sleep_fn=fake_sleep,
    )

    # Short FloodWait <= 5s sleeps full real seconds and retries once
    flood_attempts = 0

    async def short_flood_then_ok():
        nonlocal flood_attempts
        flood_attempts += 1
        if flood_attempts == 1:
            raise _FloodWait(2.5)
        return "ok_after_flood"

    assert await limiter.execute("acc_s", short_flood_then_ok) == "ok_after_flood"
    assert slept == [2.5]

    # Transient error retried once; exhausted error stamped with gateway_retried=True
    net_attempts = 0

    async def always_net_fail():
        nonlocal net_attempts
        net_attempts += 1
        raise ConnectionResetError("connection reset")

    with pytest.raises(ConnectionResetError) as net_exc:
        await limiter.execute("acc_n", always_net_fail)
    assert net_attempts == 2
    assert getattr(net_exc.value, "gateway_retried", False) is True
    assert (
        net_exc.value.error_classification.category == ErrorCategory.TRANSIENT_NETWORK
    )

    # Non-retryable permission error is NOT retried
    perm_attempts = 0

    async def perm_fail():
        nonlocal perm_attempts
        perm_attempts += 1
        raise PermissionError("CHAT_WRITE_FORBIDDEN")

    with pytest.raises(PermissionError) as perm_exc:
        await limiter.execute("acc_p", perm_fail)
    assert perm_attempts == 1
    assert perm_exc.value.non_retryable is True


@pytest.mark.asyncio
async def test_nested_gateway_does_not_reopen_exhausted_retry_budget():
    from unittest.mock import AsyncMock

    limiter = RateLimitManager(sleep_fn=AsyncMock())
    request = AsyncMock(side_effect=ConnectionResetError("connection reset"))

    async def nested():
        return await limiter.execute("acc", request)

    with pytest.raises(ConnectionResetError):
        await limiter.execute("acc", nested)
    assert request.await_count == 2


@pytest.mark.asyncio
async def test_retry_respects_cooldown_extended_by_another_request():
    from unittest.mock import AsyncMock

    clock = _FakeClock()

    async def sleep(seconds):
        limiter.record_flood_wait("acc", 90)
        clock.advance(seconds)

    limiter = RateLimitManager(clock=clock, sleep_fn=sleep)
    request = AsyncMock(side_effect=_FloodWait(2))
    with pytest.raises(FloodWaitActiveError) as caught:
        await limiter.execute("acc", request)
    assert caught.value.retry_after_seconds == 88
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_peer_resolver_ttl_eviction_and_invalidation():
    clock = _FakeClock()
    resolver = PeerResolver(ttl_seconds=60.0, max_entries_per_account=2, clock=clock)
    fetch_count = 0

    async def fetcher(ref):
        nonlocal fetch_count
        fetch_count += 1
        return {"peer": ref, "seq": fetch_count}

    p1 = await resolver.resolve("acc1", "@MyBot", fetcher)
    p2 = await resolver.resolve("acc1", "@mybot", fetcher)
    assert p1 == p2
    assert fetch_count == 1

    # Force refresh bypasses cache
    p3 = await resolver.resolve("acc1", "@mybot", fetcher, force_refresh=True)
    assert p3["seq"] == 2

    # TTL expiration re-fetches
    clock.advance(61.0)
    p4 = await resolver.resolve("acc1", "@mybot", fetcher)
    assert p4["seq"] == 3

    # Eviction at max_entries_per_account=2
    await resolver.resolve("acc1", "@bot2", fetcher)
    await resolver.resolve("acc1", "@bot3", fetcher)
    assert resolver.invalidate("acc1", "@bot2") in {0, 1}
    assert resolver.invalidate("acc1") >= 1


def test_account_client_spec_fingerprint_isolates_modes_credentials_proxy_and_device(
    tmp_path,
):
    base = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=False,
        api_id=100,
        api_hash="hash_a",
    )
    mem = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=True,
        api_id=100,
        api_hash="hash_a",
    )
    cred_changed = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=False,
        api_id=100,
        api_hash="hash_b",
    )
    proxy_changed = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=False,
        api_id=100,
        api_hash="hash_a",
        proxy={"scheme": "socks5", "hostname": "127.0.0.1", "port": 1080},
    )
    device_changed = AccountClientSpec(
        account_name="acc1",
        workdir=tmp_path,
        in_memory=False,
        api_id=100,
        api_hash="hash_a",
        device_model="Pixel 9",
    )
    fps = {
        base.config_fingerprint(),
        mem.config_fingerprint(),
        cred_changed.config_fingerprint(),
        proxy_changed.config_fingerprint(),
        device_changed.config_fingerprint(),
    }
    assert len(fps) == 5

    # no_updates 只是客户端构造选项：监听(False)与签到任务(常为 True)共享
    # 同一引用计数客户端时，不能因此反复重建 Actor。
    assert (
        AccountClientSpec(
            account_name="acc1",
            workdir=tmp_path,
            in_memory=False,
            api_id=100,
            api_hash="hash_a",
            no_updates=True,
        ).config_fingerprint()
        == base.config_fingerprint()
    )

    adapter = KurigramAdapter()
    assert adapter.is_active("nonexistent_acc", workdir=tmp_path) is False
    assert adapter.refcount("nonexistent_key") == 0


@pytest.mark.asyncio
async def test_kurigram_adapter_delegates_create_and_close_to_core_client(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock, MagicMock

    from tg_signer.core import client as core_client

    fake_get = MagicMock(return_value="fake_client")
    fake_close = AsyncMock()
    monkeypatch.setattr(core_client, "get_client", fake_get)
    monkeypatch.setattr(core_client, "close_client_by_name", fake_close)

    adapter = KurigramAdapter()
    spec = AccountClientSpec(
        account_name="acc_del",
        workdir=tmp_path,
        in_memory=True,
        no_updates=True,
    )
    assert adapter.create_client(spec) == "fake_client"
    assert fake_get.call_args.kwargs["no_updates"] is True
    await adapter.close_client("acc_del", workdir=tmp_path)
    fake_close.assert_awaited_once_with("acc_del", workdir=tmp_path)
