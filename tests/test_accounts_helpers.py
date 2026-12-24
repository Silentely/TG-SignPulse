"""accounts_helpers 纯函数测试。"""

from __future__ import annotations

import pytest

from backend.api.routes.accounts_helpers import (
    build_status_check_error_item,
    clamp_status_check_timeout,
    find_account_by_name,
    normalize_unique_account_names,
    resolve_account_rename_target,
)


def test_normalize_unique_account_names():
    assert normalize_unique_account_names([" a ", "a", "", "b", "b "]) == ["a", "b"]
    assert normalize_unique_account_names(None, fallback_names=["x", "x", "y"]) == [
        "x",
        "y",
    ]
    assert normalize_unique_account_names([]) == []


def test_clamp_status_check_timeout():
    assert clamp_status_check_timeout(0) == 1.0
    assert clamp_status_check_timeout(100) == 20.0
    assert clamp_status_check_timeout(None) == 8.0
    assert clamp_status_check_timeout("bad") == 8.0
    assert clamp_status_check_timeout(6.5) == 6.5


def test_build_status_check_error_item():
    item = build_status_check_error_item("acc", RuntimeError("boom"))
    assert item["account_name"] == "acc"
    assert item["ok"] is False
    assert item["code"] == "STATUS_CHECK_FAILED"
    assert "boom" in item["message"]


def test_resolve_account_rename_target():
    assert resolve_account_rename_target("old", None) == ("old", False)
    assert resolve_account_rename_target("old", "  ") == ("old", False)
    assert resolve_account_rename_target("old", "new") == ("new", True)


def test_find_account_by_name():
    accounts = [{"name": "Alice"}, {"name": "bob"}]
    assert find_account_by_name(accounts, "alice")["name"] == "Alice"
    assert find_account_by_name(accounts, "missing") is None


def test_qr_uri_to_data_url_empty():
    from backend.api.routes.accounts_helpers import qr_uri_to_data_url

    assert qr_uri_to_data_url("") is None
    # qrcode may or may not be installed; if present returns data url
    out = qr_uri_to_data_url("tg://login?token=abc")
    if out is not None:
        assert out.startswith("data:image/png;base64,")


def test_extract_last_bot_message_prefers_stored_field():
    """accounts 路由依赖该 helper；import * 不会带入下划线私有名。"""
    from backend.api.routes import accounts
    from backend.api.routes.accounts_schemas import _extract_last_bot_message

    assert hasattr(accounts, "_extract_last_bot_message")
    assert _extract_last_bot_message({"last_target_message": "  已签到  "}) == "已签到"
    assert (
        _extract_last_bot_message({"flow_logs": ["任务对象最后一条消息: 签到成功"]})
        == "签到成功"
    )
    assert _extract_last_bot_message({}) == ""


def test_natural_sort_key():
    from backend.utils.names import natural_sort_key

    names = ["11", "1", "9", "账号11", "账号9", "账号1"]
    sorted_names = sorted(names, key=natural_sort_key)
    assert sorted_names == ["1", "9", "11", "账号1", "账号9", "账号11"]


@pytest.mark.asyncio
async def test_safe_close_client_handles_uninitialized_client():
    from tg_signer.core.client import _safe_close_client

    class UninitializedClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = False
            self.disconnected = False
            self.stopped = False

        async def stop(self):
            self.stopped = True
            raise ConnectionError("Client is already terminated")

        async def disconnect(self):
            self.disconnected = True

    client = UninitializedClient()
    await _safe_close_client(client)
    assert client.stopped is False
    assert client.disconnected is True


@pytest.mark.asyncio
async def test_safe_close_client_handles_initialized_client():
    from tg_signer.core.client import _safe_close_client

    class InitializedClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.stopped = False

        async def stop(self):
            self.stopped = True

        async def disconnect(self):
            pass

    client = InitializedClient()
    await _safe_close_client(client)
    assert client.stopped is True


@pytest.mark.asyncio
async def test_safe_close_client_force_teardown_on_stop_timeout():
    """stop() 超时时必须强行停止 session/media_sessions 并取消后台任务，避免僵尸客户端泄漏。"""
    import asyncio
    from types import SimpleNamespace

    from tg_signer.core.client import _safe_close_client

    events = []

    class FakeSession:
        def __init__(self, name: str):
            self.name = name
            self.stop_calls = 0

        @property
        def stopped(self) -> bool:
            return self.stop_calls > 0

        async def stop(self):
            self.stop_calls += 1
            events.append(f"session_stop:{self.name}")

    class FakeStorage:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True
            events.append("storage_close")

    worker_cancelled = asyncio.Event()
    watchdog_cancelled = asyncio.Event()

    async def fake_worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            worker_cancelled.set()
            events.append("worker_cancelled")
            raise

    async def fake_watchdog():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            watchdog_cancelled.set()
            events.append("watchdog_cancelled")
            raise

    updates_queue = asyncio.Queue()
    updates_queue.put_nowait(("upd1", {}, {}))
    updates_queue.put_nowait(("upd2", {}, {}))

    worker1 = asyncio.create_task(fake_worker())
    worker2 = asyncio.create_task(fake_worker())
    watchdog = asyncio.create_task(fake_watchdog())
    await asyncio.sleep(0)

    main_session = FakeSession("main")
    media_session = FakeSession("media")
    legacy_session = FakeSession("legacy")
    storage = FakeStorage()

    class HangingInitializedClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = main_session
            self.media_sessions = {1: media_session}
            # 兼容旧版 sessions 映射，且共享同一对象时不应重复 stop
            self.sessions = {1: media_session, 2: legacy_session}
            self.updates_watchdog_event = asyncio.Event()
            self.updates_watchdog_task = watchdog
            self.dispatcher = SimpleNamespace(
                handler_worker_tasks=[worker1, worker2],
                groups={0: ["handler"]},
                locks_list=[asyncio.Lock()],
                updates_queue=updates_queue,
            )
            self.storage = storage

        async def stop(self):
            # 模拟 Dispatcher.stop() 等待积压队列超时
            await asyncio.sleep(10)

        async def disconnect(self):
            if self.is_initialized:
                raise ConnectionError("Can't disconnect an initialized client")

    client = HangingInitializedClient()
    await _safe_close_client(client, timeout=0.05)

    assert main_session.stopped is True
    assert media_session.stop_calls == 1
    assert legacy_session.stop_calls == 1
    assert client.session is None
    assert client.media_sessions == {}
    assert client.sessions == {}
    assert watchdog.done() and watchdog_cancelled.is_set()
    assert client.updates_watchdog_task is None
    assert client.updates_watchdog_event.is_set()
    assert worker1.done() and worker2.done() and worker_cancelled.is_set()
    assert client.dispatcher.handler_worker_tasks == []
    assert client.dispatcher.groups == {}
    assert client.dispatcher.locks_list == []
    assert updates_queue.empty()
    assert client.is_initialized is False
    assert client.is_connected is False
    assert storage.closed is True
    # 必须先停主会话 -> 取消 worker -> 再停子会话 -> 最后关闭存储
    assert events.index("session_stop:main") < events.index("worker_cancelled")
    assert events.index("worker_cancelled") < events.index("session_stop:media")
    assert events.index("session_stop:media") < events.index("storage_close")
    assert events.index("session_stop:legacy") < events.index("storage_close")


@pytest.mark.asyncio
async def test_safe_close_client_cancels_hanging_session_tasks():
    """若 session.stop() 自身也超时，应主动关闭底层连接并取消 ping/recv/network 任务。"""
    import asyncio

    from tg_signer.core.client import _safe_close_client

    ping_task = asyncio.create_task(asyncio.sleep(60))
    recv_task = asyncio.create_task(asyncio.sleep(60))
    network_task = asyncio.create_task(asyncio.sleep(60))
    await asyncio.sleep(0)

    class FakeConnection:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    conn = FakeConnection()

    class HangingSession:
        def __init__(self):
            self.ping_task_event = asyncio.Event()
            self.connection = conn
            self.ping_task = ping_task
            self.recv_task = recv_task
            self.network_task = network_task

        async def stop(self):
            await asyncio.sleep(10)

    class BrokenClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = HangingSession()

        async def stop(self):
            raise RuntimeError("stop boom")

    client = BrokenClient()
    await _safe_close_client(client, timeout=0.2)

    assert conn.closed is True
    assert ping_task.cancelled()
    assert recv_task.cancelled()
    assert network_task.cancelled()
    assert client.session is None
    assert client.is_initialized is False
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_safe_close_client_cleans_stopping_session_and_pending_tasks():
    """STOPPING 状态下重复 stop() 返回时仍须关闭连接并取消 pending_tasks。"""
    import asyncio

    from tg_signer.core.client import _safe_close_client

    pending_task = asyncio.create_task(asyncio.sleep(60))
    recv_task = asyncio.create_task(asyncio.sleep(60))
    await asyncio.sleep(0)

    class FakeConnection:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    connection = FakeConnection()

    class StoppingSession:
        def __init__(self):
            self.state = "STOPPING"
            self.connection = connection
            self.recv_task = recv_task
            self.pending_tasks = {pending_task}
            self.ping_task_event = asyncio.Event()

        async def stop(self):
            # Kurigram 在 STOPPING 状态下重复调用 stop() 会直接返回。
            return

    session = StoppingSession()

    class StoppingClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = session

        async def stop(self):
            raise RuntimeError("dispatcher stop failed")

    client = StoppingClient()
    await _safe_close_client(client, timeout=0.2)

    assert connection.closed is True
    assert recv_task.cancelled()
    assert pending_task.cancelled()
    assert client.session is None
    assert client.is_initialized is False
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_safe_close_client_cleans_residual_session_after_primary_stop_success():
    """主关闭路径正常返回但 session 仍处 STOPPING 时，仍须收尾残留连接与任务。"""
    import asyncio

    from tg_signer.core.client import _safe_close_client

    pending_task = asyncio.create_task(asyncio.sleep(60))
    recv_task = asyncio.create_task(asyncio.sleep(60))
    await asyncio.sleep(0)

    class FakeConnection:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    main_connection = FakeConnection()
    media_connection = FakeConnection()

    class ResidualSession:
        def __init__(self, connection):
            self.state = "STOPPING"
            self.connection = connection
            self.recv_task = recv_task
            self.pending_tasks = {pending_task}
            self.ping_task_event = asyncio.Event()

        async def stop(self):
            # STOPPING 状态下直接返回，模拟前一次 stop 未完成收尾。
            return

    main_session = ResidualSession(main_connection)
    media_session = ResidualSession(media_connection)

    class NormalStoppingClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = main_session
            self.media_sessions = {1: media_session}

        async def stop(self):
            # 模拟 Pyrogram 正常退出：清空引用并标记断开，但底层 session 仍 STOPPING。
            self.media_sessions.clear()
            self.session = None
            self.is_initialized = False
            self.is_connected = False

    client = NormalStoppingClient()
    await _safe_close_client(client, timeout=0.2)

    assert main_connection.closed is True
    assert media_connection.closed is True
    assert recv_task.cancelled()
    assert pending_task.cancelled()
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_safe_close_client_does_not_retry_disconnect_when_primary_disconnect_failed():
    """主路径已调用 disconnect() 并抛出 ConnectionError 时，兜底不得重复调用 disconnect()。"""
    from tg_signer.core.client import _safe_close_client

    class DisconnectFailingClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = False
            self.session = None
            self.disconnect_calls = 0

        async def disconnect(self):
            self.disconnect_calls += 1
            raise ConnectionError("disconnect failed")

    client = DisconnectFailingClient()
    await _safe_close_client(client, timeout=0.2)

    assert client.disconnect_calls == 1
    assert client.is_connected is True


@pytest.mark.asyncio
async def test_safe_close_client_keeps_connected_when_session_cleanup_fails():
    """session 收尾未确认成功时不得误复位 is_connected。"""
    import asyncio

    from tg_signer.core.client import _safe_close_client

    class BrokenConnection:
        async def close(self):
            raise RuntimeError("close failed")

    class BrokenSession:
        def __init__(self):
            self.connection = BrokenConnection()
            self.ping_task_event = asyncio.Event()

        async def stop(self):
            raise RuntimeError("stop failed")

    class BrokenClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = BrokenSession()

        async def stop(self):
            raise RuntimeError("dispatcher stop failed")

    client = BrokenClient()
    await _safe_close_client(client, timeout=0.2)

    assert client.session is None
    assert client.is_initialized is False
    assert client.is_connected is True


@pytest.mark.asyncio
async def test_safe_close_client_cancelled_error_tears_down_before_closing_storage():
    """外部取消 _safe_close_client() 时，必须先完成强制清理再关库并重新抛出 CancelledError。"""
    import asyncio
    from types import SimpleNamespace

    from tg_signer.core.client import _safe_close_client

    events = []
    stop_entered = asyncio.Event()

    async def fake_worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append("worker_cancelled")
            raise

    worker = asyncio.create_task(fake_worker())
    await asyncio.sleep(0)

    class FakeSession:
        async def stop(self):
            events.append("session_stop")

    class FakeStorage:
        async def close(self):
            events.append("storage_close")

    class SlowStopClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.session = FakeSession()
            self.dispatcher = SimpleNamespace(
                handler_worker_tasks=[worker],
                groups={},
                locks_list=[],
                updates_queue=asyncio.Queue(),
            )
            self.storage = FakeStorage()

        async def stop(self):
            stop_entered.set()
            await asyncio.sleep(60)

    client = SlowStopClient()
    close_task = asyncio.create_task(_safe_close_client(client, timeout=1.0))
    await stop_entered.wait()
    close_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert worker.done()
    assert client.session is None
    assert client.is_initialized is False
    assert client.is_connected is False
    assert events.index("session_stop") < events.index("storage_close")
    assert events.index("worker_cancelled") < events.index("storage_close")


@pytest.mark.asyncio
async def test_safe_close_client_does_not_hang_on_cancel_suppressing_worker():
    """即使后台任务吞掉 CancelledError，强制清理也必须在有界时间内返回并关闭 storage。"""
    import asyncio
    import time
    from types import SimpleNamespace

    from tg_signer.core.client import _safe_close_client

    release_stubborn = asyncio.Event()

    async def stubborn_worker():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # 模拟恶意/异常任务吞掉 CancelledError 继续阻塞
            await release_stubborn.wait()

    worker = asyncio.create_task(stubborn_worker())
    await asyncio.sleep(0)

    class FakeStorage:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    storage = FakeStorage()

    class StubbornWorkerClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.dispatcher = SimpleNamespace(
                handler_worker_tasks=[worker],
                groups={},
                locks_list=[],
                updates_queue=asyncio.Queue(),
            )
            self.storage = storage

        async def stop(self):
            raise TimeoutError("stop timed out")

    client = StubbornWorkerClient()
    start = time.monotonic()
    try:
        await _safe_close_client(client, timeout=0.3)
        elapsed = time.monotonic() - start
    finally:
        release_stubborn.set()
        await asyncio.gather(worker, return_exceptions=True)

    assert elapsed < 1.5
    assert storage.closed is True
    assert client.is_initialized is False
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_safe_close_client_connection_error_cleans_residual_resources():
    """ConnectionError 兜底 disconnect() 未报错或被跳过时，若有残留后台任务仍须强制清理。"""
    import asyncio
    from types import SimpleNamespace

    from tg_signer.core.client import _safe_close_client

    worker = asyncio.create_task(asyncio.sleep(60))
    await asyncio.sleep(0)

    class ResidualClient:
        def __init__(self):
            self.is_connected = False
            self.is_initialized = False
            self.dispatcher = SimpleNamespace(
                handler_worker_tasks=[worker],
                groups={},
                locks_list=[],
                updates_queue=asyncio.Queue(),
            )

        async def stop(self):
            raise ConnectionError("Client is already terminated")

        async def disconnect(self):
            pass

    client = ResidualClient()
    await _safe_close_client(client, timeout=0.2)

    assert worker.cancelled()
    assert client.dispatcher.handler_worker_tasks == []


@pytest.mark.asyncio
async def test_safe_close_client_resets_initialized_before_fallback_disconnect():
    """无底层 session 的客户端在 stop() 失败后，应先复位 is_initialized 再调用 disconnect()。"""
    from tg_signer.core.client import _safe_close_client

    class MinimalInitializedClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.disconnected = False

        async def stop(self):
            raise TimeoutError("stop timed out")

        async def disconnect(self):
            if self.is_initialized:
                raise ConnectionError("Can't disconnect an initialized client")
            self.disconnected = True
            self.is_connected = False

    client = MinimalInitializedClient()
    await _safe_close_client(client, timeout=0.05)

    assert client.is_initialized is False
    assert client.disconnected is True
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_safe_close_client_connection_error_falls_back_to_force_teardown():
    """ConnectionError 兜底 disconnect() 仍失败时，应进入强制清理而非静默泄漏。"""
    import asyncio
    from types import SimpleNamespace

    from tg_signer.core.client import _safe_close_client

    worker = asyncio.create_task(asyncio.sleep(60))
    await asyncio.sleep(0)

    class StubbornClient:
        def __init__(self):
            self.is_connected = True
            self.is_initialized = True
            self.dispatcher = SimpleNamespace(
                handler_worker_tasks=[worker],
                groups={},
                locks_list=[],
                updates_queue=asyncio.Queue(),
            )

        async def stop(self):
            raise ConnectionError("stop failed while still initialized")

        async def disconnect(self):
            if self.is_initialized:
                raise ConnectionError("Can't disconnect an initialized client")
            self.is_connected = False

    client = StubbornClient()
    await _safe_close_client(client, timeout=0.05)

    assert worker.cancelled()
    assert client.is_initialized is False
    assert client.is_connected is False
