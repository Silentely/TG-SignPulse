"""同群组合 AI 群聊回复和后台监听时的回执隐私。"""

import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.services import sign_task_runner
from backend.services.sign_tasks import SignTaskService
from tg_signer.config import SignChatV3
from tg_signer.core import UserSigner
from tg_signer.core.context import UserSignerWorkerContext, chat_scope_key
from tg_signer.pydantic_compat import model_dump

PRIVATE_ID = -100987654321
PLAIN_ID = -100123456789
SECRET = "组合监听群内的私密原文"


@pytest.fixture
def private_runner():
    runner = UserSigner.__new__(UserSigner)
    runner.context = UserSignerWorkerContext(
        sign_chats=defaultdict(list), chat_messages={}
    )
    runner.app = AsyncMock()
    runner.log = Mock()
    runner._event_bus = SimpleNamespace(publish=AsyncMock())
    private_chat = SignChatV3(
        chat_id=PRIVATE_ID,
        actions=[{"action": 12}, {"action": 8, "keywords": ["签到"]}],
    )
    plain_chat = SignChatV3(chat_id=PLAIN_ID, actions=[{"action": 1, "text": "test"}])
    runner.context.sign_chats[PRIVATE_ID] = [private_chat]
    runner.context.sign_chats[PLAIN_ID] = [plain_chat]
    return runner, private_chat


def _message(chat_id, text, thread_id=None):
    return SimpleNamespace(
        id=42,
        chat=SimpleNamespace(id=chat_id),
        text=text,
        caption=None,
        outgoing=False,
        from_user=SimpleNamespace(id=7),
        message_thread_id=thread_id,
        reply_markup=None,
        entities=None,
        caption_entities=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("thread_id", [None, 12])
async def test_mixed_listener_keeps_cache_and_events_but_has_no_receipt_text(
    private_runner, thread_id
):
    runner, chat = private_runner
    assert chat.requires_updates
    msg = _message(PRIVATE_ID, SECRET, thread_id)
    await runner.on_message(runner.app, msg)
    assert not runner.context.last_received_text
    assert not runner.context.topic_last_received_text.get(
        chat_scope_key(PRIVATE_ID, thread_id)
    )
    assert runner.context.chat_messages[PRIVATE_ID][42] is msg
    await asyncio.gather(*runner._event_publish_tasks)
    runner._event_bus.publish.assert_awaited_once()
    assert runner._event_bus.publish.await_args.args[0].text == SECRET
    runner._log_received_target_message(msg)
    assert SECRET not in str(runner.log.call_args_list)

    await runner.on_message(runner.app, _message(PLAIN_ID, "普通群回执"))
    assert runner.context.last_received_text == "普通群回执"


@pytest.mark.asyncio
async def test_mixed_listener_history_details_exclude_private_text(private_runner):
    runner, chat = private_runner
    await runner.on_message(runner.app, _message(PRIVATE_ID, SECRET))
    runner.context.target_messages = [_message(PRIVATE_ID, SECRET)]
    svc = SignTaskService.__new__(SignTaskService)
    svc.get_active_log_lines = Mock(return_value=[])
    svc.append_active_log = Mock()
    svc._save_run_info = Mock()
    state = {
        "svc": svc,
        "signer": runner,
        "task_cfg": {"chats": [model_dump(chat)]},
        "task_key": "private",
        "task_name": "private",
        "account_name": "test",
        "success": True,
        "error_msg": "",
        "target_message": SECRET,
    }
    await sign_task_runner._runner_parse_reply(state)
    assert state["last_reply"] == ""
    await sign_task_runner._runner_fetch_target_message(state)
    assert not state.get("last_target_message")
    await sign_task_runner._runner_save_run_info(state)
    assert SECRET not in str(svc._save_run_info.call_args)
    assert SECRET not in str(svc.append_active_log.call_args_list)
    runner.app.__aenter__.assert_not_awaited()


@pytest.mark.asyncio
async def test_unscoped_log_cannot_backfill_private_receipt(private_runner):
    runner, chat = private_runner
    logs = [
        f"收到来自「私群」的消息: text: {SECRET}",
        f"任务对象最后一条消息: {SECRET}",
    ]
    svc = SignTaskService.__new__(SignTaskService)
    svc.get_active_log_lines = Mock(return_value=logs)
    svc.append_active_log = Mock()
    state = {
        "svc": svc,
        "signer": runner,
        "task_cfg": {"chats": [model_dump(chat)]},
        "task_key": "private",
        "success": True,
        "account_name": "test",
        "task_name": "private",
    }
    await sign_task_runner._runner_parse_reply(state)
    await sign_task_runner._runner_fetch_target_message(state)
    assert not state.get("last_reply")
    assert not state.get("last_target_message")
    svc.append_active_log.assert_not_called()
