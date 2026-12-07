"""Tests for unified Telegram UpdateDispatcher, PulseFlow bridge, and Gateway integration."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tg_signer.core.flow_event_bus import TelegramEventBus
from tg_signer.core.gateway import (
    AccountClientSpec,
    TelegramGateway,
    UpdateDispatcher,
    UpdateEvent,
)
from tg_signer.runtime.events import (
    DropPolicy,
    EventLayer,
    ModularEventBus,
    TelegramUpdateEventType,
)


class _FakeClient:
    def __init__(self) -> None:
        self.handlers: list[tuple[object, int]] = []
        self.removed: list[tuple[object, int]] = []
        self.is_connected = True

    def add_handler(self, handler: object, group: int = 0):
        ref = (handler, group)
        self.handlers.append(ref)
        return ref

    def remove_handler(self, handler: object, group: int = 0) -> None:
        ref = (handler, group)
        self.removed.append(ref)
        if ref in self.handlers:
            self.handlers.remove(ref)


def _fake_message(
    *,
    chat_id: int,
    msg_id: int,
    text: str,
    thread_id: int | None = None,
    sender_id: int = 999,
    outgoing: bool = False,
):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        id=msg_id,
        text=text,
        caption=None,
        message_thread_id=thread_id,
        from_user=SimpleNamespace(id=sender_id),
        outgoing=outgoing,
        reply_markup=None,
    )


@pytest.mark.asyncio
async def test_dispatcher_isolation_dedup_and_replay() -> None:
    bus = ModularEventBus()
    dispatcher = UpdateDispatcher(event_bus=bus, history_size=10)
    bus_sub = bus.subscribe(layers=[EventLayer.TELEGRAM_UPDATE], name="tg_layer")

    ev_fast = UpdateEvent(
        account_name="acc1",
        event_type=TelegramUpdateEventType.MESSAGE_RECEIVED,
        chat_id=100,
        message_thread_id=7,
        message_id=10,
        text="fast reply",
    )
    assert await dispatcher.dispatch(ev_fast) is True
    # Duplicate identical revision is suppressed
    assert await dispatcher.dispatch(ev_fast) is False
    # Edited text with same message_id has different revision and is delivered
    ev_edited = UpdateEvent(
        account_name="acc1",
        event_type=TelegramUpdateEventType.MESSAGE_EDITED,
        chat_id=100,
        message_thread_id=7,
        message_id=10,
        text="fast reply edited",
    )
    assert await dispatcher.dispatch(ev_edited) is True

    # Subscribe AFTER dispatch -> replays matching messages above watermark
    sub_thread = dispatcher.subscribe(
        "acc1",
        chat_ids=[100],
        message_thread_id=7,
        min_message_id=5,
        name="thread7",
    )
    sub_other_acc = dispatcher.subscribe("acc2", chat_ids=[100], name="acc2_sub")

    replayed1 = await sub_thread.get(timeout=1.0)
    replayed2 = await sub_thread.get(timeout=1.0)
    assert [replayed1.text, replayed2.text] == ["fast reply", "fast reply edited"]
    with pytest.raises(asyncio.QueueEmpty):
        sub_other_acc.get_nowait()

    # ModularEventBus received Layer 1 envelopes without raw_message
    env1 = await bus_sub.get(timeout=1.0)
    assert env1.layer == EventLayer.TELEGRAM_UPDATE
    assert env1.type == TelegramUpdateEventType.MESSAGE_RECEIVED.value
    assert "raw_message" not in env1.payload

    metrics = dispatcher.metrics()
    assert metrics.dispatched_events == 2
    assert metrics.deduplicated_events == 1

    await dispatcher.close()
    await bus.close()


@pytest.mark.asyncio
async def test_single_client_attach_fans_out_to_pulseflow_and_keyword_monitor() -> None:
    dispatcher = UpdateDispatcher()
    flow_bus = TelegramEventBus()
    client = _FakeClient()

    # Attach once; second attach on same client is a no-op (no duplicate handlers)
    assert dispatcher.attach_client("acc1", client, chat_ids=[200]) is True
    assert dispatcher.attach_client("acc1", client, chat_ids=[200]) is False
    assert len(client.handlers) == 2  # MessageHandler + EditedMessageHandler

    # Consumer 1: PulseFlow bridge
    flow_q = flow_bus.subscribe(200, message_thread_id=None, event_type="ANY")
    bridge_sub = dispatcher.bridge_to_flow_bus("acc1", flow_bus, chat_ids=[200])

    # Consumer 2: KeywordMonitor callback
    monitor_hits: list[tuple[str, str]] = []

    async def _on_monitor_update(ev: UpdateEvent) -> None:
        monitor_hits.append((ev.event_type.value, ev.text))

    monitor_sub = dispatcher.subscribe_callback(
        "acc1",
        _on_monitor_update,
        chat_ids=[200],
        event_types=(
            TelegramUpdateEventType.MESSAGE_RECEIVED,
            TelegramUpdateEventType.MESSAGE_EDITED,
        ),
        name="kw_monitor",
    )

    # Simulate Pyrogram invoking the single attached MessageHandler & EditedMessageHandler
    msg_handler, _ = client.handlers[0]
    edit_handler, _ = client.handlers[1]
    await msg_handler.callback(
        client, _fake_message(chat_id=200, msg_id=1, text="签到成功")
    )
    await edit_handler.callback(
        client, _fake_message(chat_id=200, msg_id=1, text="签到成功 +10")
    )

    flow_ev1 = await asyncio.wait_for(flow_q.get(), timeout=1.0)
    flow_ev2 = await asyncio.wait_for(flow_q.get(), timeout=1.0)
    assert (flow_ev1.event_type, flow_ev1.text) == ("NEW_MESSAGE", "签到成功")
    assert (flow_ev2.event_type, flow_ev2.text) == ("EDITED_MESSAGE", "签到成功 +10")

    for _ in range(50):
        if len(monitor_hits) == 2:
            break
        await asyncio.sleep(0.01)
    assert monitor_hits == [
        (TelegramUpdateEventType.MESSAGE_RECEIVED.value, "签到成功"),
        (TelegramUpdateEventType.MESSAGE_EDITED.value, "签到成功 +10"),
    ]

    # Detach removes handlers cleanly
    assert dispatcher.detach_client("acc1", client) is True
    assert len(client.handlers) == 0
    assert len(client.removed) == 2

    await bridge_sub.aclose()
    await monitor_sub.aclose()
    await dispatcher.close()


@pytest.mark.asyncio
async def test_dispatcher_backpressure_gap_and_gateway_session_events() -> None:
    bus = ModularEventBus()
    gateway = TelegramGateway(
        event_bus=bus,
        client_factory=lambda _spec: _FakeClient(),
    )
    spec = AccountClientSpec(account_name="acc1", workdir="/tmp")
    await gateway.get_actor(spec)

    slow_sub = gateway.dispatcher.subscribe(
        "acc1",
        chat_ids=[300],
        max_queue_size=2,
        drop_policy=DropPolicy.DROP_OLDEST,
        name="slow",
    )
    sys_sub = bus.subscribe(
        [
            TelegramUpdateEventType.CONNECTION_CHANGED,
            TelegramUpdateEventType.SESSION_INVALIDATED,
        ],
        name="sys",
    )

    for i in range(5):
        await gateway.dispatcher.dispatch(
            UpdateEvent(
                account_name="acc1",
                event_type=TelegramUpdateEventType.MESSAGE_RECEIVED,
                chat_id=300,
                message_id=i + 1,
                text=f"m{i}",
            )
        )

    assert slow_sub.has_gap is True
    gap = slow_sub.consume_gap()
    assert gap is not None and gap.dropped_events == 3
    assert [slow_sub.get_nowait().text for _ in range(2)] == ["m3", "m4"]

    await gateway.dispatcher.dispatch_connection_changed("acc1", "connected")
    await gateway.invalidate_account("acc1")

    ev_conn = await sys_sub.get(timeout=1.0)
    ev_inv = await sys_sub.get(timeout=1.0)
    assert ev_conn.type == TelegramUpdateEventType.CONNECTION_CHANGED.value
    assert ev_inv.type == TelegramUpdateEventType.SESSION_INVALIDATED.value
    assert ev_inv.account_id == "acc1"

    await gateway.shutdown()
    await bus.close()


@pytest.mark.asyncio
async def test_dispatcher_drop_newest_buttons_eviction_and_callback_isolation() -> None:
    dispatcher = UpdateDispatcher(history_size=5, max_history_keys=2)
    client = _FakeClient()
    assert dispatcher.attach_client("acc1", client) is True

    # Button snapshot extraction from fake message
    msg_with_btn = _fake_message(chat_id=400, msg_id=1, text="choose", thread_id=5)
    msg_with_btn.reply_markup = SimpleNamespace(
        inline_keyboard=[[SimpleNamespace(text="OK"), SimpleNamespace(text="Cancel")]]
    )
    msg_handler, _ = client.handlers[0]
    await msg_handler.callback(client, msg_with_btn)

    # Replay via since_timestamp
    sub_since = dispatcher.subscribe(
        "acc1",
        chat_ids=[400],
        message_thread_id=5,
        since_timestamp=0.0,
        max_queue_size=2,
        drop_policy=DropPolicy.DROP_NEWEST,
    )
    replayed = await sub_since.get(timeout=1.0)
    assert replayed.button_snapshot == (("OK", "Cancel"),)

    # Failing callback does not break dispatcher or other subscribers
    async def _bad_cb(_ev: UpdateEvent) -> None:
        raise RuntimeError("consumer crashed")

    sub_bad = dispatcher.subscribe_callback("acc1", _bad_cb, name="bad_cb")

    # Fill DROP_NEWEST queue and trigger history key eviction (> max_history_keys=2)
    for idx in range(4):
        await dispatcher.dispatch(
            UpdateEvent(
                account_name="acc1",
                event_type=TelegramUpdateEventType.MESSAGE_RECEIVED,
                chat_id=400,
                message_thread_id=5,
                message_id=10 + idx,
                text=f"n{idx}",
            )
        )
    for extra_chat in (401, 402, 403):
        await dispatcher.dispatch(
            UpdateEvent(
                account_name="acc1",
                event_type=TelegramUpdateEventType.CALLBACK_RECEIVED,
                chat_id=extra_chat,
                message_id=1,
                text="cb",
            )
        )

    assert sub_since.dropped_events >= 2
    assert [sub_since.get_nowait().text for _ in range(2)] == ["n0", "n1"]
    assert dispatcher.metrics().history_keys <= 2
    assert sub_bad.active is True

    # close() detaches remaining attached clients
    await dispatcher.close()
    assert len(client.handlers) == 0
