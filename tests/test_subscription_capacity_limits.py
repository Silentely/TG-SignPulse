"""RT-7 回归测试：SSE / EventBus / TaskLogBroadcaster 订阅上限、明确拒绝与诊断快照。"""

from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from backend.core.auth import get_current_user
from backend.main import app
from backend.services.sign_history_events import (
    HistorySubscriberCapacityError,
    delivery_snapshot,
    reset_for_tests,
    subscribe,
    subscriber_count,
    unsubscribe,
)
from backend.services.stream_tickets import (
    PURPOSE_SIGN_HISTORY_SSE,
    PURPOSE_TASK_RUN_WS,
    get_stream_ticket_store,
)
from backend.services.task_log_broadcaster import (
    StreamKey,
    StreamSubscriberCapacityError,
    TaskLogBroadcaster,
    set_task_log_broadcaster,
)
from tg_signer.runtime.events import (
    ModularEventBus,
    SubscriptionCapacityError,
    reset_event_bus,
)


@pytest.fixture(autouse=True)
def _clean_registries():
    reset_for_tests()
    reset_event_bus()
    yield
    reset_for_tests()
    reset_event_bus()
    set_task_log_broadcaster(None)


@pytest.mark.asyncio
async def test_sign_history_events_capacity_limit_and_snapshot(monkeypatch):
    monkeypatch.setenv("SIGN_HISTORY_MAX_SUBSCRIBERS", "2")
    q1 = subscribe()
    q2 = subscribe()
    assert subscriber_count() == 2

    snap = delivery_snapshot()
    assert snap["subscribers"] == 2
    assert snap["max_subscribers"] == 2

    with pytest.raises(HistorySubscriberCapacityError, match="history sub capacity"):
        subscribe()
    assert subscriber_count() == 2

    unsubscribe(q1)
    assert subscriber_count() == 1
    q3 = subscribe()
    assert subscriber_count() == 2
    unsubscribe(q2)
    unsubscribe(q3)
    assert subscriber_count() == 0


def test_sign_history_sse_endpoint_returns_503_when_capacity_full(client, monkeypatch):
    monkeypatch.setenv("SIGN_HISTORY_MAX_SUBSCRIBERS", "1")
    q1 = subscribe()
    try:
        ticket = get_stream_ticket_store().issue(
            user_id=1, username="admin", purpose=PURPOSE_SIGN_HISTORY_SSE
        )
        resp = client.get(f"/api/events/sign-history?ticket={ticket}")
        assert resp.status_code == 503
        assert subscriber_count() == 1
    finally:
        unsubscribe(q1)


@pytest.mark.asyncio
async def test_modular_event_bus_global_and_per_account_limits():
    bus = ModularEventBus(max_subscriptions=3, max_subscriptions_per_account=2)
    s1 = bus.subscribe(account_id="acc1", name="a1-1")
    s2 = bus.subscribe_handler(lambda _ev: None, account_id="acc1", name="a1-2")

    metrics = bus.metrics()
    assert metrics.active_subscriptions == 2
    assert metrics.max_subscriptions == 3
    assert metrics.max_subscriptions_per_account == 2

    # 单账号超限
    with pytest.raises(SubscriptionCapacityError, match="per-account"):
        bus.subscribe(account_id="acc1", name="a1-3")
    assert bus.metrics().active_subscriptions == 2

    # 其他账号可占满全局上限
    s3 = bus.subscribe(account_id="acc2", name="a2-1")
    assert bus.metrics().active_subscriptions == 3

    # 全局超限（含 subscribe_handler 也不应创建多余 worker）
    with pytest.raises(SubscriptionCapacityError, match="capacity exceeded"):
        bus.subscribe_handler(lambda _ev: None, account_id="acc3", name="a3-1")
    assert bus.metrics().active_subscriptions == 3
    assert len(bus._pending_worker_tasks) == 1

    await s1.aclose()
    await s2.aclose()
    await s3.aclose()
    await bus.close()
    assert bus.metrics().active_subscriptions == 0
    assert len(bus._pending_worker_tasks) == 0


@pytest.mark.asyncio
async def test_task_log_broadcaster_per_stream_and_global_limits():
    broadcaster = TaskLogBroadcaster(
        max_subscribers_per_stream=2,
        max_total_subscribers=3,
    )
    k1 = StreamKey(account_name="acc1", task_name="t1", run_id="r1")
    k2 = StreamKey(account_name="acc1", task_name="t2", run_id="r2")
    k3 = StreamKey(account_name="acc1", task_name="t3", run_id="r3")

    q1 = broadcaster.subscribe(k1)
    q2 = broadcaster.subscribe(k1)
    with pytest.raises(StreamSubscriberCapacityError, match="stream subscriber"):
        broadcaster.subscribe(k1)

    q3 = broadcaster.subscribe(k2)
    with pytest.raises(StreamSubscriberCapacityError, match="global subscriber"):
        broadcaster.subscribe(k3)

    snap = broadcaster.snapshot()
    assert snap["active_streams"] == 2
    assert snap["total_subscribers"] == 3
    assert snap["max_subscribers_per_stream"] == 2
    assert snap["max_total_subscribers"] == 3

    broadcaster.unsubscribe(k1, q1)
    broadcaster.unsubscribe(k1, q2)
    broadcaster.unsubscribe(k2, q3)
    assert broadcaster.snapshot()["total_subscribers"] == 0


def test_task_log_ws_closes_1008_when_capacity_exceeded(client):
    broadcaster = TaskLogBroadcaster(
        max_subscribers_per_stream=1, max_total_subscribers=1
    )
    set_task_log_broadcaster(broadcaster)
    key = StreamKey(account_name="acc1", task_name="daily", run_id="run1")
    occupied = broadcaster.subscribe(key)
    try:
        ticket = get_stream_ticket_store().issue(
            user_id=1,
            username="admin",
            purpose=PURPOSE_TASK_RUN_WS,
            resource="daily",
        )
        with client.websocket_connect(
            f"/api/sign-tasks/ws/daily?account_name=acc1&run_id=run1&ticket={ticket}"
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_json()
            assert exc_info.value.code == 1008
        assert broadcaster.snapshot()["total_subscribers"] == 1
    finally:
        broadcaster.unsubscribe(key, occupied)


def test_runtime_diagnostics_exposes_subscriber_caps(client):
    app.dependency_overrides[get_current_user] = lambda: object()
    try:
        resp = client.get("/api/ops/runtime-diagnostics")
        assert resp.status_code == 200
        events = resp.json()["events"]
        assert events["max_subscriptions"] >= 1
        assert events["max_subscriptions_per_account"] >= 1
        assert events["sign_history"]["max_subscribers"] >= 1
        assert events["task_log_broadcaster"]["max_subscribers_per_stream"] >= 1
        assert events["task_log_broadcaster"]["max_total_subscribers"] >= 1
    finally:
        app.dependency_overrides.pop(get_current_user, None)
