"""Unit, concurrency, and fault-injection tests for three-layer EventEnvelope & ModularEventBus."""

from __future__ import annotations

import asyncio
import threading

import pytest

from tg_signer.runtime.events import (
    EVENT_SCHEMA_VERSION,
    DomainEventType,
    DropPolicy,
    EventEnvelope,
    EventLayer,
    IntegrationEventType,
    ModularEventBus,
    TelegramUpdateEventType,
    create_event,
    get_event_bus,
    infer_event_layer,
    reset_event_bus,
    sanitize_event_payload,
)


def test_envelope_layers_sanitization_and_roundtrip() -> None:
    ev_tg = create_event(
        TelegramUpdateEventType.MESSAGE_RECEIVED,
        {"chat_id": 100, "text": "hello", "api_hash": "secret-hash"},
        account_id="acc1",
        source="gateway",
    )
    assert ev_tg.layer == EventLayer.TELEGRAM_UPDATE
    assert ev_tg.schema_version == EVENT_SCHEMA_VERSION
    assert ev_tg.payload["api_hash"] == "***"
    assert ev_tg.is_reliable is False

    ev_dom = create_event(
        DomainEventType.RUN_COMPLETED,
        {
            "nested": {"bot_token": "tok-123", "ok": True},
            "items": [{"session_string": "abc"}],
        },
        run_id="run_1",
        task_id="task_1",
        account_id="acc1",
        idempotency_key="idem_run_1",
    )
    assert ev_dom.layer == EventLayer.DOMAIN
    assert ev_dom.correlation_id == "run_1"
    assert ev_dom.dedup_key == "idem_run_1"
    assert ev_dom.is_reliable is True
    assert ev_dom.payload["nested"]["bot_token"] == "***"
    assert ev_dom.payload["items"][0]["session_string"] == "***"

    as_dict = ev_dom.to_dict()
    restored = EventEnvelope.from_dict(as_dict)
    assert restored == ev_dom

    ev_int = create_event(
        IntegrationEventType.NOTIFICATION_REQUESTED,
        {"channel": "telegram"},
        correlation_id="corr_9",
    )
    assert ev_int.layer == EventLayer.INTEGRATION
    assert ev_int.is_reliable is True
    assert infer_event_layer("telegram.custom") == EventLayer.TELEGRAM_UPDATE
    assert infer_event_layer("integration.custom") == EventLayer.INTEGRATION
    assert infer_event_layer("domain.custom") == EventLayer.DOMAIN

    # Deep nesting guard
    deep: dict = {"a": 1}
    for _ in range(10):
        deep = {"next": deep}
    sanitized = sanitize_event_payload(deep)
    assert "[TRUNCATED]" in str(sanitized)


@pytest.mark.asyncio
async def test_filtering_wildcards_dedup_and_ttl() -> None:
    now = [100.0]
    bus = ModularEventBus(
        dedup_max_size=4, dedup_ttl_seconds=10.0, clock=lambda: now[0]
    )

    sub_domain = bus.subscribe(["domain.*"], name="domain_all")
    sub_acc = bus.subscribe(
        layers=[EventLayer.INTEGRATION], account_id="acc1", name="int_acc1"
    )
    sub_pred = bus.subscribe(
        predicate=lambda e: e.payload.get("important") is True,
        name="important_only",
    )

    ev1 = create_event(
        DomainEventType.TASK_CREATED,
        {"important": True},
        account_id="acc1",
        idempotency_key="k1",
    )
    assert await bus.publish(ev1) is True
    # Duplicate within TTL is suppressed
    assert await bus.publish(ev1) is False

    ev2 = create_event(
        IntegrationEventType.SSE_EVENT_PUBLISHED,
        {"important": False},
        account_id="acc1",
        idempotency_key="k2",
    )
    assert await bus.publish(ev2) is True

    ev3 = create_event(
        IntegrationEventType.SSE_EVENT_PUBLISHED,
        {"important": False},
        account_id="acc2",
        idempotency_key="k3",
    )
    assert await bus.publish(ev3) is True

    assert (await sub_domain.get(timeout=1.0)).event_id == ev1.event_id
    assert (await sub_acc.get(timeout=1.0)).event_id == ev2.event_id
    assert (await sub_pred.get(timeout=1.0)).event_id == ev1.event_id

    # Advance past dedup TTL -> same key accepted again
    now[0] += 15.0
    assert await bus.publish(ev1) is True
    assert (await sub_domain.get(timeout=1.0)).event_id == ev1.event_id

    m = bus.metrics()
    assert m.published_events == 4
    assert m.deduplicated_events == 1
    assert m.active_subscriptions == 3

    await bus.close()


@pytest.mark.asyncio
async def test_slow_consumer_drop_policies_and_observable_gap() -> None:
    bus = ModularEventBus()
    sub_oldest = bus.subscribe(
        [DomainEventType.NODE_COMPLETED],
        max_queue_size=2,
        drop_policy=DropPolicy.DROP_OLDEST,
        name="slow_oldest",
    )
    sub_newest = bus.subscribe(
        [DomainEventType.NODE_COMPLETED],
        max_queue_size=2,
        drop_policy=DropPolicy.DROP_NEWEST,
        name="slow_newest",
    )

    for idx in range(5):
        await bus.publish(
            create_event(
                DomainEventType.NODE_COMPLETED,
                {"idx": idx},
                occurred_at=1000.0 + idx,
            )
        )

    assert sub_oldest.has_gap is True
    gap_oldest = sub_oldest.consume_gap()
    assert gap_oldest is not None
    assert gap_oldest.dropped_events == 3
    assert gap_oldest.oldest_dropped_at == 1000.0
    assert gap_oldest.newest_dropped_at == 1002.0
    assert sub_oldest.has_gap is False
    # DROP_OLDEST retains the newest 2 items (idx 3, 4)
    assert [sub_oldest.get_nowait().payload["idx"] for _ in range(2)] == [3, 4]

    assert sub_newest.has_gap is True
    gap_newest = sub_newest.consume_gap()
    assert gap_newest is not None
    assert gap_newest.dropped_events == 3
    # DROP_NEWEST retains the earliest 2 items (idx 0, 1)
    assert [sub_newest.get_nowait().payload["idx"] for _ in range(2)] == [0, 1]

    sm = sub_oldest.metrics()
    assert sm.dropped_events == 3
    assert sm.delivered_events == 2
    assert sm.lag == 0

    await bus.close()


@pytest.mark.asyncio
async def test_consumer_isolation_blocking_and_failing_handlers() -> None:
    bus = ModularEventBus()
    blocker = asyncio.Event()
    fast_received: list[int] = []
    errors_seen: list[str] = []

    async def slow_handler(_ev: EventEnvelope) -> None:
        await blocker.wait()

    async def failing_handler(ev: EventEnvelope) -> None:
        raise RuntimeError(f"boom-{ev.payload['idx']}")

    async def fast_handler(ev: EventEnvelope) -> None:
        fast_received.append(ev.payload["idx"])

    sub_slow = bus.subscribe_handler(
        slow_handler,
        [DomainEventType.TRIGGER_FIRED],
        max_queue_size=2,
        name="slow",
    )
    sub_fail = bus.subscribe_handler(
        failing_handler,
        [DomainEventType.TRIGGER_FIRED],
        on_error=lambda ev, exc: errors_seen.append(str(exc)),
        name="failing",
    )
    sub_fast = bus.subscribe_handler(
        fast_handler,
        [DomainEventType.TRIGGER_FIRED],
        name="fast",
    )

    for idx in range(5):
        await bus.publish(create_event(DomainEventType.TRIGGER_FIRED, {"idx": idx}))

    # Fast consumer finishes quickly even while slow consumer is completely blocked
    for _ in range(50):
        if len(fast_received) == 5 and len(errors_seen) == 5:
            break
        await asyncio.sleep(0.01)

    assert fast_received == [0, 1, 2, 3, 4]
    assert sub_fast.metrics().delivered_events == 5
    assert len(errors_seen) == 5
    assert sub_fail.metrics().handler_errors == 5
    assert sub_slow.metrics().dropped_events >= 2

    blocker.set()
    await bus.close()
    assert bus.metrics().active_subscriptions == 0


@pytest.mark.asyncio
async def test_unsubscribe_stops_delivery_and_cross_thread_publish() -> None:
    bus = ModularEventBus()
    sub = bus.subscribe([IntegrationEventType.SSE_EVENT_PUBLISHED], name="sse")

    # Publish from background thread
    def _worker() -> None:
        for i in range(5):
            bus.publish_nowait(
                create_event(IntegrationEventType.SSE_EVENT_PUBLISHED, {"i": i})
            )

    t = threading.Thread(target=_worker)
    t.start()
    t.join()

    got = []
    for _ in range(5):
        ev = await sub.get(timeout=1.0)
        got.append(ev.payload["i"])
    assert got == [0, 1, 2, 3, 4]

    # Unsubscribe -> subsequent events are never delivered
    sub.unsubscribe()
    assert sub.active is False
    await bus.publish(create_event(IntegrationEventType.SSE_EVENT_PUBLISHED, {"i": 99}))
    with pytest.raises(asyncio.QueueEmpty):
        sub.get_nowait()

    await bus.close()


@pytest.mark.asyncio
async def test_async_context_manager_and_singleton_reset() -> None:
    bus = reset_event_bus()
    assert get_event_bus() is bus

    async with bus.subscribe([DomainEventType.ACCOUNT_UPDATED], name="ctx") as sub:
        await bus.publish(create_event(DomainEventType.ACCOUNT_UPDATED, {"ok": True}))
        ev = await sub.get(timeout=1.0)
        assert ev.payload["ok"] is True

    assert sub.active is False
    assert bus.metrics().active_subscriptions == 0


@pytest.mark.asyncio
async def test_concurrent_publish_async_iteration_and_predicate_isolation() -> None:
    bus = ModularEventBus(dedup_max_size=100)
    sub_iter = bus.subscribe(["*"], name="iter_sub")

    def bad_pred(_ev: EventEnvelope) -> bool:
        raise ValueError("predicate exploded")

    sub_bad = bus.subscribe(predicate=bad_pred, name="bad_pred")

    async def _publish_batch(worker_id: int) -> None:
        for i in range(10):
            await bus.publish(
                create_event(
                    DomainEventType.RUN_STARTED,
                    {"w": worker_id, "i": i},
                )
            )

    await asyncio.gather(*(_publish_batch(w) for w in range(4)))
    assert len(bus.list_subscription_metrics()) == 2
    assert sub_bad.metrics().handler_errors == 40

    received = []

    async def _drain() -> None:
        async for ev in sub_iter:
            received.append(ev)
            if len(received) == 40:
                sub_iter.unsubscribe()

    await asyncio.wait_for(_drain(), timeout=2.0)
    assert len(received) == 40
    await bus.close()
