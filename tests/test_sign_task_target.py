import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pyrogram import enums, errors

from backend.services.sign_task_target import (
    TargetResolutionError,
    parse_target,
    resolve_sign_task_target,
)
from tg_signer.core.peer_resolver import PeerResolveError, resolve_peer_id


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" 123 ", (123, None)),
        ("-1001234567890", (-1001234567890, None)),
        ("@ExampleBot", ("@ExampleBot", None)),
        ("t.me/ExampleBot/", ("@ExampleBot", None)),
        ("https://t.me/ExampleBot/?start=REF%2Dxxx", ("@ExampleBot", "REF-xxx")),
    ],
)
def test_parse_target(value, expected):
    assert parse_target(value) == expected


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("t.me/+AbCd", "TARGET_INVITE_LINK"),
        ("https://t.me/joinchat/AbCd", "TARGET_INVITE_LINK"),
        ("https://t.me/c/12/34", "TARGET_INVALID"),
        ("https://t.me.evil/ExampleBot", "TARGET_INVALID"),
        ("https://t.me/ExampleBot?start=abc%0Aevil", "TARGET_INVALID"),
        ("t.me/ExampleBot?start=a&start=b", "TARGET_INVALID"),
        ("t.me/ExampleBot?start=", "TARGET_INVALID"),
        ("@12345", "TARGET_INVALID"),
        ("0", "TARGET_INVALID"),
        ("9007199254740992", "TARGET_INVALID"),
        ("1099511627776", "TARGET_INVALID"),
    ],
)
def test_reject_invalid_targets(value, code):
    with pytest.raises(TargetResolutionError, match=code):
        parse_target(value)


@pytest.fixture
def client(monkeypatch):
    from backend.services import telegram

    client = MagicMock(
        get_chat=AsyncMock(),
        invoke=AsyncMock(),
    )
    client.__aenter__.return_value = client
    service = SimpleNamespace(
        account_exists=lambda name: name == "source",
        _build_account_client=lambda *_args, **_kwargs: (client, None),
        verify_account_proxy=AsyncMock(),
    )
    monkeypatch.setattr(telegram, "get_telegram_service", lambda: service)
    return client


@pytest.mark.asyncio
async def test_resolve_start_link_without_sending(client):
    from pyrogram.raw.types import PeerUser

    client.invoke.return_value = SimpleNamespace(peer=PeerUser(user_id=123))
    client.get_chat.return_value = SimpleNamespace(
        id=123, username="ExampleBot", type=enums.ChatType.BOT, first_name="Example"
    )
    result = await resolve_sign_task_target("source", "t.me/ExampleBot?start=REF-xxx")
    assert result == {
        "id": 123,
        "title": "Example",
        "username": "ExampleBot",
        "type": "bot",
        "start_command": "/start REF-xxx",
    }
    client.get_chat.assert_awaited_once_with(123)
    assert client.invoke.call_args.args[0].username == "ExampleBot"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (errors.AuthKeyUnregistered(), "ACCOUNT_SESSION_INVALID"),
        (errors.UserDeactivated(), "ACCOUNT_SESSION_INVALID"),
        (errors.AuthKeyDuplicated(), "ACCOUNT_SESSION_INVALID"),
        (errors.InputUserDeactivated(), "TARGET_INVALID"),
        (errors.UsernameNotOccupied(), "TARGET_INVALID"),
        (errors.ChannelPrivate(), "TARGET_INACCESSIBLE"),
        (TimeoutError(), "TARGET_TEMPORARY_ERROR"),
    ],
)
async def test_classifies_telegram_errors(client, error, code):
    client.invoke.side_effect = error
    with pytest.raises(TargetResolutionError, match=code):
        await resolve_sign_task_target("source", "@ExampleBot")


@pytest.mark.asyncio
async def test_missing_account_is_unauthenticated(client):
    with pytest.raises(TargetResolutionError, match="ACCOUNT_SESSION_INVALID"):
        await resolve_sign_task_target("missing", "@ExampleBot")
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["-123", "@ForbiddenGroup", "t.me/ForbiddenGroup"])
async def test_kurigram_chat_forbidden_is_inaccessible_before_save(client, target):
    from pyrogram import raw
    from pyrogram.types import Chat

    forbidden = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Forbidden Group")
    )
    client.get_chat.return_value = forbidden
    client.invoke.return_value = SimpleNamespace(peer=raw.types.PeerChat(chat_id=123))

    with pytest.raises(TargetResolutionError, match="TARGET_INACCESSIBLE"):
        await resolve_sign_task_target("source", target)


@pytest.mark.asyncio
async def test_numeric_target_skips_dialog_warmup_after_confirmed_ban(client):
    from pyrogram import raw
    from pyrogram.types import Chat

    forbidden = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Forbidden Group")
    )
    client.get_chat.side_effect = [forbidden, errors.PeerIdInvalid()]
    client._tg_signpulse_peers_warmed = False
    client.get_dialogs = AsyncMock(side_effect=TimeoutError)

    with pytest.raises(TargetResolutionError, match="TARGET_INACCESSIBLE"):
        await resolve_sign_task_target("source", "-123")
    client.get_dialogs.assert_not_called()


@pytest.mark.asyncio
async def test_forbidden_numeric_target_survives_total_lookup_deadline(
    client, monkeypatch
):
    from pyrogram import raw
    from pyrogram.types import Chat

    from backend.services import sign_task_target

    monkeypatch.setattr(sign_task_target, "_LOOKUP_TIMEOUT", 0.1)
    client.get_chat.return_value = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Forbidden Group")
    )
    client._tg_signpulse_peers_warmed = False

    async def stalled_dialogs(**kwargs):
        await asyncio.Event().wait()

    client.get_dialogs = AsyncMock(side_effect=stalled_dialogs)
    with pytest.raises(TargetResolutionError, match="TARGET_INACCESSIBLE"):
        await resolve_sign_task_target("source", "-123")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["-123", "@ForbiddenGroup", "t.me/ForbiddenGroup"])
async def test_forbidden_target_survives_client_exit_deadline(
    client, monkeypatch, target
):
    from pyrogram import raw
    from pyrogram.types import Chat

    from backend.services import sign_task_target

    monkeypatch.setattr(sign_task_target, "_LOOKUP_TIMEOUT", 0.1)
    client.get_chat.return_value = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Forbidden Group")
    )
    client.invoke.return_value = SimpleNamespace(peer=raw.types.PeerChat(chat_id=123))
    exit_cancelled = False

    async def stalled_exit(*_exc_info):
        nonlocal exit_cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            exit_cancelled = True
            raise

    client.__aexit__.side_effect = stalled_exit
    with pytest.raises(TargetResolutionError, match="TARGET_INACCESSIBLE"):
        await resolve_sign_task_target("source", target)
    client.get_chat.assert_awaited_once_with(-123)
    assert exit_cancelled


@pytest.mark.asyncio
async def test_kurigram_chat_forbidden_stops_shared_target_before_actions(monkeypatch):
    from contextlib import nullcontext

    from pyrogram import raw
    from pyrogram.types import Chat

    from tg_signer.config import SignChatV3
    from tg_signer.core.context import UserSignerWorkerContext
    from tg_signer.core.runtime import UserSigner

    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)
    monkeypatch.setattr(
        "tg_signer.core.signer_actions.simulate_typing_action",
        lambda *args, **kwargs: nullcontext(),
    )
    client = SimpleNamespace(
        get_chat=AsyncMock(),
        get_dialogs=AsyncMock(),
        get_users=AsyncMock(side_effect=errors.PeerIdInvalid()),
    )
    client.get_chat.return_value = await Chat._parse_chat_chat(
        client, raw.types.ChatForbidden(id=123, title="Forbidden Group")
    )
    signer = UserSigner.__new__(UserSigner)
    signer._account = "second"
    signer.app = client
    signer.context = UserSignerWorkerContext(sign_chats={}, chat_messages={})
    signer._chat_state_snapshot = AsyncMock(return_value={})
    signer._maybe_stop_after_send = AsyncMock()
    signer.send_message = AsyncMock(return_value=True)
    signer.log = MagicMock()
    chat = SignChatV3(
        chat_id=-123,
        resolved_target={"username": "ForbiddenGroup"},
        actions=[{"action": 1, "text": "/start REF-xxx"}],
        execution_engine="v4",
    )

    with pytest.raises(RuntimeError, match="当前账号无法访问已确认目标 chat_id=-123"):
        await signer.sign_a_chat(chat)
    signer.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_numeric_resolution_warms_each_session_and_checks_username():
    client = SimpleNamespace(
        get_chat=AsyncMock(
            side_effect=[errors.PeerIdInvalid(), SimpleNamespace(id=123)]
        ),
    )
    result = await resolve_peer_id(client, 123, username="ExampleBot", exact_id=True)
    assert result.chat_id == 123
    assert [call.args for call in client.get_chat.await_args_list] == [
        (123,),
        ("@ExampleBot",),
    ]

    async def dialogs(*, limit):
        for dialog in ():
            yield dialog

    client.get_dialogs = dialogs
    client.get_users = AsyncMock(side_effect=errors.PeerIdInvalid())
    client.get_chat = AsyncMock(
        side_effect=[
            errors.PeerIdInvalid(),
            SimpleNamespace(id=456),
            errors.PeerIdInvalid(),
        ]
    )
    with pytest.raises(PeerResolveError, match="无法解析 chat_id=123"):
        await resolve_peer_id(client, 123, username="ExampleBot", exact_id=True)
    assert all(call.args != (456,) for call in client.get_chat.await_args_list)


@pytest.mark.asyncio
async def test_shared_target_runs_with_numeric_id_only_for_reachable_account(
    monkeypatch,
):
    from contextlib import nullcontext

    from backend.api.routes.sign_tasks_v2 import ChatConfig
    from tg_signer.config import SignChatV3
    from tg_signer.core.context import UserSignerWorkerContext
    from tg_signer.core.runtime import UserSigner

    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)
    monkeypatch.setattr(
        "tg_signer.core.signer_actions.simulate_typing_action",
        lambda *args, **kwargs: nullcontext(),
    )
    saved = ChatConfig(
        chat_id=123,
        resolved_target={"username": "ExampleBot"},
        source_account="source",
        actions=[{"action": 1, "text": "/start REF-xxx"}],
        execution_engine="v4",
    ).dict()
    chat = SignChatV3(**saved)

    async def no_dialogs(*, limit):
        for dialog in ():
            yield dialog

    def make_signer(account, get_chat):
        signer = UserSigner.__new__(UserSigner)
        signer._account = account
        signer.app = SimpleNamespace(
            get_chat=get_chat,
            get_dialogs=no_dialogs,
            get_users=AsyncMock(side_effect=errors.PeerIdInvalid()),
        )
        signer.context = UserSignerWorkerContext(sign_chats={}, chat_messages={})
        signer._chat_state_snapshot = AsyncMock(return_value={})
        signer._maybe_stop_after_send = AsyncMock()
        signer.send_message = AsyncMock(return_value=True)
        signer.log = MagicMock()
        return signer

    reachable = make_signer(
        "second",
        AsyncMock(side_effect=[errors.PeerIdInvalid(), SimpleNamespace(id=123)]),
    )
    assert await reachable.sign_a_chat(chat)
    reachable.send_message.assert_awaited_once_with(123, "/start REF-xxx", None)
    assert chat.chat_id == 123

    inaccessible = make_signer(
        "third",
        AsyncMock(side_effect=errors.ChannelPrivate()),
    )
    with pytest.raises(RuntimeError, match="无法解析 chat_id=123"):
        await inaccessible.sign_a_chat(chat)
    inaccessible.send_message.assert_not_awaited()
    assert chat.chat_id == 123
