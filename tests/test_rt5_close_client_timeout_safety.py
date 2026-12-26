"""RT-5 回归测试：close_client_by_name 超时安全（不强杀在途连接）与有界 DB-locked 退避。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tg_signer.core import client as client_mod


class _StubCachedClient:
    def __init__(self, key: str, name: str = "rt5_acc"):
        self.key = key
        self.name = name
        self.is_connected = False
        self.is_initialized = False
        self.in_memory = False
        self.session_string = None
        self.close_calls = 0
        self.connect_calls = 0

    async def connect(self) -> bool:
        self.connect_calls += 1
        self.is_connected = True
        return True

    async def disconnect(self) -> None:
        self.close_calls += 1
        self.is_connected = False

    async def stop(self) -> None:
        await self.disconnect()


@pytest.fixture(autouse=True)
def _clean_rt5_state():
    yield
    for k in list(client_mod._CLIENT_INSTANCES.keys()):
        if "rt5_" in k:
            client_mod.invalidate_cached_client(k)
    for k in list(client_mod._PENDING_DEFERRED_CLOSES.keys()):
        if "rt5_" in k:
            t = client_mod._PENDING_DEFERRED_CLOSES.pop(k, None)
            if t is not None and not t.done():
                t.cancel()
    for k in list(client_mod._PENDING_CLIENT_RETIRES.keys()):
        if "rt5_" in k:
            client_mod._PENDING_CLIENT_RETIRES.pop(k, None)


@pytest.mark.asyncio
async def test_non_strict_close_timeout_preserves_inflight_and_converges_after_unlock(
    tmp_path,
):
    """持锁超时时：non-strict close 不得关闭/移出缓存实例，锁释放后延迟关闭收敛并清理缓存。"""
    name = "rt5_lock_hold"
    base_key = str((tmp_path / name).resolve())
    key = f"{base_key}::cred=test"

    stub = _StubCachedClient(key, name=name)
    stub.is_connected = True
    client_mod._CLIENT_INSTANCES[key] = stub
    client_mod._CLIENT_REFS[key] = 0

    lock = client_mod.get_client_lock(key)
    await lock.acquire()
    try:
        # 持锁状态下调用非 strict close（短超时）
        await client_mod.close_client_by_name(
            name, workdir=tmp_path, strict=False, lock_timeout=0.05
        )

        # 超时后：在途实例仍保留在 _CLIENT_INSTANCES 中且未被强制关闭
        assert client_mod._CLIENT_INSTANCES.get(key) is stub
        assert stub.is_connected is True
        assert stub.close_calls == 0
        assert key in client_mod._PENDING_DEFERRED_CLOSES
        deferred_task = client_mod._PENDING_DEFERRED_CLOSES[key]
        assert not deferred_task.done()

        # 重复调用非 strict close 必须幂等（复用同一延迟关闭任务）
        await client_mod.close_client_by_name(
            name, workdir=tmp_path, strict=False, lock_timeout=0.02
        )
        assert client_mod._PENDING_DEFERRED_CLOSES.get(key) is deferred_task
    finally:
        lock.release()

    # 锁释放后，延迟关闭收敛：客户端被关闭且缓存清理干净
    drained = await client_mod.drain_pending_client_retires(timeout=2.0)
    assert drained >= 1
    assert stub.is_connected is False
    assert stub.close_calls == 1
    assert key not in client_mod._CLIENT_INSTANCES
    assert key not in client_mod._CLIENT_REFS
    assert key not in client_mod._PENDING_DEFERRED_CLOSES


@pytest.mark.asyncio
async def test_strict_close_timeout_still_raises(tmp_path):
    """strict=True 等锁超时保持抛出 asyncio.TimeoutError，且不破坏缓存现状。"""
    name = "rt5_strict"
    base_key = str((tmp_path / name).resolve())
    key = f"{base_key}::cred=test"

    stub = _StubCachedClient(key, name=name)
    stub.is_connected = True
    client_mod._CLIENT_INSTANCES[key] = stub
    client_mod._CLIENT_REFS[key] = 1

    lock = client_mod.get_client_lock(key)
    await lock.acquire()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await client_mod.close_client_by_name(
                name, workdir=tmp_path, strict=True, lock_timeout=0.03
            )
        assert client_mod._CLIENT_INSTANCES.get(key) is stub
        assert client_mod._CLIENT_REFS.get(key) == 1
        assert stub.is_connected is True
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_inflight_aenter_not_interrupted_and_single_live_client_invariant(
    monkeypatch, tmp_path
):
    """构造在途 __aenter__（慢 connect）+ 并发 close_client_by_name(strict=False) + get_client：
    - 在途客户端不被半途关闭或移出；
    - get_client 期间复用同一实例，绝不创建第二个 live Client；
    - 退出 __aexit__ 后缓存与引用计数完全收敛。"""
    name = "rt5_inflight_enter"
    connect_started = asyncio.Event()
    allow_connect = asyncio.Event()

    client = client_mod.get_client(
        name=name,
        workdir=tmp_path,
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
    )
    key = client.key

    async def _slow_connect(*args, **kwargs):
        connect_started.set()
        await allow_connect.wait()
        client.is_connected = True
        return True

    async def _fake_get_me():
        return SimpleNamespace(id=999)

    async def _fake_invoke(*args, **kwargs):
        return None

    async def _fake_initialize():
        client.is_initialized = True

    async def _fake_stop(*args, **kwargs):
        client.is_connected = False

    monkeypatch.setattr(client, "connect", _slow_connect)
    monkeypatch.setattr(client, "get_me", _fake_get_me)
    monkeypatch.setattr(client, "invoke", _fake_invoke)
    monkeypatch.setattr(client, "initialize", _fake_initialize)
    monkeypatch.setattr(client, "stop", _fake_stop)
    monkeypatch.setattr(client, "storage", SimpleNamespace())

    entered = asyncio.Event()
    allow_exit = asyncio.Event()

    async def _use_client():
        async with client as active:
            assert active is client
            assert client.is_connected is True
            assert client_mod._CLIENT_REFS.get(key) == 1
            entered.set()
            await allow_exit.wait()

    user_task = asyncio.create_task(_use_client())
    await asyncio.wait_for(connect_started.wait(), timeout=2.0)

    # 在途 __aenter__ 期间触发并发非 strict close（均应超时并转延迟关闭，不强杀）
    await asyncio.gather(
        client_mod.close_client_by_name(
            name, workdir=tmp_path, strict=False, lock_timeout=0.05
        ),
        client_mod.close_client_by_name(
            name, workdir=tmp_path, strict=False, lock_timeout=0.05
        ),
    )

    # 缓存中仍只有同一个实例，get_client 返回同一实例（不创建第二个 live Client）
    assert client_mod._CLIENT_INSTANCES.get(key) is client
    same_client = client_mod.get_client(
        name=name,
        workdir=tmp_path,
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
    )
    assert same_client is client

    # 放行 __aenter__，在途协程正常进入且未被中断
    allow_connect.set()
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert client.is_connected is True
    assert client_mod._CLIENT_REFS.get(key) == 1

    # 延迟关闭任务拿到锁看到 refs > 0 应安全退出，不打断活跃持有者
    await client_mod.drain_pending_client_retires(timeout=2.0)
    assert client.is_connected is True
    assert client_mod._CLIENT_REFS.get(key) == 1

    # 持有者退出 __aexit__ 后，连接关闭且缓存彻底清理
    allow_exit.set()
    await asyncio.wait_for(user_task, timeout=2.0)
    assert client.is_connected is False
    assert key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(key, 0) == 0


@pytest.mark.asyncio
async def test_aenter_db_locked_retry_backoff_is_bounded_and_configurable(
    monkeypatch, tmp_path
):
    """__aenter__ 遇到 database is locked 时的退避窗口有界且可通过环境变量配置。"""
    monkeypatch.setenv("TG_CLIENT_DB_LOCK_MAX_RETRIES", "4")
    monkeypatch.setenv("TG_CLIENT_DB_LOCK_BASE_DELAY_SECONDS", "1.0")
    monkeypatch.setenv("TG_CLIENT_DB_LOCK_STEP_DELAY_SECONDS", "2.0")
    monkeypatch.setenv("TG_CLIENT_DB_LOCK_MAX_WAIT_SECONDS", "2.0")
    monkeypatch.setenv("TG_CLIENT_DB_LOCK_TOTAL_BUDGET_SECONDS", "3.0")

    client = client_mod.get_client(
        name="rt5_db_lock_budget",
        workdir=tmp_path,
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
    )

    attempts = 0
    sleeps: list[float] = []

    async def _always_locked(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("sqlite3.OperationalError: database is locked")

    async def _record_sleep(seconds: float):
        sleeps.append(seconds)

    monkeypatch.setattr(client, "connect", _always_locked)
    monkeypatch.setattr(client_mod.asyncio, "sleep", _record_sleep)

    with pytest.raises(RuntimeError, match="database is locked"):
        async with client:
            pass

    assert attempts >= 2
    assert len(sleeps) >= 1
    assert all(s <= 2.0 for s in sleeps)
    assert sum(sleeps) <= 3.0 + 1e-6
    assert client.key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(client.key, 0) == 0
