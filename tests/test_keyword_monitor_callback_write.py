import asyncio
import dataclasses
from unittest.mock import AsyncMock, Mock

import pytest
from pyrogram import errors, raw
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from backend.services.keyword_monitor import continue_actions as actions
from backend.services.keyword_monitor.runtime import KeywordMonitorService
from backend.utils.account_locks import get_account_lock
from tests.test_keyword_monitor_dedup import (
    _make_message,
    _make_rule,
    setup_file_monitor,
)
from tg_signer.core import client as pool
from tg_signer.core.gateway import runtime as gateway
from tg_signer.core.kurigram_compat import managed_rpc_active, patched_invoke

pytestmark = pytest.mark.asyncio


def keyboard(*labels):
    message = _make_message(text="code", id=101, chat_id=1001)
    message.reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=label) for label in labels]]
    )
    message.click = AsyncMock()
    return message


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        asyncio.TimeoutError(),
        errors.BotResponseTimeout(),
        OSError(),
        ValueError(),
        errors.FloodWait(10),
    ],
)
async def test_direct_callback_once(monkeypatch, error):
    monkeypatch.setattr(gateway, "is_gateway_enabled", lambda: False)
    service = KeywordMonitorService()
    client = AsyncMock()
    service._gateway_specs[client] = gateway.build_account_client_spec(
        "direct", api_id=12345, api_hash="hash"
    )
    client.request_callback_answer.side_effect = error
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(service, "_ensure_client_ready", AsyncMock())
    assert not await actions.request_callback_answer(service, client, 1, 2, b"x")
    client.request_callback_answer.assert_awaited_once_with(1, 2, callback_data=b"x")
    sleep.assert_not_awaited()
    service._ensure_client_ready.assert_not_awaited()
    if isinstance(error, errors.FloodWait):
        limiter = gateway.get_gateway_runtime().rate_limiter
        assert limiter.remaining_cooldown("direct") > 0
        limiter.clear_cooldown("direct")


@pytest.mark.parametrize("error", [TimeoutError(), ValueError("DATA_INVALID")])
@pytest.mark.parametrize("success", [True, False])
async def test_follow_up(monkeypatch, error, success):
    message = keyboard("A")
    client = AsyncMock()
    client.request_callback_answer.side_effect = error
    fallback = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "click_inline_button_unified", fallback)
    reply = _make_message(text="签到成功", id=102, chat_id=1001)
    history = AsyncMock(side_effect=[[message], [reply] if success else []])
    monkeypatch.setattr(actions, "load_recent_messages", history)
    assert (
        await actions.execute_continue_action(
            KeywordMonitorService(),
            client,
            1001,
            None,
            {"action": 3, "text": "A"},
            timeout=0.1,
        )
        is success
    )
    assert history.await_count == 2
    client.request_callback_answer.assert_awaited_once()
    fallback.assert_not_awaited()
    message.click.assert_not_awaited()


async def test_invalid_sequence(monkeypatch):
    service = KeywordMonitorService()
    message = keyboard("A", "B")
    client = AsyncMock()
    client.request_callback_answer.side_effect = ValueError("DATA_INVALID")
    monkeypatch.setattr(
        actions, "click_inline_button_unified", AsyncMock(return_value=False)
    )
    assert await actions.click_keyboard_sequence_result(
        service, client, 1001, None, ["A", "B"], message
    ) == (False, True)
    client.request_callback_answer.assert_awaited_once_with(
        1001, 101, callback_data="A"
    )
    client.request_callback_answer.reset_mock()
    history = AsyncMock(return_value=[message])
    monkeypatch.setattr(actions, "load_recent_messages", history)
    assert not await actions.execute_continue_action(
        service, client, 1001, None, {"action": 3, "text": "A -> B"}, timeout=1
    )
    history.assert_awaited_once()
    client.request_callback_answer.assert_awaited_once_with(
        1001, 101, callback_data="A"
    )
    actions.click_inline_button_unified.assert_not_awaited()


async def test_url_button(monkeypatch):
    fallback = AsyncMock(return_value=True)
    monkeypatch.setattr(actions, "click_inline_button_unified", fallback)
    assert await actions.click_inline_button(
        None,
        None,
        keyboard("A"),
        InlineKeyboardButton("url", url="https://example.org"),
    )
    fallback.assert_awaited_once()


@pytest.mark.parametrize("bound", [True, False])
async def test_callback_cooldown(tmp_path, monkeypatch, bound):
    service, _, opts, runtime = setup_file_monitor(tmp_path, monkeypatch, True)
    if not bound:
        monkeypatch.setattr(runtime, "ensure_binding", AsyncMock(return_value=None))
    limiter = runtime.rate_limiter
    monkeypatch.setattr(limiter, "_sleep", AsyncMock())
    sdk = AsyncMock(side_effect=errors.FloodWait(3600))
    states = []

    async def click(client, chat_id, message_id, callback_data):
        states.append((managed_rpc_active(), limiter.write_lock("acc").locked()))
        await patched_invoke(
            client,
            raw.functions.messages.GetBotCallbackAnswer(
                peer=raw.types.InputPeerSelf(), msg_id=message_id, data=callback_data
            ),
            invoke_fn=sdk,
            retries=10,
            sleep_threshold=10,
        )

    monkeypatch.setattr(pool.Client, "request_callback_answer", click)
    try:
        async with pool.get_client("acc", **opts) as client:
            service._gateway_specs[client] = gateway.build_account_client_spec(
                "acc", **opts
            )
            for _ in range(2):
                assert not await actions.request_callback_answer(
                    service, client, 1001, 101, b"A"
                )
                assert limiter.remaining_cooldown("acc") > 0
                assert not limiter.write_lock("acc").locked()
            assert states == [(True, True)]
            sdk.assert_awaited_once()
            assert sdk.await_args.kwargs == {
                "retries": 1,
                "sleep_threshold": 0,
                "retry_delay": 0,
            }
            limiter._sleep.assert_not_awaited()
    finally:
        await runtime.shutdown()


async def test_callback_sequences_do_not_interleave(tmp_path, monkeypatch):

    service, _, opts, runtime = setup_file_monitor(tmp_path, monkeypatch, True)
    first_step_done = asyncio.Event()
    resume_first = asyncio.Event()
    sequence_lock = get_account_lock("acc")
    write_lock = runtime.rate_limiter.write_lock("acc")
    sent = []

    async def click(client, chat_id, message_id, callback_data):
        assert sequence_lock.locked()
        assert write_lock.locked()
        assert managed_rpc_active()
        sent.append(callback_data)

    execute_step = actions.execute_continue_action

    async def pause_between_steps(
        service, client, chat_id, thread_id, action, **kwargs
    ):
        result = await execute_step(
            service, client, chat_id, thread_id, action, **kwargs
        )
        if action["text"] == "A1":
            assert not write_lock.locked()
            first_step_done.set()
            await resume_first.wait()
        return result

    monkeypatch.setattr(pool.Client, "get_chat", AsyncMock())
    monkeypatch.setattr(pool.Client, "request_callback_answer", click)
    monkeypatch.setattr(actions, "execute_continue_action", pause_between_steps)
    message = keyboard("A1", "A2", "B1", "B2")
    monkeypatch.setattr(
        actions, "load_recent_messages", AsyncMock(return_value=[message])
    )

    async def execute_rule(client, name):
        rule = dataclasses.replace(_make_rule(), task_name=name)
        rule.action["continue_actions"] = [
            {"action": 3, "text": f"{name}{step}", "delay": 0} for step in (1, 2)
        ]
        await service._execute_continue_actions(
            account_name="acc", client=client, rule=rule, message=message, variables={}
        )

    async with pool.get_client("acc", **opts) as client:
        service._gateway_specs[client] = gateway.build_account_client_spec(
            "acc", **opts
        )
        first = asyncio.create_task(execute_rule(client, "A"))
        tasks = [first]
        try:
            await asyncio.wait_for(first_step_done.wait(), 2)
            second = asyncio.create_task(execute_rule(client, "B"))
            tasks.append(second)
            await asyncio.sleep(0)
            assert sent == ["A1"]
            assert not second.done()
        finally:
            resume_first.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)

    assert sent == ["A1", "A2", "B1", "B2"]
    assert not sequence_lock.locked()
    await runtime.shutdown()


@pytest.mark.parametrize("error", [errors.FloodWait(10), OSError("offline")])
async def test_direct_sdk_budget(monkeypatch, error):
    monkeypatch.setattr(gateway, "is_gateway_enabled", lambda: False)
    service = KeywordMonitorService()
    client = AsyncMock()
    service._gateway_specs[client] = gateway.build_account_client_spec(
        "direct_sdk", api_id=12345, api_hash="hash"
    )
    sdk = AsyncMock(side_effect=error)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def click(chat_id, message_id, callback_data):
        return await patched_invoke(
            client,
            raw.functions.messages.GetBotCallbackAnswer(
                peer=raw.types.InputPeerSelf(), msg_id=message_id, data=callback_data
            ),
            invoke_fn=sdk,
            retries=10,
            sleep_threshold=10,
            retry_delay=1,
        )

    client.request_callback_answer.side_effect = click
    limiter = gateway.get_gateway_runtime().rate_limiter
    try:
        assert not await actions.request_callback_answer(service, client, 1, 2, b"x")
        client.request_callback_answer.assert_awaited_once()
        sdk.assert_awaited_once()
        assert sdk.await_args.kwargs == {
            "retries": 1,
            "sleep_threshold": 0,
            "retry_delay": 0,
        }
        sleep.assert_not_awaited()
        if isinstance(error, errors.FloodWait):
            assert limiter.remaining_cooldown("direct_sdk") > 0
    finally:
        limiter.clear_cooldown("direct_sdk")


async def test_callback_timeout_sdk_subclass(monkeypatch):
    class SDKTimeout(Exception):
        pass

    monkeypatch.setattr(errors, "BotResponseTimeout", SDKTimeout)
    assert actions._is_callback_timeout(SDKTimeout())
    monkeypatch.delattr(errors, "BotResponseTimeout")
    assert actions._is_callback_timeout(Exception("BOT_RESPONSE_TIMEOUT"))


@pytest.mark.parametrize(
    ("selected", "answers", "confirmed", "expected_buttons"),
    [
        ([1], [TimeoutError()], False, ["A"]),
        ([1, 1], [TimeoutError()], False, ["A"]),
        ([1, 2, 1], [TimeoutError(), True], True, ["A", "B"]),
        ([0, 1], [TimeoutError()], False, ["A"]),
        ([1, 3], [], False, []),
        ([1, -1], [], False, []),
        ([1, 2], [TimeoutError(), ValueError("DATA_INVALID")], False, ["A", "B"]),
        ([1, 2], [TimeoutError(), True], True, ["A", "B"]),
    ],
)
async def test_ai_inline_no_replay(
    monkeypatch, selected, answers, confirmed, expected_buttons, caplog
):
    service = KeywordMonitorService()
    client = AsyncMock()
    client.request_callback_answer.side_effect = answers
    message = keyboard("A", "B")
    message.photo = True
    rule = _make_rule()
    rule.action["continue_actions"] = [
        {"action": 4, "delay": 0},
        {"action": 1, "text": "done", "delay": 0},
    ]
    ai = AsyncMock()
    ai.default_model = "test"
    ai.choose_options_by_image.return_value = selected
    monkeypatch.setattr(actions, "get_ai_tools", lambda service: ai)
    monkeypatch.setattr(
        actions, "download_photo_bytes", AsyncMock(return_value=b"image")
    )
    history = AsyncMock(side_effect=[[message]])
    monkeypatch.setattr(actions, "load_recent_messages", history)
    log = Mock()
    monkeypatch.setattr(service, "_append_rule_log", log)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    await service._execute_continue_actions(
        account_name="acc", client=client, rule=rule, message=message, variables={}
    )

    history.assert_awaited_once()
    ai.choose_options_by_image.assert_awaited_once()
    assert [
        call.kwargs["callback_data"]
        for call in client.request_callback_answer.await_args_list
    ] == expected_buttons
    assert all(call.args != (0.5,) for call in sleep.await_args_list)
    if confirmed:
        client.send_message.assert_awaited_once()
    else:
        client.send_message.assert_not_awaited()
        assert any(
            isinstance(record.exc_info[1], actions.TerminalAIActionError)
            for record in caplog.records
            if record.exc_info
        )
        if expected_buttons:
            assert (
                "button click unconfirmed; aborted to prevent replay"
                in log.call_args.args[1]
            )
        else:
            assert "choose_options_by_image failed" in log.call_args.args[1]
