import asyncio
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from pyrogram import errors
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.core.database import Base
from backend.infrastructure.persistence.debug_sessions import (
    CLOSED_RETENTION_SECONDS,
    DEBUG_TTL_SECONDS,
    DebugIntentSink,
    DebugNotFound,
)
from backend.models.debug_session import DebugSessionModel
from backend.models.execution import FlowOperationIntentModel, FlowRunModel
from backend.schemas.debug_session import (
    DebugCreate,
    DebugEdit,
    DebugExecute,
    DebugResolve,
    DebugVersion,
)
from backend.services.debug_sessions import DebugConflict, DebugService
from tg_signer.core.gateway.runtime import get_gateway_runtime
from tg_signer.core.operation_receipts import OperationAttemptState


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'debug.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.mark.asyncio
async def test_claim_once_and_pause_without_creating_production_run(db):
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def execute(claim, sink):
        nonlocal calls
        calls += 1
        sink.record_planned(
            operation_id=claim.run_id,
            run_id=claim.run_id,
            node_id="step_0",
            attempt=1,
            kind="telegram",
        )
        sink.mark_attempted(claim.run_id)
        started.set()
        await finish.wait()
        sink.mark_confirmed(claim.run_id)
        return {"status": "success", "message": "ok"}, {}

    service = DebugService(db, execute=execute)
    initial = service.create(
        1,
        DebugCreate(
            account_name="account",
            chat_id=123,
            actions=[{"action": 1, "text": "/start"}],
        ),
    )
    payload = DebugExecute(version=initial.version, confirm_side_effects=True)
    pending = asyncio.create_task(service.step(1, initial.id, payload))
    await started.wait()
    with pytest.raises(DebugConflict):
        await service.step(1, initial.id, payload)
    finish.set()
    final = await pending
    assert calls == 1
    assert final.status == "paused"
    assert final.next_index == 1
    assert final.next_step is None
    assert final.last_result.status == "success"
    with db() as session:
        assert session.scalars(select(FlowRunModel)).all() == []
        assert session.scalars(select(FlowOperationIntentModel.state)).all() == [
            "confirmed"
        ]


@pytest.mark.asyncio
async def test_unknown_requires_manual_disposition(db):
    async def execute(claim, sink):
        sink.record_planned(
            operation_id=claim.run_id,
            run_id=claim.run_id,
            node_id="step_0",
            attempt=1,
            kind="telegram",
        )
        sink.mark_attempted(claim.run_id)
        raise TimeoutError

    service = DebugService(db, execute=execute)
    initial = service.create(
        1,
        DebugCreate(
            account_name="account",
            chat_id=123,
            actions=[{"action": 1, "text": "/start"}],
        ),
    )
    current = await service.step(
        1, initial.id, DebugExecute(version=initial.version, confirm_side_effects=True)
    )
    assert current.status == "unknown"
    assert current.last_result.status == "unknown"
    with pytest.raises(DebugConflict):
        await service.step(
            1,
            initial.id,
            DebugExecute(version=current.version, confirm_side_effects=True),
        )
    resolved = service.resolve(
        1, current.id, DebugResolve(version=current.version, disposition="applied")
    )
    assert resolved.next_index == 1
    assert resolved.status == "paused"


@pytest.mark.asyncio
async def test_cancel_running_waits_for_cleanup_and_keeps_attempt_evidence(db):
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def execute(claim, sink):
        sink.record_planned(
            operation_id=claim.run_id,
            run_id=claim.run_id,
            node_id="step_0",
            attempt=1,
            kind="telegram",
        )
        sink.mark_attempted(claim.run_id)
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    service = DebugService(db, execute=execute)
    request = DebugCreate(
        account_name="account", chat_id=123, actions=[{"action": 1, "text": "/start"}]
    )
    initial = service.create(1, request)
    running = asyncio.create_task(
        service.step(1, initial.id, DebugExecute(version=1, confirm_side_effects=True))
    )
    await entered.wait()
    current = service.get(1, initial.id)
    cancelling = service.cancel(1, initial.id, DebugVersion(version=current.version))
    assert cancelling.status == "cancelling"
    with pytest.raises(DebugConflict):
        service.create(1, request)
    cancelled = await asyncio.wait_for(running, 2)
    assert cleaned.is_set()
    assert cancelled.status == "cancelled"
    assert cancelled.last_result.status == "unknown"
    assert service.create(1, request).status == "paused"


def test_expiry_releases_account_and_cleans_ledger(db):
    now = [time()]
    service = DebugService(db, execute=object(), clock=lambda: now[0])
    request = DebugCreate(account_name="account", chat_id=123)
    first = service.create(1, request)
    with pytest.raises(DebugConflict):
        service.create(2, request)
    with pytest.raises(DebugNotFound):
        service.get(2, first.id)

    now[0] += DEBUG_TTL_SECONDS + 1
    second = service.create(2, request)
    assert second.id != first.id
    assert service.get(1, first.id).status == "expired"
    now[0] += CLOSED_RETENTION_SECONDS + 1
    service.store.cleanup()
    with pytest.raises(DebugNotFound):
        service.get(1, first.id)


@pytest.mark.asyncio
async def test_restart_recovers_paused_state_and_fences_abandoned_claim(
    db, monkeypatch
):
    now = [time()]
    monkeypatch.setattr(
        "backend.infrastructure.persistence.debug_sessions.time", lambda: now[0]
    )
    service = DebugService(db, execute=object(), clock=lambda: now[0])
    request = DebugCreate(
        account_name="account", chat_id=123, actions=[{"action": 1, "text": "/start"}]
    )
    initial = service.create(1, request)
    claim = service._claim(
        1, initial.id, DebugExecute(version=1, confirm_side_effects=True)
    )
    sink = DebugIntentSink(db, claim)
    sink.record_planned(
        operation_id=claim.run_id,
        run_id=claim.run_id,
        node_id="step_0",
        attempt=1,
        kind="telegram",
    )
    now[0] += 100_000
    restarted = DebugService(db, execute=object(), clock=lambda: now[0])
    abandoned = restarted.get(1, initial.id)
    assert abandoned.status == "unknown"
    assert abandoned.next_index == 0
    with pytest.raises(DebugConflict):
        sink.mark_attempted(claim.run_id)
    assert sink.list_for_run(claim.run_id)[0].state == OperationAttemptState.NOT_STARTED


class BotClient:
    def __init__(self):
        self.messages = []
        self.sent = []
        self.clicked = []
        self.join_chat = AsyncMock()
        self.on_send = None
        self.on_callback = None
        self.callback_error = None

    async def get_chat_history(self, chat_id, *, limit):
        for message in self.messages[:limit]:
            yield message

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        if self.on_send:
            self.on_send(self)
        return bot_message(10, text, outgoing=True)

    async def request_callback_answer(
        self, chat_id, message_id, callback_data, timeout
    ):
        self.clicked.append((message_id, callback_data))
        if self.callback_error:
            raise self.callback_error
        if self.on_callback:
            self.on_callback(callback_data)
        self.messages.insert(0, bot_message(12, "点击成功"))
        return SimpleNamespace(message="已确认", url="https://t.me/next")


def bot_message(message_id, text, *, menu=False, outgoing=False, target=123):
    return SimpleNamespace(
        id=message_id,
        text=text,
        outgoing=outgoing,
        chat=SimpleNamespace(id=target),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("签到", callback_data="internal-callback"),
                    InlineKeyboardButton("帮助", url="https://t.me/help_bot"),
                ]
            ]
        )
        if menu
        else None,
    )


def telegram_service(db, client, tmp_path, monkeypatch):
    from backend.services import debug_telegram

    monkeypatch.setattr(debug_telegram, "REPLY_PREVIEW_SECONDS", 0.01)
    monkeypatch.setattr(debug_telegram, "POLL_INTERVAL", 0.01)

    async def execute(claim, sink):
        signer = object.__new__(debug_telegram.DebugSigner)
        signer.app = client
        signer._account = claim.account_name
        signer._workdir = tmp_path
        signer._gateway_spec = None
        signer.context = signer.ensure_ctx()
        from tg_signer.context_vars import interactive_debug

        token = interactive_debug.set(True)
        try:
            return await debug_telegram._run_card(claim, signer, sink)
        finally:
            interactive_debug.reset(token)

    return DebugService(db, execute=execute)


async def execute_next(service, state, *, confirm=True):
    return await service.step(
        1, state.id, DebugExecute(version=state.version, confirm_side_effects=confirm)
    )


def selected_button_action(reply, button):
    assert reply.revision and button.index is not None
    return {
        "action": 3,
        "text": button.text,
        "timeout": 0.05,
        "match_mode": "exact",
        "source_message_id": reply.message_id,
        "source_message_revision": reply.revision,
        "source_button_index": button.index,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_refresh_does_not_rebind_an_earlier_button_selection(
    db, tmp_path, monkeypatch, restart
):
    client = BotClient()
    refresh = InlineKeyboardButton("刷新", callback_data="refresh")
    signup = InlineKeyboardButton("签到", callback_data="signup-old")
    menu = bot_message(11, "请选择")
    menu.reply_markup = InlineKeyboardMarkup([[refresh, signup]])
    client.on_send = lambda app: app.messages.append(menu)

    def update_menu(callback_data):
        if callback_data == "refresh":
            signup.callback_data = "signup-new"

    client.on_callback = update_menu
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test", chat_id=123, actions=[{"action": 1, "text": "/start"}]
        ),
    )
    observed = await execute_next(service, initial)
    original_reply = observed.last_result.replies[0]
    old_signup = selected_button_action(original_reply, original_reply.buttons[1])
    selected = service.edit(
        1,
        initial.id,
        DebugEdit(
            version=observed.version,
            actions=[
                *observed.actions,
                selected_button_action(original_reply, original_reply.buttons[0]),
            ],
        ),
    )
    refreshed = await execute_next(service, selected)
    assert refreshed.last_result.status == "success"
    assert client.clicked == [(11, "refresh")]
    refreshed_menu = next(
        reply for reply in refreshed.last_result.replies if reply.message_id == 11
    )
    if restart:
        service.cancel(1, initial.id, DebugVersion(version=refreshed.version))
        stale = service.create(
            1, DebugCreate(account_name="test", chat_id=123, actions=[old_signup])
        )
    else:
        stale = service.edit(
            1,
            initial.id,
            DebugEdit(
                version=refreshed.version, actions=[*refreshed.actions, old_signup]
            ),
        )
    rejected = await execute_next(service, stale)
    assert client.clicked == [(11, "refresh")]
    assert rejected.last_result.status == "failed"
    assert rejected.last_result.error_code == "DEBUG_BUTTON_RESELECT_REQUIRED"
    assert "重新选取" in rejected.last_result.message
    with db() as session:
        states = session.scalars(
            select(FlowOperationIntentModel.state).where(
                FlowOperationIntentModel.operation_id.in_(
                    rejected.last_result.operation_ids
                )
            )
        )
        assert all(state == OperationAttemptState.NOT_STARTED for state in states)

    reselection = service.edit(
        1,
        stale.id,
        DebugEdit(
            version=rejected.version,
            actions=[
                *stale.actions[: rejected.next_index],
                selected_button_action(refreshed_menu, refreshed_menu.buttons[1]),
            ],
        ),
    )
    result = await execute_next(service, reselection)
    assert result.last_result.status == "success"
    assert client.clicked == [(11, "refresh"), (11, "signup-new")]


@pytest.mark.asyncio
async def test_unreadable_selected_button_keeps_collected_and_new_menus(
    db, tmp_path, monkeypatch
):
    client = BotClient()
    original = bot_message(11, "旧菜单", menu=True)
    client.on_send = lambda app: app.messages.append(original)
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test", chat_id=123, actions=[{"action": 1, "text": "/start"}]
        ),
    )
    observed = await execute_next(service, initial)
    old_reply = observed.last_result.replies[0]
    selected = service.edit(
        1,
        initial.id,
        DebugEdit(
            version=observed.version,
            actions=[
                *observed.actions,
                selected_button_action(old_reply, old_reply.buttons[0]),
            ],
        ),
    )

    collected = bot_message(12, "本步已收集菜单", menu=True)
    latest = bot_message(13, "复查时新收到的菜单", menu=True)
    history = client.get_chat_history
    client.messages.insert(0, collected)

    async def history_after_menu_disappears(chat_id, *, limit):
        async for message in history(chat_id, limit=limit):
            yield message
        client.messages[:] = [latest, collected]

    with monkeypatch.context() as patch:
        patch.setattr(client, "get_chat_history", history_after_menu_disappears)
        rejected = await execute_next(service, selected)

    assert rejected.last_result.status == "failed"
    assert rejected.last_result.error_code == "DEBUG_BUTTON_RESELECT_REQUIRED"
    assert rejected.next_index == 1
    assert client.clicked == []
    assert [reply.message_id for reply in rejected.last_result.replies] == [13, 12]
    new_reply = rejected.last_result.replies[0]
    reselected = service.edit(
        1,
        initial.id,
        DebugEdit(
            version=rejected.version,
            actions=[
                *observed.actions,
                selected_button_action(new_reply, new_reply.buttons[0]),
            ],
        ),
    )
    assert (await execute_next(service, reselected)).last_result.status == "success"
    assert client.clicked == [(13, "internal-callback")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection",
    [
        "original",
        "literal",
        "changed",
        "changed_type",
        "duplicate",
        "unbound",
        "legacy",
        "wrong_position",
    ],
)
async def test_reply_selected_button_is_bound_to_its_original_message(
    db, tmp_path, monkeypatch, selection
):
    from backend.services.debug_actions import export_actions

    client = BotClient()
    label = "签到 {{ date }}" if selection == "literal" else "签到"
    old_menu = bot_message(11, "请选择")
    old_menu.reply_markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("取消签到", callback_data="cancel")],
            [InlineKeyboardButton(label, callback_data="chosen")],
        ]
    )
    later_menu = bot_message(13, "另一条菜单", menu=True)
    if selection == "changed_type":
        old_menu.reply_markup.inline_keyboard[1][0].callback_data = b"chosen"
    client.on_send = lambda app: app.messages.extend([later_menu, old_menu])
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test", chat_id=123, actions=[{"action": 1, "text": "/start"}]
        ),
    )
    if selection == "duplicate":
        old_menu.reply_markup.inline_keyboard[1].append(
            InlineKeyboardButton("签到", callback_data="another")
        )
    observed = await execute_next(service, initial)
    assert observed.last_result.status == "success"
    reply = next(
        reply for reply in observed.last_result.replies if reply.message_id == 11
    )
    button = [button for button in reply.buttons if button.text == label][-1]
    action = selected_button_action(reply, button)
    if selection in {"unbound", "legacy"}:
        action.pop("source_message_revision", None)
        action.pop("source_button_index", None)
    if selection == "unbound":
        action.pop("source_message_id")
    if selection == "wrong_position":
        action["source_button_index"] = 0
    selected = service.edit(
        1,
        initial.id,
        DebugEdit(version=observed.version, actions=[*observed.actions, action]),
    )
    if selection == "changed":
        old_menu.reply_markup.inline_keyboard[1][0].callback_data = "changed"
    if selection == "changed_type":
        old_menu.reply_markup.inline_keyboard[1][0].callback_data = "b'chosen'"

    result = await execute_next(service, selected)

    if selection in {"original", "literal", "duplicate"}:
        expected = "another" if selection == "duplicate" else "chosen"
        assert client.clicked == [(11, expected)]
        assert result.last_result.status == "success"
    else:
        assert client.clicked == []
        assert result.last_result.status == "failed"
    exported = export_actions(result.chat_id, result.actions)["steps"][1]["params"]
    assert exported["match_mode"] == "exact"
    assert (
        not {"source_message_id", "source_message_revision", "source_button_index"}
        & exported.keys()
    )
    ordinary = [{key: value for key, value in action.items() if key != "timeout"}]
    assert export_actions(result.chat_id, ordinary)["actions"] == [
        {
            "action": 3,
            "text": label,
            "match_mode": "exact",
            **(
                {"button_index": action["source_button_index"]}
                if "source_button_index" in action
                else {}
            ),
        }
    ]
    if selection == "duplicate":
        from tg_signer.config import SignChatV3
        from tg_signer.core.flow_adapter import TelegramNodeExecutor
        from tg_signer.core.flow_models import ExecutionGraph
        from tg_signer.core.signer_actions import SignerActionsMixin

        task = SignChatV3(chat_id=123, **export_actions(123, result.actions))
        node = ExecutionGraph.compile(task).nodes["step_1"]
        signer = SignerActionsMixin()
        signer.context = SimpleNamespace(last_callback_answer=None)
        signer.app = client
        signer.log = Mock()

        async def callback(app, chat_id, message_id, data):
            return await app.request_callback_answer(
                chat_id, message_id, data, timeout=5
            )

        signer.request_callback_answer = callback
        reloaded = TelegramNodeExecutor(signer, task).materialize_action(node)
        client.clicked.clear()
        assert await signer._click_keyboard_by_text(reloaded, old_menu)
        assert client.clicked == [(11, "another")]
        old_menu.reply_markup.inline_keyboard[1][-1].text = "新标签"
        assert not await signer._click_keyboard_by_text(reloaded, old_menu)
        assert client.clicked == [(11, "another")]


@pytest.mark.asyncio
async def test_success_reply_preserves_same_batch_menu_for_next_click(
    db, tmp_path, monkeypatch
):
    from backend.services.debug_actions import compile_card
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent

    client = BotClient()
    client.on_send = lambda app: app.messages.extend(
        [
            bot_message(12, "请选择 https://t.me/guide_bot", menu=True),
            bot_message(11, "签到成功"),
        ]
    )
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["签到成功"],
                    "reply_timeout_seconds": 0.05,
                },
                {"action": 3, "text": "签到", "timeout": 0.05},
            ],
        ),
    )

    first = await execute_next(service, initial)
    assert first.last_result.status == "success"
    assert first.next_index == 1
    assert [reply.message_id for reply in first.last_result.replies] == [11, 12]
    menu = first.last_result.replies[1]
    assert menu.text == "请选择 https://t.me/guide_bot"
    assert [(button.text, button.url) for button in menu.buttons] == [
        ("签到", None),
        ("帮助", "https://t.me/help_bot"),
    ]
    assert menu.links == ["https://t.me/guide_bot", "https://t.me/help_bot"]
    assert "internal-callback" not in first.json()

    _, node, wait = compile_card(123, first.actions[0], 0)
    bus = TelegramEventBus()
    for message_id, text in [(11, "签到成功"), (12, menu.text)]:
        await bus.publish(
            TelegramMessageEvent(
                event_id="",
                chat_id=123,
                message_thread_id=None,
                message_id=message_id,
                sender_id=None,
                event_type="NEW_MESSAGE",
                text=text,
                occurred_at=time(),
            )
        )
    production_context = ScopedFlowContext(system={"chat_id": 123})
    production = await PulseFlowEngine()._run_wait_event_node(
        wait, production_context, bus
    )
    production_context.record_step_outcome(production)
    assert production.output_text == "签到成功"
    with db() as session:
        checkpoint = session.get(DebugSessionModel, first.id).checkpoint
    flow = ScopedFlowContext.from_dict(checkpoint["flow"])
    assert flow.last_output == production_context.last_output == "签到成功"
    assert flow.last_received_text == production_context.last_received_text
    assert flow.step_outcomes[node.id].output_text == production.output_text
    assert flow.step_history[-1].output_text == "签到成功"
    assert flow.build_scope_dict()["prev"]["output"] == "签到成功"
    assert flow.step_outcomes[node.id].details["decisive_reply"] == {
        "message_id": 11,
        "text": "签到成功",
    }

    # 重建服务，确保下一步使用已持久化的可见消息检查点。
    service = telegram_service(db, client, tmp_path, monkeypatch)
    clicked = await execute_next(service, first)
    assert clicked.last_result.status == "success"
    assert clicked.next_index == 2
    assert clicked.last_result.callback_text == "已确认"
    assert clicked.last_result.callback_url == "https://t.me/next"
    assert [reply.text for reply in clicked.last_result.replies] == ["点击成功"]
    assert client.sent == ["/start"]
    assert client.clicked == [(12, "internal-callback")]
    with db() as session:
        callback_flow = ScopedFlowContext.from_dict(
            session.get(DebugSessionModel, first.id).checkpoint["flow"]
        )
    assert callback_flow.last_output == callback_flow.last_received_text == "点击成功"
    assert callback_flow.step_history[-1].output_text == "点击成功"
    assert callback_flow.step_history[-1].details["decisive_reply"] == {
        "message_id": 12,
        "text": "点击成功",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_text", [None, ""])
async def test_url_only_callback_preserves_text_output_and_next_menu_click(
    db, tmp_path, monkeypatch, callback_text
):
    from tg_signer.core.flow_context import ScopedFlowContext

    client = BotClient()
    client.messages = [bot_message(1, "初始菜单", menu=True)]

    async def answer(chat_id, message_id, callback_data, timeout):
        client.clicked.append((message_id, callback_data))
        client.messages.insert(0, bot_message(12, "有效文本回复", menu=True))
        return SimpleNamespace(message=callback_text, url="https://t.me/next")

    monkeypatch.setattr(client, "request_callback_answer", answer)
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {"action": 3, "text": "签到", "timeout": 0.05},
                {"action": 3, "text": "签到", "timeout": 0.05},
                {"action": 1, "text": "{{ prev.output }}"},
            ],
        ),
    )

    first = await execute_next(service, initial)
    assert first.last_result.status == "success"
    assert first.last_result.callback_url == "https://t.me/next"
    assert [reply.message_id for reply in first.last_result.replies] == [12]
    menu = first.last_result.replies[0]
    assert menu.text == "有效文本回复"
    assert [button.text for button in menu.buttons] == ["签到", "帮助"]
    assert menu.links == ["https://t.me/help_bot"]
    with db() as session:
        checkpoint = session.get(DebugSessionModel, first.id).checkpoint
    flow = ScopedFlowContext.from_dict(checkpoint["flow"])
    assert flow.last_output == flow.last_received_text == "有效文本回复"
    assert flow.step_history[-1].output_text == "有效文本回复"
    assert flow.step_history[-1].details["decisive_reply"] == {
        "message_id": 12,
        "text": "有效文本回复",
    }
    assert checkpoint["visible_ids"] == [12]

    service = telegram_service(db, client, tmp_path, monkeypatch)
    second = await execute_next(service, first)
    assert second.last_result.status == "success"
    assert client.clicked == [(1, "internal-callback"), (12, "internal-callback")]

    # 第三步直接消费首步保留的文本，避免无新正文的回调清空输出。
    final = await execute_next(service, second)
    assert final.last_result.status == "success"
    assert client.sent == ["有效文本回复"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback", "reply", "expected_status", "expected_output", "message_id"),
    [
        ("确认完成", "未匹配回复", "success", "确认完成", None),
        ("明确拒绝", "确认完成", "failed", "明确拒绝", None),
        ("未匹配回调", "确认完成", "success", "确认完成", 12),
        ("确认完成", "明确拒绝", "failed", "明确拒绝", 12),
        ("确认完成", "确认完成的正文", "success", "确认完成的正文", 12),
    ],
)
async def test_decisive_callback_or_reply_supplies_flow_output(
    db,
    tmp_path,
    monkeypatch,
    callback,
    reply,
    expected_status,
    expected_output,
    message_id,
):
    from tg_signer.core.flow_context import ScopedFlowContext

    client = BotClient()
    client.messages = [bot_message(1, "菜单", menu=True)]

    async def answer(chat_id, message_id, callback_data, timeout):
        client.clicked.append((message_id, callback_data))
        client.messages.insert(0, bot_message(12, reply))
        return SimpleNamespace(message=callback, url=None)

    monkeypatch.setattr(client, "request_callback_answer", answer)
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 3,
                    "text": "签到",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["确认完成"],
                    "reply_failure_patterns": ["明确拒绝"],
                    "semantic_result": {"mode": "off"},
                    "reply_timeout_seconds": 0.05,
                }
            ],
        ),
    )
    result = await execute_next(service, initial)
    assert result.last_result.status == expected_status
    assert [item.text for item in result.last_result.replies] == [reply]
    assert client.clicked == [(1, "internal-callback")]
    with db() as session:
        flow = ScopedFlowContext.from_dict(
            session.get(DebugSessionModel, initial.id).checkpoint["flow"]
        )
    assert flow.last_output == flow.last_received_text == expected_output
    assert flow.step_history[-1].output_text == expected_output
    assert flow.step_history[-1].details["decisive_reply"] == {
        "message_id": message_id,
        "text": expected_output,
    }


@pytest.mark.asyncio
async def test_same_batch_unrelated_reply_cannot_satisfy_next_step(
    db, tmp_path, monkeypatch
):
    client = BotClient()

    def reply(app):
        if app.sent == ["/start"]:
            app.messages.extend(
                [bot_message(12, "下一步成功"), bot_message(11, "签到成功")]
            )

    client.on_send = reply
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["签到成功"],
                    "reply_timeout_seconds": 0.02,
                    "semantic_result": {"mode": "off"},
                },
                {
                    "action": 1,
                    "text": "/next",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["下一步成功"],
                    "reply_timeout_seconds": 0.02,
                    "semantic_result": {"mode": "off"},
                },
            ],
        ),
    )

    first = await execute_next(service, initial)
    assert first.last_result.status == "success"
    assert [reply.message_id for reply in first.last_result.replies] == [11, 12]
    assert [reply.text for reply in first.last_result.replies] == [
        "签到成功",
        "下一步成功",
    ]

    service = telegram_service(db, client, tmp_path, monkeypatch)
    second = await execute_next(service, first)
    assert second.last_result.status == "failed"
    assert second.next_index == 1
    assert second.last_result.replies == []
    assert client.sent == ["/start", "/next"]
    assert client.clicked == []


@pytest.mark.asyncio
async def test_start_reply_edit_and_click_roundtrip(db, tmp_path, monkeypatch):
    client = BotClient()
    client.messages = [bot_message(9, "旧成功", menu=True)]

    def reply(app):
        app.messages.insert(
            0, bot_message(11, "请选择 https://t.me/guide_bot", menu=True)
        )
        app.messages.insert(0, bot_message(99, "其它会话", target=999))
        app.messages.insert(0, bot_message(10, "/start", outgoing=True))

    client.on_send = reply
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["请选择"],
                    "reply_timeout_seconds": 0.05,
                },
            ],
        ),
    )
    assert initial.next_step.side_effects == ["send_message", "call_ai"]
    with pytest.raises(DebugConflict):
        await execute_next(service, initial, confirm=False)
    first = await execute_next(service, initial)
    assert first.status == "paused"
    assert first.next_index == 1
    assert client.sent == ["/start"]
    assert first.last_result.status == "success"
    assert [reply.message_id for reply in first.last_result.replies] == [11]
    reply = first.last_result.replies[0]
    assert [button.text for button in reply.buttons] == ["签到", "帮助"]
    assert "https://t.me/guide_bot" in reply.links
    assert "https://t.me/help_bot" in reply.links
    assert "internal-callback" not in first.json()
    service = telegram_service(db, client, tmp_path, monkeypatch)
    edited = service.edit(
        1,
        first.id,
        DebugEdit(
            version=first.version,
            actions=[
                *first.actions,
                {"action": 3, "text": "签到"},
            ],
        ),
    )
    clicked = await execute_next(service, edited)
    assert clicked.next_index == 2
    assert client.clicked == [(11, "internal-callback")]
    assert clicked.last_result.callback_url == "https://t.me/next"
    assert clicked.last_result.replies[0].text == "点击成功"


@pytest.mark.asyncio
async def test_timed_out_wait_retries_observation_only(db, tmp_path, monkeypatch):
    client = BotClient()
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["成功"],
                    "semantic_result": {"mode": "off"},
                    "reply_timeout_seconds": 0.02,
                },
            ],
        ),
    )
    first = await execute_next(service, initial)
    assert first.last_result.status == "failed"
    assert first.next_step.retry_observation_only
    client.messages = [bot_message(11, "成功")]
    final = await execute_next(service, first, confirm=False)
    assert final.last_result.status == "success"
    assert final.next_index == 1
    assert client.sent == ["/start"]


@pytest.mark.asyncio
async def test_callback_timeout_is_unknown_and_never_falls_back(
    db, tmp_path, monkeypatch
):
    client = BotClient()
    client.messages = [bot_message(1, "菜单", menu=True)]
    client.callback_error = TimeoutError()
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {"action": 3, "text": "签到", "continue_on_error": True},
            ],
        ),
    )
    result = await execute_next(service, initial)
    assert result.status == "unknown"
    with pytest.raises(DebugConflict):
        await execute_next(service, result)
    assert client.clicked == [(1, "internal-callback")]


@pytest.mark.asyncio
async def test_flood_wait_returns_cooldown_without_resend(db, tmp_path, monkeypatch):
    client = BotClient()
    client.messages = [bot_message(1, "菜单", menu=True)]
    client.callback_error = errors.FloodWait(value=40)
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {"action": 3, "text": "签到"},
            ],
        ),
    )
    failed = await execute_next(service, initial)
    assert failed.last_result.status == "failed"
    assert failed.last_result.retry_after_seconds == 40
    repeated = await execute_next(service, failed)
    assert repeated.last_result.retry_after_seconds == 40
    assert client.clicked == [(1, "internal-callback")]
    limiter = get_gateway_runtime().rate_limiter
    assert limiter.get_stats("test")["flood_waits"] == 1


@pytest.mark.asyncio
async def test_debug_shares_production_join_quota(db, tmp_path, monkeypatch):
    client = BotClient()
    service = telegram_service(db, client, tmp_path, monkeypatch)
    from tg_signer.core import join_chat

    monkeypatch.setattr(join_chat, "MIN_JOIN_INTERVAL_SECONDS", 0)
    for _ in range(join_chat.DAILY_JOIN_LIMIT):
        assert (
            join_chat._reserve_join(tmp_path / "join_chat_quota.db", "account:test")
            is None
        )
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {"action": 10, "chat": "@example_group"},
            ],
        ),
    )
    failed = await execute_next(service, initial)
    assert failed.last_result.status == "failed"
    assert "每日" in failed.last_result.message
    client.join_chat.assert_not_called()


def test_debug_api_auth_and_export(db, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.routes import debug_sessions
    from backend.services.sign_task_templates import TaskTemplateStore

    app = FastAPI()
    app.include_router(debug_sessions.router, prefix="/api/debug-sessions")
    service = DebugService(db, execute=object())
    app.dependency_overrides[debug_sessions._debug_service] = lambda: service
    accounts = SimpleNamespace(account_exists=lambda name: name == "test")
    monkeypatch.setattr(debug_sessions, "get_telegram_service", lambda: accounts)
    monkeypatch.setattr(
        debug_sessions,
        "get_sign_task_service",
        lambda: SimpleNamespace(workdir=tmp_path),
    )
    store = TaskTemplateStore(tmp_path)
    template = store.create_template(
        name="模板",
        fields={
            "chats": [
                {
                    "chat_id": 123,
                    "steps": [
                        {
                            "step_id": "send",
                            "node_type": "action",
                            "action_type": "SEND_TEXT",
                            "params": {"text": "/start"},
                            "next_step_id": "wait",
                        },
                        {
                            "step_id": "wait",
                            "node_type": "wait_event",
                            "event_type": "ANY",
                            "success_patterns": ["点击"],
                            "next_step_id": "COMPLETE",
                        },
                    ],
                }
            ]
        },
    )
    client = TestClient(app)
    path = "/api/debug-sessions"
    for url, method in app.openapi()["paths"].items():
        for verb, spec in method.items():
            assert spec["security"] == [{"OAuth2PasswordBearer": []}]
            assert (
                client.request(verb, url.replace("{session_id}", "unknown")).status_code
                == 401
            )
    app.dependency_overrides[debug_sessions._require_debug_user] = lambda: (
        SimpleNamespace(id=1)
    )
    assert (
        client.post(path, json={"account_name": "test", "chat_id": "123"}).status_code
        == 422
    )
    created = client.post(
        path,
        json={"account_name": "test", "chat_id": 123, "template_id": template["id"]},
    )
    assert created.status_code == 201
    session = created.json()
    assert session["actions"][0]["wait_for_reply"] is True
    session_url = f"{path}/{session['id']}"
    assert client.get(f"{session_url}/export").json() == {
        "chat_id": 123,
        "actions": session["actions"],
    }
    click = {
        "action": 3,
        "text": "签到",
        "match_mode": "exact",
        "source_message_id": 11,
        "source_message_revision": "a" * 64,
        "source_button_index": 0,
    }
    for malformed in [
        {**click, "source_message_revision": None},
        {**click, "source_button_index": True},
        {**click, "source_button_index": -1},
    ]:
        invalid = client.put(
            f"{session_url}/actions",
            json={"version": session["version"], "actions": [malformed]},
        )
        assert invalid.status_code == 422
    updated = client.put(
        f"{session_url}/actions",
        json={"version": session["version"], "actions": [click]},
    )
    assert updated.status_code == 200
    assert updated.json()["actions"] == [click]
    assert client.get(f"{session_url}/export").json()["actions"] == [
        {"action": 3, "text": "签到", "match_mode": "exact", "button_index": 0}
    ]
    app.dependency_overrides[debug_sessions._require_debug_user] = lambda: (
        SimpleNamespace(id=2)
    )
    assert client.get(session_url).status_code == 404


@pytest.mark.asyncio
async def test_observation_after_failed_reply_can_pick_up_later_edit(
    db, tmp_path, monkeypatch
):
    client = BotClient()
    client.on_send = lambda app: app.messages.append(bot_message(11, "失败"))
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["成功"],
                    "semantic_result": {"mode": "off"},
                    "reply_failure_patterns": ["失败"],
                    "reply_timeout_seconds": 0.05,
                },
            ],
        ),
    )
    first = await execute_next(service, initial)
    assert first.last_result.replies[0].text == "失败"
    client.messages = [bot_message(11, "成功")]
    final = await execute_next(service, first, confirm=False)
    assert final.next_index == 1
    assert final.last_result.replies[0].text == "成功"
    assert final.last_result.operation_ids == first.last_result.operation_ids
    assert client.sent == ["/start"]


@pytest.mark.asyncio
async def test_delay_exports_native_steps_without_connecting(db):
    from backend.services.debug_actions import copied_actions, export_actions
    from tg_signer.config import SignChatV3
    from tg_signer.core.flow_models import ExecutionGraph

    service = DebugService(db)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {"action": "DELAY", "delay_seconds": 0},
                {"action": 1, "text": "/start", "wait_for_reply": True},
            ],
        ),
    )
    assert not initial.next_step.requires_confirmation
    final = await execute_next(service, initial, confirm=False)
    assert final.next_index == 1
    assert final.last_result.operation_ids == []
    script = export_actions(final.chat_id, final.actions)
    assert ExecutionGraph.compile(SignChatV3(chat_id=123, **script)) is not None
    copied = copied_actions(script)
    assert copied[0] == final.actions[0]
    assert copied[1]["text"] == "/start"
    assert copied[1]["wait_for_reply"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("range_config", "bounds", "samples"),
    [("1-3", (1, 3), (1.25, 2.75)), ("200-280", (200, 280), (220, 250))],
)
async def test_random_delay_card_samples_again_in_exported_flow(
    db, monkeypatch, range_config, bounds, samples
):
    from backend.services import debug_telegram
    from backend.services.debug_actions import copied_actions, export_actions
    from tg_signer.config import SignChatV3
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_models import ExecutionGraph

    service = DebugService(db)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[{"action": "DELAY", "delay_seconds": range_config}],
        ),
    )
    assert initial.actions == [{"action": "DELAY", "delay_seconds": range_config}]
    assert not initial.next_step.requires_confirmation
    sleep = AsyncMock()
    monkeypatch.setattr(debug_telegram, "asyncio", SimpleNamespace(sleep=sleep))
    sample = Mock(side_effect=samples)
    monkeypatch.setattr("random.uniform", sample)

    final = await execute_next(service, initial, confirm=False)
    assert final.next_index == 1
    assert final.last_result.status == "success"
    sleep.assert_awaited_once_with(samples[0])

    exported = export_actions(final.chat_id, final.actions)
    assert exported["steps"] == [
        {
            "step_id": "step_0",
            "node_type": "delay",
            "delay_seconds": range_config,
            "next_step_id": "COMPLETE",
        }
    ]
    assert copied_actions(exported) == initial.actions
    graph = ExecutionGraph.compile(SignChatV3(chat_id=123, **exported))
    assert graph.nodes["step_0"].timeout_seconds > bounds[1]
    monkeypatch.setattr(asyncio, "sleep", sleep)
    executor = AsyncMock()
    result = await PulseFlowEngine().run(graph, ScopedFlowContext(), executor)
    assert result["status"] == "success"
    executor.assert_not_awaited()
    assert sleep.await_args_list == [call(samples[0]), call(samples[1])]
    assert sample.call_args_list == [call(*bounds), call(*bounds)]


@pytest.mark.parametrize("invalid", ["", "1-invalid", "-1-2", "1-301", "1-inf"])
def test_invalid_random_delay_card_is_rejected(invalid):
    from backend.services.debug_actions import normalize_actions

    with pytest.raises(ValueError, match="动作 1 的配置无效"):
        normalize_actions([{"action": "DELAY", "delay_seconds": invalid}])


@pytest.mark.asyncio
async def test_connect_path_releases_account_lock_on_cancel_and_checks_identity(
    db, tmp_path, monkeypatch
):
    from backend.services import debug_telegram, sign_tasks
    from backend.utils.account_locks import get_account_lock

    class Client(BotClient):
        def __init__(self):
            super().__init__()
            self.me = SimpleNamespace(id=777)
            self.closed = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self.closed += 1

    client = Client()
    started = asyncio.Event()

    def configure_signer(self, **kwargs):
        self._account = kwargs["account"]
        self._workdir = kwargs["workdir"]
        self._gateway_spec = None
        self.context = self.ensure_ctx()
        self.app = client

    async def credentials(state):
        state.update(
            session_dir=tmp_path,
            proxy_dict=None,
            session_string=None,
            use_in_memory=True,
            api_id=1,
            api_hash="synthetic",
        )

    async def blocked_send(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        sign_tasks, "get_sign_task_service", lambda: SimpleNamespace(workdir=tmp_path)
    )
    monkeypatch.setattr(debug_telegram, "_runner_resolve_credentials", credentials)
    monkeypatch.setattr(debug_telegram.DebugSigner, "__init__", configure_signer)
    monkeypatch.setattr(client, "send_message", blocked_send)
    service = DebugService(db)
    request = DebugCreate(
        account_name="test", chat_id=123, actions=[{"action": 1, "text": "/start"}]
    )
    initial = service.create(1, request)
    lock = get_account_lock("test")
    pending = asyncio.create_task(execute_next(service, initial))
    await asyncio.wait_for(started.wait(), 2)
    assert lock.locked()
    running = service.get(1, initial.id)
    service.cancel(1, initial.id, DebugVersion(version=running.version))
    final = await asyncio.wait_for(pending, 2)
    assert final.status == "cancelled"
    assert final.last_result.status == "unknown"
    assert not lock.locked()
    assert client.closed == 1

    next_session = service.create(1, request)
    monkeypatch.setattr(
        debug_telegram, "get_account_storage_id", lambda account_name: "new-identity"
    )
    assert (await execute_next(service, next_session)).last_result.status == "failed"
    assert client.closed == 1


@pytest.mark.asyncio
async def test_peer_prewarm_keeps_numeric_target(db, tmp_path, monkeypatch):
    client = BotClient()
    client.on_send = lambda app: app.messages.append(bot_message(11, "OK"))
    history = client.get_chat_history
    warmed = False

    async def get_chat(username):
        nonlocal warmed
        assert username == "@demo_bot"
        warmed = True
        return SimpleNamespace(id=123)

    async def cold_history(chat_id, *, limit):
        if not warmed:
            raise errors.PeerIdInvalid()
        async for message in history(chat_id, limit=limit):
            yield message

    monkeypatch.setattr(client, "get_chat", get_chat, raising=False)
    monkeypatch.setattr(client, "get_chat_history", cold_history)
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[{"action": 1, "text": "/start"}],
            resolved_target={"username": "demo_bot"},
        ),
    )
    final = await execute_next(service, initial)
    assert warmed
    assert final.last_result.status == "success"
    assert final.last_result.replies[0].text == "OK"


@pytest.mark.asyncio
async def test_expired_observation_claim_preserves_confirmed_send(
    db, tmp_path, monkeypatch
):
    client = BotClient()
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["成功"],
                    "semantic_result": {"mode": "off"},
                    "reply_timeout_seconds": 0.02,
                },
            ],
        ),
    )
    first = await execute_next(service, initial)
    ids = first.last_result.operation_ids
    assert ids and first.next_step.retry_observation_only
    claim = service._claim(1, first.id, DebugExecute(version=first.version))
    from backend.infrastructure.persistence.debug_sessions import CLAIM_LEASE_SECONDS

    restarted = telegram_service(db, client, tmp_path, monkeypatch)
    now = [time() + CLAIM_LEASE_SECONDS + 1]
    restarted.store.clock = lambda: now[0]
    monkeypatch.setattr(
        "backend.infrastructure.persistence.debug_sessions.time", lambda: now[0]
    )
    recovered = restarted.get(1, claim.id)
    assert recovered.status == "unknown"
    assert recovered.last_result.operation_ids == ids
    resolved = restarted.resolve(
        1,
        claim.id,
        DebugResolve(
            version=recovered.version,
            disposition="not_applied",
        ),
    )
    assert resolved.next_step.retry_observation_only
    client.messages = [bot_message(11, "成功")]
    final = await execute_next(restarted, resolved, confirm=False)
    assert final.status == "paused" and final.next_index == 1
    assert final.last_result.operation_ids == ids
    assert client.sent == ["/start"]


def test_default_assist_previews_ai_side_effect():
    from backend.services.debug_actions import side_effects

    assert "call_ai" in side_effects({"action": 3})
    assert "call_ai" in side_effects({"action": 1, "wait_for_reply": True})
    assert "call_ai" not in side_effects(
        {"action": 3, "semantic_button": {"mode": "off"}}
    )


@pytest.mark.asyncio
async def test_builtin_ai_timeout_is_unknown_before_telegram_write(
    db, tmp_path, monkeypatch
):
    from backend.services.debug_telegram import DebugSigner

    async def timeout(*args, **kwargs):
        with db() as session:
            assert session.scalars(select(FlowOperationIntentModel.state)).all() == [
                "attempted"
            ]
        raise TimeoutError

    calculate = AsyncMock(side_effect=timeout)
    monkeypatch.setattr(
        DebugSigner,
        "get_ai_tools",
        lambda self: SimpleNamespace(
            default_model="test",
            calculate_problem=calculate,
        ),
    )
    client = BotClient()
    client.messages = [bot_message(1, "1+1")]
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1, DebugCreate(account_name="test", chat_id=123, actions=[{"action": 5}])
    )
    final = await execute_next(service, initial)
    assert final.status == "unknown"
    with pytest.raises(DebugConflict):
        await execute_next(service, final)
    calculate.assert_awaited_once()
    assert client.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_timeout", [False, True])
async def test_reply_assist_isolated_from_production(
    db, tmp_path, monkeypatch, provider_timeout
):
    import httpx

    from backend.services.debug_actions import compile_card
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
    from tg_signer.runtime import get_runtime_context
    from tg_signer.semantic import runtime_port
    from tg_signer.semantic.client import JevClient
    from tg_signer.semantic.service import SemanticService

    text = "Today’s token is already in your wallet"
    requests = []

    async def post(request):
        requests.append(request)
        if provider_timeout and len(requests) == 1:
            with db() as session:
                assert (
                    "attempted"
                    in session.scalars(select(FlowOperationIntentModel.state)).all()
                )
            raise httpx.ReadTimeout("synthetic timeout")
        return httpx.Response(
            200,
            json={
                "answers": {
                    "decision": {
                        "choice": "already_done",
                        "probabilities": {"already_done": 0.99, "failure": 0.01},
                    }
                }
            },
        )

    production = JevClient(api_key="synthetic", base_url="https://jev.example.test")
    semantic = SemanticService(
        production, max_calls_per_minute=1, record_callback=Mock()
    )
    observation = Mock()
    runtime = SimpleNamespace(service=semantic, record_observation=observation)
    monkeypatch.setattr(runtime_port, "_SEMANTIC_RUNTIME_PROVIDER", lambda: runtime)
    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as http:

        async def get_http(self):
            return http

        monkeypatch.setattr(JevClient, "_get_client", get_http)
        client = BotClient()
        client.on_send = lambda app: app.messages.append(bot_message(11, text))
        service = telegram_service(db, client, tmp_path, monkeypatch)
        initial = service.create(
            1,
            DebugCreate(
                account_name="test",
                chat_id=123,
                actions=[
                    {
                        "action": 1,
                        "text": "/start",
                        "wait_for_reply": True,
                        "reply_success_patterns": ["自定义成功规则"],
                        "reply_timeout_seconds": 1,
                    },
                ],
            ),
        )
        before = production.get_stats()
        telemetry = get_runtime_context().telemetry
        before_latency = telemetry.snapshot()["latency"].get("jev")
        debug = await execute_next(service, initial)
        assert len(requests) == 1
        assert production.get_stats() == before
        assert semantic._minute_window == []
        assert semantic._run_call_counts == {}
        assert telemetry.snapshot()["latency"].get("jev") == before_latency
        observation.assert_not_called()

        if provider_timeout:
            assert debug.status == "unknown"
            assert client.sent == ["/start"]
            with pytest.raises(DebugConflict):
                await execute_next(service, debug)
            assert len(requests) == 1
            resolved = service.resolve(
                1,
                debug.id,
                DebugResolve(
                    version=debug.version,
                    disposition="not_applied",
                ),
            )
            assert resolved.next_step.retry_observation_only
            assert resolved.next_step.side_effects == ["call_ai"]
            debug = await execute_next(service, resolved)
            assert debug.last_result.status == "failed"  # 独立的调试分钟额度已用完
        else:
            assert debug.last_result.status == "success"

        _, _, wait = compile_card(123, initial.actions[0], 0)
        bus = TelegramEventBus()
        await bus.publish(
            TelegramMessageEvent(
                event_id="",
                chat_id=123,
                message_thread_id=None,
                message_id=11,
                sender_id=None,
                event_type="NEW_MESSAGE",
                text=text,
                occurred_at=time(),
            )
        )
        outcome = await PulseFlowEngine()._run_wait_event_node(
            wait,
            ScopedFlowContext(system={"chat_id": 123}),
            bus,
        )
        assert outcome.status.value == "success"
        assert len(requests) == 2
        assert len(semantic._minute_window) == 1
        assert production.metrics.total_calls == 1
        if not provider_timeout:
            assert outcome.status.value == debug.last_result.status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second", "expected", "semantic_calls"),
    [
        ("确认完成", "明确拒绝", "success", []),
        ("确认完成", "另一条未匹配回复", "success", []),
        ("语义确认", "明确拒绝", "success", ["语义确认"]),
        ("确认完成且明确拒绝", "确认完成", "failed", []),
    ],
)
async def test_first_decisive_reply_wins_in_debug_and_production(
    db, tmp_path, monkeypatch, first, second, expected, semantic_calls
):
    from backend.services import debug_telegram
    from backend.services.debug_actions import compile_card
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
    from tg_signer.semantic import runtime_port
    from tg_signer.semantic.models import Decision

    async def evaluate(request, **kwargs):
        selected = "success" if request.state["text"] == "语义确认" else "failure"
        return Decision(status="ok", selected=selected, probabilities={selected: 1.0})

    semantic = AsyncMock(side_effect=evaluate)
    runtime = SimpleNamespace(
        service=SimpleNamespace(evaluate=semantic), record_observation=Mock()
    )
    monkeypatch.setattr(runtime_port, "_SEMANTIC_RUNTIME_PROVIDER", lambda: runtime)
    client = BotClient()
    client.on_send = lambda app: app.messages.extend(
        [bot_message(12, second), bot_message(11, first)]
    )
    service = telegram_service(db, client, tmp_path, monkeypatch)
    initial = service.create(
        1,
        DebugCreate(
            account_name="test",
            chat_id=123,
            actions=[
                {
                    "action": 1,
                    "text": "/start",
                    "wait_for_reply": True,
                    "reply_success_patterns": ["确认完成"],
                    "reply_failure_patterns": ["明确拒绝"],
                    "reply_timeout_seconds": 1,
                },
                {"action": 1, "text": "{{ prev.output }}"},
            ],
        ),
    )

    _, _, wait = compile_card(123, initial.actions[0], 0)
    bus = TelegramEventBus()
    for message_id, reply in enumerate((first, second), start=11):
        await bus.publish(
            TelegramMessageEvent(
                event_id="",
                chat_id=123,
                message_thread_id=None,
                message_id=message_id,
                sender_id=None,
                event_type="NEW_MESSAGE",
                text=reply,
                occurred_at=time(),
            )
        )
    production = await PulseFlowEngine()._run_wait_event_node(
        wait, ScopedFlowContext(system={"chat_id": 123}), bus
    )
    assert production.status.value == expected
    assert production.output_text == first
    assert [
        call.args[0].state["text"] for call in semantic.await_args_list
    ] == semantic_calls

    semantic.reset_mock()
    rule = Mock(wraps=debug_telegram._reply_outcome)
    monkeypatch.setattr(debug_telegram, "_reply_outcome", rule)
    debug = await execute_next(service, initial)
    assert debug.last_result.status == production.status.value
    with db() as session:
        flow = ScopedFlowContext.from_dict(
            session.get(DebugSessionModel, debug.id).checkpoint["flow"]
        )
    assert flow.last_output == flow.last_received_text == production.output_text
    assert flow.step_history[-1].output_text == production.output_text
    assert [reply.message_id for reply in debug.last_result.replies] == [11, 12]
    assert [reply.text for reply in debug.last_result.replies] == [first, second]
    assert [call.args[0] for call in rule.call_args_list] == ["", first]
    assert [
        call.args[0].state["text"] for call in semantic.await_args_list
    ] == semantic_calls
    if expected == "success":
        resumed = telegram_service(db, client, tmp_path, monkeypatch)
        next_step = await execute_next(resumed, debug)
        assert next_step.last_result.status == "success"
        assert client.sent == ["/start", first]
