from __future__ import annotations

import asyncio
import json
import unicodedata
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tg_signer import ai_tools
from tg_signer.ai_tools import ai_endpoint_fingerprint
from tg_signer.compat import ChatType, ParseMode, errors
from tg_signer.config import AiGroupReplyAction, SignChatV3, SupportAction
from tg_signer.core import UserSigner
from tg_signer.core.ai_group_reply import read_group_reply_state
from tg_signer.core.context import UserSignerWorkerContext
from tg_signer.core.flow_models import ExecutionGraph
from tg_signer.core.gateway.runtime import get_gateway_runtime
from tg_signer.core.kurigram_compat import managed_rpc_active
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    ReplaySideEffectBlockedError,
    current_operation,
    replay_mode_active,
)
from tg_signer.core.signer_actions import AiGroupReplyActionError
from tg_signer.pydantic_compat import model_dump, model_dump_json
from tg_signer.runtime.errors import is_retry_blocked

CHAT_ID = -100123456789
ACCOUNT = "reply-account"
QUOTE = "隐私文本，不应写入任务日志"
REPLY = "这是一条**纯文本**，不应用格式"
CONFIG = {
    "confirmed_provider": "openai",
    "confirmed_model": "test-model",
    "confirmed_endpoint_fingerprint": ai_endpoint_fingerprint({}),
    "confirmed_chat_id": CHAT_ID,
    "reply_requirement": "  回答中文  ",
    "remind_after_days": 25,
}


def test_group_reply_config():
    chat = SignChatV3(chat_id=CHAT_ID, actions=[{"action": 12, **CONFIG}])
    assert chat.requires_ai
    assert not chat.requires_ai_setup
    assert not chat.requires_updates
    assert isinstance(chat.actions[0], AiGroupReplyAction)
    assert chat.actions[0].action.desc == "AI 群聊回复"
    assert chat.actions[0].reply_requirement == "回答中文"
    assert SignChatV3(**model_dump(chat)).actions == chat.actions
    node = ExecutionGraph.compile(chat).nodes["step_0"]
    assert node.action_type == SupportAction.AI_GROUP_REPLY.name
    assert node.params["confirmed_chat_id"] == CHAT_ID
    assert (
        node.params["confirmed_endpoint_fingerprint"]
        == CONFIG["confirmed_endpoint_fingerprint"]
    )
    assert node.params["reply_requirement"] == "回答中文"
    assert AiGroupReplyAction(reply_requirement="  ").reply_requirement is None


def test_group_reply_graph_leaves_time_for_telegram(monkeypatch, chat):
    monkeypatch.setenv("SIGN_TASK_ACTION_TIMEOUT", "10")
    monkeypatch.setenv("SIGN_TASK_AI_ACTION_TIMEOUT", "60")
    assert ExecutionGraph.compile(chat).nodes["step_0"].timeout_seconds == 65


@pytest.mark.parametrize(
    "values",
    [
        {"reply_requirement": "x" * 501},
        {"remind_after_days": 0},
        {"remind_after_days": 366},
        {"remind_after_days": True},
        {"confirmed_chat_id": False},
    ],
)
def test_group_reply_invalid_config(values):
    with pytest.raises(ValueError):
        AiGroupReplyAction(**values)


@pytest.fixture
def signer(tmp_path, monkeypatch):
    runner = UserSigner.__new__(UserSigner)
    runner._workdir = tmp_path
    runner._account = ACCOUNT
    runner._skip_peer_warmup = True
    runner.context = UserSignerWorkerContext(
        sign_chats=defaultdict(list), chat_messages={}
    )
    runner.log = Mock()
    runner.choice = AsyncMock(return_value=(1, REPLY))
    runner.app = AsyncMock()
    group = SimpleNamespace(id=CHAT_ID, type=ChatType.SUPERGROUP, is_forum=False)
    runner.app.get_chat.return_value = group
    runner.original = SimpleNamespace(
        id=44,
        text=QUOTE,
        outgoing=False,
        from_user=SimpleNamespace(is_bot=False),
        empty=False,
        service=None,
        chat=group,
    )

    async def history(chat_id, limit):
        assert chat_id == CHAT_ID and limit == 20
        yield runner.original

    runner.app.get_chat_history = history
    runner.app.get_messages.return_value = runner.original

    async def send(*args, **kwargs):
        assert managed_rpc_active()
        assert runner.context.pulseflow_side_effect_started
        receipt = current_operation.get()
        if receipt:
            assert receipt.state == OperationAttemptState.ATTEMPTED
        return SimpleNamespace(id=45)

    runner.app.send_message.side_effect = send
    monkeypatch.setattr(
        ai_tools.OpenAIConfigManager,
        "resolve_reply_config",
        lambda self, **_: ai_tools.ResolvedReplyAIConfig(
            source="primary",
            config={"provider": "openai", "model": "test-model", "api_key": "fake"},
            raw_config={"provider": "openai", "model": "test-model", "api_key": "fake"},
            enabled=False,
        ),
    )
    monkeypatch.setattr(
        ai_tools,
        "AITools",
        lambda config: SimpleNamespace(
            choose_group_reply=runner.choice,
            group_reply_temperature=lambda: 0.75,
        ),
    )
    return runner


@pytest.fixture
def chat():
    return SignChatV3(
        chat_id=CHAT_ID, name="私群名称", actions=[{"action": 12, **CONFIG}]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["classic", "pulseflow"])
async def test_reply_once_with_managed_rpc(monkeypatch, signer, chat, engine):
    monkeypatch.setenv("PULSEFLOW_ENGINE_OVERRIDE", engine)
    signer.original.text = f"{QUOTE} 微信号：abcde12345 QQ:12345"
    await signer.sign_a_chat(chat)
    signer.choice.assert_awaited_once_with(
        [unicodedata.normalize("NFKC", QUOTE)], "回答中文"
    )
    signer.app.get_messages.assert_awaited_once_with(CHAT_ID, 44, replies=0)
    signer.app.send_message.assert_awaited_once_with(
        CHAT_ID, REPLY, reply_to_message_id=44, parse_mode=ParseMode.DISABLED
    )
    assert signer.context.pulseflow_side_effect_started
    assert "已发送" in str(signer.log.call_args_list)
    await signer.sign_a_chat(chat)
    assert not signer.context.pulseflow_side_effect_started
    assert signer.app.send_message.await_count == 1
    log = str(signer.log.call_args_list)
    assert "未满 25 天" in log
    assert "温度=0.75" in log
    assert f"[1] #44 {unicodedata.normalize('NFKC', QUOTE)}" in log
    assert REPLY in log
    signer.choice.assert_awaited_once()
    assert "abcde12345" not in log and "QQ:12345" not in log
    assert "回答中文" not in log
    assert chat.name not in log
    state = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
    assert state["last_success_at"]
    assert state["last_success_message_id"] == 45


@pytest.mark.asyncio
async def test_serialized_graph_resolves_confirmation_and_stable_account(signer, chat):
    stored = json.loads(model_dump_json(ExecutionGraph.compile(chat)))
    stored["nodes"]["step_0"]["metadata"] = {}
    restored = SignChatV3(chat_id=CHAT_ID, flow_graph=stored)
    assert restored.has_ai_group_reply
    signer._storage_account_id = "persistent-id"
    await signer.sign_a_chat(restored)
    signer._account = "renamed-account"
    await signer.sign_a_chat(restored)
    assert signer.app.send_message.await_count == 1
    state = read_group_reply_state(signer.workdir, "persistent-id", CHAT_ID)
    assert state["last_success_message_id"] == 45


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        {"confirmed_provider": "cloudflare"},
        {"confirmed_model": "other"},
        {"confirmed_endpoint_fingerprint": None},
        {"confirmed_endpoint_fingerprint": "old"},
        {"confirmed_chat_id": CHAT_ID - 1},
        {"confirmed_model": None},
    ],
)
async def test_confirm_before_read(signer, chat, changed):
    with pytest.raises(AiGroupReplyActionError, match="重新确认"):
        await signer.wait_for(chat, AiGroupReplyAction(**{**CONFIG, **changed}))
    signer.app.get_chat.assert_not_awaited()
    signer.choice.assert_not_awaited()
    signer.app.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("forum", "话题"),
        ("topic", "话题"),
        ("self", "自己"),
        ("ai_skip", "没有合适话题"),
        ("deleted", "不可回复"),
    ],
)
async def test_skip_without_side_effects(signer, chat, case, reason):
    if case == "forum":
        signer.app.get_chat.return_value.is_forum = True
    elif case == "topic":
        chat.message_thread_id = 1234
    elif case == "self":
        signer.original.outgoing = True
    elif case == "ai_skip":
        signer.choice.return_value = None
    elif case == "deleted":
        signer.app.get_messages.return_value = None
    assert await signer.wait_for(chat, chat.actions[0]) is True
    assert reason in str(signer.log.call_args_list)
    assert not signer.context.pulseflow_side_effect_started
    assert not (signer.workdir / "ai_group_reply").exists()
    signer.app.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "reason"),
    [("history", "群历史"), ("timeout", "超时"), ("invalid", "命令")],
)
async def test_failures_are_redacted(signer, chat, case, reason):
    raw_error_secret = "未脱敏异常敏感详情"
    if case == "history":
        signer.app.get_chat.side_effect = RuntimeError(raw_error_secret)
    elif case == "timeout":
        signer.choice.side_effect = TimeoutError(raw_error_secret)
    else:
        signer.choice.return_value = (1, "/hello")
    with pytest.raises(AiGroupReplyActionError, match=reason) as err:
        await signer.wait_for(chat, chat.actions[0])
    assert is_retry_blocked(err.value)
    assert raw_error_secret not in str(signer.log.call_args_list)
    signer.app.send_message.assert_not_awaited()
    assert not (signer.workdir / "ai_group_reply").exists()


@pytest.mark.asyncio
async def test_replay_never_invokes_ai_or_claims(signer, chat):
    token = replay_mode_active.set(True)
    try:
        with pytest.raises(ReplaySideEffectBlockedError):
            await signer.wait_for(chat, chat.actions[0])
    finally:
        replay_mode_active.reset(token)
    signer.app.get_chat.assert_not_awaited()
    signer.choice.assert_not_awaited()
    assert not (signer.workdir / "ai_group_reply").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["classic", "pulseflow"])
async def test_known_failures_are_not_reported_as_uncertain(
    signer, chat, monkeypatch, engine
):
    monkeypatch.setenv("PULSEFLOW_ENGINE_OVERRIDE", engine)
    signer.choice.side_effect = TimeoutError(QUOTE)
    result = await signer._run_config_chats(SimpleNamespace(chats=[chat]))
    assert result[0]["execution_status"] == "failed"
    assert result[0]["business_status"] == "failed"
    assert result[0]["failure_category"] == "ai_group_reply_failed"
    assert "AI 调用超时" in result[0]["error"]
    assert QUOTE not in result[0]["error"]


@pytest.mark.asyncio
async def test_send_flood_wait_records_cooldown_and_does_not_retry(signer, chat):
    signer.app.send_message.side_effect = errors.FloodWait(30)
    with pytest.raises(RuntimeError):
        await signer.sign_a_chat(chat)
    assert signer.app.send_message.await_count == 1
    limiter = get_gateway_runtime().rate_limiter
    assert limiter.remaining_cooldown(ACCOUNT) > 0
    assert not limiter.get_stats(ACCOUNT)["retries"]
    state = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
    assert state["handled"]["44"]["status"] == "pending"


@pytest.mark.asyncio
async def test_unknown_result_does_not_replay_after_restart(signer, chat, monkeypatch):
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "3")
    signer.app.send_message.side_effect = TimeoutError(REPLY)
    with pytest.raises(RuntimeError):
        await signer.sign_a_chat(chat)
    assert signer.app.send_message.await_count == 1
    assert REPLY not in str(signer.log.call_args_list)
    assert "发送结果不明" in str(signer.log.call_args_list)
    state = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
    assert state["handled"]["44"]["status"] == "pending"
    assert state["last_success_at"] is None
    signer.context = UserSignerWorkerContext(sign_chats={}, chat_messages={})
    await signer.sign_a_chat(chat)
    assert signer.app.send_message.await_count == 1


@pytest.mark.asyncio
async def test_overlapping_runs_claim_once(signer, chat):
    await asyncio.gather(*(signer.wait_for(chat, chat.actions[0]) for _ in range(2)))
    assert signer.app.send_message.await_count == 1


@pytest.mark.asyncio
async def test_group_reply_does_not_enter_task_history(signer, chat):
    from backend.services.sign_tasks import SignTaskService

    signer.context.sign_chats[CHAT_ID] = [chat]
    await signer.on_message(signer.app, signer.original)
    assert not signer.context.last_received_text
    config = {"chats": [model_dump(chat)]}
    svc = SignTaskService.__new__(SignTaskService)
    result = await svc._fetch_last_target_message_from_chat_history(signer, config)
    assert not result
    signer.app.__aenter__.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "cloudflare"])
@pytest.mark.parametrize("query", ["", "?tenant=original"])
async def test_changed_endpoint_blocks_execution_before_read(
    monkeypatch, signer, chat, provider, query
):
    old = {
        "provider": provider,
        "model": "test-model",
        "base_url": "https://old.example/v1" + query,
        "api_key": "first",
    }
    monkeypatch.setattr(
        ai_tools.OpenAIConfigManager,
        "resolve_reply_config",
        lambda self, **_: ai_tools.ResolvedReplyAIConfig(
            source="primary",
            config={
                **old,
                "base_url": "https://old.example/v1?tenant=other",
                "api_key": "second",
            },
            raw_config={
                **old,
                "base_url": "https://old.example/v1?tenant=other",
                "api_key": "second",
            },
            enabled=False,
        ),
    )
    chat.actions[0].confirmed_provider = provider
    chat.actions[0].confirmed_endpoint_fingerprint = ai_endpoint_fingerprint(old)
    with pytest.raises(AiGroupReplyActionError, match="重新确认"):
        await signer.wait_for(chat, chat.actions[0])
    signer.app.get_chat.assert_not_awaited()
    signer.choice.assert_not_awaited()
    signer.app.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_due_notification_only_after_unsent_attempt(signer, chat, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from tg_signer.core.ai_group_reply import edit_group_reply_state

    notify = AsyncMock()
    monkeypatch.setattr(signer, "_notify_group_reply_unsent", notify)
    await signer.sign_a_chat(chat)
    await signer.sign_a_chat(chat)
    notify.assert_not_awaited()
    signer.choice.assert_awaited_once()
    with edit_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID) as state:
        state["last_success_at"] = (
            datetime.now(timezone.utc) - timedelta(days=26)
        ).isoformat()
    signer.choice.return_value = None
    await signer.sign_a_chat(chat)
    notify.assert_awaited_once_with(CHAT_ID, "已跳过：AI 判断没有合适话题")
    signer.choice.side_effect = TimeoutError("private")
    with pytest.raises(AiGroupReplyActionError):
        await signer.wait_for(chat, AiGroupReplyAction(**CONFIG))
    assert notify.await_count == 2
    assert "超时" in notify.await_args.args[1]
    assert "private" not in notify.await_args.args[1]
    signer.choice.side_effect = None
    await signer.wait_for(chat, AiGroupReplyAction(**CONFIG))
    assert signer.choice.await_count == 4
    signer.app.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["sent", "crash", "unnoticed", "absent", "incomplete", "error", "other"]
)
async def test_reconcile_before_ai(signer, chat, outcome, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from tg_signer.core.ai_group_reply import (
        edit_group_reply_state,
        finish_pending_reply_notification,
        queue_pending_reply_notification,
    )

    notify = AsyncMock()

    async def queue(chat_id, reason, snapshot):
        queue_pending_reply_notification(
            signer.workdir, ACCOUNT, chat_id, snapshot, {"reason": reason}
        )
        state = read_group_reply_state(signer.workdir, ACCOUNT, chat_id)
        for key, notice in state.get("reply_notifications", {}).items():
            await notify(chat_id, notice["reason"])
            finish_pending_reply_notification(signer.workdir, ACCOUNT, chat_id, key)

    monkeypatch.setattr(signer, "_queue_group_reply_unknown_notification", queue)
    if outcome in ("crash", "unnoticed"):
        from tg_signer.core import ai_group_reply

        write = ai_group_reply.write_json_atomic

        def interrupt_confirmation(path, state):
            if state["last_success_message_id"] == 45:
                raise asyncio.CancelledError()
            write(path, state)

        signer.app.send_message.return_value = SimpleNamespace(id=45)
        with monkeypatch.context() as patch:
            patch.setattr(ai_group_reply, "write_json_atomic", interrupt_confirmation)
            with pytest.raises(asyncio.CancelledError):
                await signer.wait_for(chat, chat.actions[0])
        saved = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
        assert saved["handled"]["44"]["status"] == "pending"
        assert saved["last_success_message_id"] is None
    else:
        signer.app.send_message.side_effect = TimeoutError()
        with pytest.raises(RuntimeError):
            await signer.sign_a_chat(chat)
    if outcome in ("crash", "unnoticed"):
        notify.assert_not_awaited()
    else:
        notify.assert_awaited_once()
        assert "等待 25 天" in notify.await_args.args[1]
    notify.reset_mock()
    sent_at = datetime.now(timezone.utc) - timedelta(days=1)
    with edit_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID) as state:
        state["handled"]["44"]["at"] = (sent_at - timedelta(seconds=2)).isoformat()
    signer.original.date = sent_at - timedelta(hours=1)
    original_history = signer.app.get_chat_history

    async def search(chat_id, *, from_user, min_date, max_date, limit):
        assert chat_id == CHAT_ID and from_user == "me"
        assert min_date < sent_at < max_date
        if outcome in ("sent", "crash"):
            yield SimpleNamespace(
                id=45,
                chat=signer.original.chat,
                outgoing=True,
                date=sent_at,
                reply_to_message_id=44,
                text=REPLY,
            )

    signer.app.search_messages = search

    async def history(chat_id, limit=None, *, offset_date=None):
        if limit == 20:
            async for item in original_history(chat_id, limit):
                yield item
            return
        assert offset_date == sent_at + timedelta(seconds=298)
        if outcome == "error":
            raise TimeoutError(QUOTE)
        if outcome == "incomplete":
            return
        if outcome == "absent":
            for mid in range(550, 44, -1):
                yield SimpleNamespace(
                    id=mid,
                    chat=signer.original.chat,
                    date=sent_at,
                    from_user=SimpleNamespace(is_self=False),
                )
        if outcome == "other":
            yield SimpleNamespace(
                id=45,
                chat=signer.original.chat,
                outgoing=True,
                date=sent_at,
                reply_to_message_id=44,
                text="不同正文",
            )
        yield signer.original

    signer.app.get_chat_history = history
    signer.app.send_message.side_effect = None
    signer.app.send_message.return_value = SimpleNamespace(id=551, date=sent_at)
    await signer.wait_for(chat, chat.actions[0])
    state = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
    signer.choice.assert_awaited_once()
    signer.app.send_message.assert_awaited_once()
    if outcome in ("sent", "crash"):
        assert state["last_success_at"] == sent_at.isoformat()
        assert state["last_success_message_id"] == 45
        notify.assert_not_awaited()
        return

    assert state["handled"]["44"]["status"] == "pending"
    assert state["last_success_at"] is None
    if outcome == "unnoticed":
        notify.assert_awaited_once()
        assert "消息可能已被删除" in notify.await_args.args[1]
        notify.reset_mock()
    else:
        notify.assert_not_awaited()
    reason = str(signer.log.call_args.args[0])
    assert "等待 25 天" in reason
    assert (sent_at + timedelta(days=25, seconds=-2)).isoformat() in reason
    assert QUOTE not in reason
    signer.context = UserSignerWorkerContext(sign_chats={}, chat_messages={})
    await signer.wait_for(chat, chat.actions[0])
    notify.assert_not_awaited()
    signer.choice.assert_awaited_once()
    if outcome != "absent":
        return

    sent_at -= timedelta(days=25)
    with edit_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID) as state:
        state["handled"]["44"]["at"] = (sent_at - timedelta(seconds=2)).isoformat()
    signer.app.search_messages = search
    signer.original.id = 1000
    signer.app.send_message.return_value = SimpleNamespace(id=1001)
    await signer.wait_for(chat, chat.actions[0])
    assert signer.app.send_message.await_count == 2
    state = read_group_reply_state(signer.workdir, ACCOUNT, CHAT_ID)
    assert state["last_success_message_id"] == 1001
    assert state["handled"]["44"]["status"] == "unconfirmed"
