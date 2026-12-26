"""RT-4 回归测试：check_account_status 受管探活与 on_shutdown 缓存客户端收尾。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tg_signer.core import client as client_mod


class _ManagedFakeClient:
    """模拟纳入 _CLIENT_INSTANCES 管理的 Telegram 客户端。"""

    def __init__(self, key: str, *, fail_get_me: Exception | None = None):
        self.key = key
        self.name = "probe_acc"
        self.is_connected = False
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.get_me_calls = 0
        self.fail_get_me = fail_get_me
        self.get_me_started = asyncio.Event()
        self.get_me_release = asyncio.Event()
        self.block_get_me = False

    async def connect(self) -> bool:
        self.connect_calls += 1
        self.is_connected = True
        return True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.is_connected = False

    async def stop(self) -> None:
        await self.disconnect()

    async def get_me(self):
        self.get_me_calls += 1
        self.get_me_started.set()
        if self.block_get_me:
            await self.get_me_release.wait()
        if self.fail_get_me is not None:
            raise self.fail_get_me
        return SimpleNamespace(id=123456)


def _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_client):
    from backend.services.telegram.runtime import TelegramService

    svc = TelegramService()
    svc.session_dir = tmp_path

    monkeypatch.setattr(svc, "account_exists", lambda _name: True)
    monkeypatch.setattr(
        "backend.services.telegram.accounts.get_session_mode", lambda: "file"
    )
    monkeypatch.setattr(
        "backend.services.telegram.accounts._resolve_proxy_and_device_kwargs",
        lambda _name: (None, {}),
    )
    monkeypatch.setattr(
        svc,
        "verify_account_proxy",
        lambda _name, _proxy: asyncio.sleep(0),
    )
    monkeypatch.setattr(
        "backend.services.telegram.accounts.set_account_status",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.resolve_account_credentials",
        lambda _name: SimpleNamespace(api_id=12345, api_hash="fakehash"),
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.ensure_session_credentials_match",
        lambda *a, **kw: None,
    )

    def _fake_get_client(*args, **kwargs):
        client_mod._CLIENT_INSTANCES[fake_client.key] = fake_client
        return fake_client

    monkeypatch.setattr("tg_signer.core.get_client", _fake_get_client)
    return svc


@pytest.fixture(autouse=True)
def _clean_client_registries():
    """确保测试前后清理缓存客户端与待回收集合。"""
    yield
    for k in list(client_mod._CLIENT_INSTANCES.keys()):
        if "rt4_probe" in k or "rt4_shutdown" in k:
            client_mod.invalidate_cached_client(k)
    for k in list(client_mod._PENDING_CLIENT_RETIRES.keys()):
        if "rt4_probe" in k or "rt4_shutdown" in k:
            client_mod._PENDING_CLIENT_RETIRES.pop(k, None)


@pytest.mark.asyncio
async def test_check_account_status_leaves_no_orphan_connected_client(
    monkeypatch, tmp_path
):
    """独立探活成功、失败与取消后，均不得留下 refs=0 且 is_connected=True 的孤儿缓存实例。"""
    key = str((tmp_path / "rt4_probe_ok").resolve())
    fake_client = _ManagedFakeClient(key)
    svc = _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_client)

    # 1. 成功探活
    res = await svc.check_account_status("rt4_probe_ok", timeout_seconds=2.0)
    assert res["ok"] is True
    assert fake_client.is_connected is False
    assert key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(key, 0) == 0

    # 2. 失败探活（get_me 抛错）
    fake_err_client = _ManagedFakeClient(
        key, fail_get_me=ConnectionError("transient drop")
    )
    svc = _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_err_client)
    res_err = await svc.check_account_status("rt4_probe_ok", timeout_seconds=2.0)
    assert res_err["ok"] is False
    assert fake_err_client.is_connected is False
    assert key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(key, 0) == 0

    # 3. 取消探活
    fake_cancel_client = _ManagedFakeClient(key)
    fake_cancel_client.block_get_me = True
    svc = _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_cancel_client)
    task = asyncio.create_task(
        svc.check_account_status("rt4_probe_ok", timeout_seconds=5.0)
    )
    await asyncio.wait_for(fake_cancel_client.get_me_started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake_cancel_client.is_connected is False
    assert key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(key, 0) == 0


@pytest.mark.asyncio
async def test_check_account_status_preserves_shared_connected_client_when_refs_positive(
    monkeypatch, tmp_path
):
    """若已有其它协程持有共享客户端引用（refs > 0），探活结束后不得关闭该连接。"""
    key = str((tmp_path / "rt4_probe_shared").resolve())
    fake_client = _ManagedFakeClient(key)
    fake_client.is_connected = True
    client_mod._CLIENT_INSTANCES[key] = fake_client
    client_mod._CLIENT_REFS[key] = 1  # 模拟其它协程（如监听或任务）正持有引用

    svc = _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_client)
    res = await svc.check_account_status("rt4_probe_shared", timeout_seconds=2.0)

    assert res["ok"] is True
    assert fake_client.is_connected is True
    assert fake_client.disconnect_calls == 0
    assert client_mod._CLIENT_INSTANCES.get(key) is fake_client
    assert client_mod._CLIENT_REFS.get(key) == 1


@pytest.mark.asyncio
async def test_concurrent_probes_do_not_leave_orphan_clients(monkeypatch, tmp_path):
    """重复与并发探活结束后 refs 与 _CLIENT_INSTANCES 一致，无孤儿连接。"""
    key = str((tmp_path / "rt4_probe_concurrent").resolve())
    fake_client = _ManagedFakeClient(key)
    svc = _setup_telegram_service_for_probe(monkeypatch, tmp_path, fake_client)

    results = await asyncio.gather(
        svc.check_account_status("rt4_probe_concurrent", timeout_seconds=2.0),
        svc.check_account_status("rt4_probe_concurrent", timeout_seconds=2.0),
        svc.check_account_status("rt4_probe_concurrent", timeout_seconds=2.0),
    )

    assert all(r["ok"] is True for r in results)
    assert fake_client.is_connected is False
    assert key not in client_mod._CLIENT_INSTANCES
    assert client_mod._CLIENT_REFS.get(key, 0) == 0


@pytest.mark.asyncio
async def test_on_shutdown_closes_cached_clients_and_drains_pending_retires(
    monkeypatch, tmp_path
):
    """on_shutdown 后应无残留 connected 缓存客户端，且 pending retire 已排空。"""
    import backend.main as main_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod
    import backend.services.chatops_bot as chatops_mod
    import backend.services.keyword_monitor as km_mod
    import backend.services.push_notifications as push_mod
    import backend.services.sign_tasks as sign_tasks_mod
    import tg_signer.core.plugin_host as plugin_host_mod

    key_cached = str((tmp_path / "rt4_shutdown_cached").resolve())
    key_retire = str((tmp_path / "rt4_shutdown_retire").resolve())

    cached_client = _ManagedFakeClient(key_cached)
    cached_client.is_connected = True
    client_mod._CLIENT_INSTANCES[key_cached] = cached_client

    retire_done = False

    class _SlowRetireClient(_ManagedFakeClient):
        async def disconnect(self) -> None:
            nonlocal retire_done
            await asyncio.sleep(0.05)
            await super().disconnect()
            retire_done = True

    retiring_client = _SlowRetireClient(key_retire)
    retiring_client.is_connected = True
    client_mod._schedule_client_retire(retiring_client, key_retire)
    assert key_retire in client_mod._PENDING_CLIENT_RETIRES

    # 隔离 on_shutdown 的其它服务依赖
    fake_sign_svc = MagicMock()
    fake_sign_svc.begin_shutdown = MagicMock()

    async def _noop_async(*args, **kwargs):
        return None

    fake_sign_svc.drain_background_runs = _noop_async
    fake_km = MagicMock(stop=_noop_async)
    fake_co = MagicMock(stop=_noop_async)

    monkeypatch.setattr(sign_tasks_mod, "get_sign_task_service", lambda: fake_sign_svc)
    monkeypatch.setattr(km_mod, "get_keyword_monitor_service", lambda: fake_km)
    monkeypatch.setattr(chatops_mod, "get_chatops_worker", lambda: fake_co)
    monkeypatch.setattr(push_mod, "close_shared_http_client", _noop_async)
    monkeypatch.setattr(plugin_host_mod, "cleanup_all_worker_processes", lambda: 0)
    monkeypatch.setattr(sched_mod, "scheduler", None)
    monkeypatch.setattr(lock_mod, "release_scheduler_lock", lambda: None)

    await main_mod.on_shutdown()

    assert cached_client.is_connected is False
    assert key_cached not in client_mod._CLIENT_INSTANCES
    assert retire_done is True
    assert retiring_client.is_connected is False
    assert key_retire not in client_mod._PENDING_CLIENT_RETIRES
    assert client_mod.count_connected_clients() == 0

    # close_cached_clients 幂等且并发安全
    await asyncio.gather(
        client_mod.close_cached_clients(),
        client_mod.close_cached_clients(),
    )
    assert client_mod.count_connected_clients() == 0
