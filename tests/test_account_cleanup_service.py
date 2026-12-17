"""账号手动清理的写锁、类型边界和不确定结果回归。"""

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pyrogram import Client, enums, errors, raw
from pyrogram.errors import RPCError

from backend.api.routes import account_cleanup
from backend.services.telegram.runtime import TelegramService
from backend.utils.account_locks import get_account_lock
from tg_signer.core import kurigram_compat
from tg_signer.core.gateway import runtime as gateway_runtime


class CleanupClient:
    is_connected = True
    in_memory = False
    session_string = None
    device_model = "SDK default"
    app_version = "SDK default"

    def __init__(self, peer):
        self.resolve_peer = AsyncMock(return_value=peer)
        self.invoke = AsyncMock(return_value=raw.types.UpdatesTooLong())
        self.exit_error = None
        self.me = SimpleNamespace(id=11)
        self.dialogs = []

    async def get_dialogs(self):
        for chat in self.dialogs:
            yield SimpleNamespace(chat=chat)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self.exit_error:
            raise self.exit_error


@pytest.fixture
def cleanup(tmp_path, monkeypatch):
    runtime = gateway_runtime.GatewayRuntime()
    monkeypatch.setattr(gateway_runtime, "is_bindable_client", lambda client: True)
    monkeypatch.setattr(gateway_runtime, "is_gateway_enabled", lambda: True)
    from backend.services.telegram import cleanup as module

    monkeypatch.setattr(module, "get_gateway_runtime", lambda: runtime)
    service = TelegramService()
    service.session_dir = tmp_path
    monkeypatch.setattr(service, "account_exists", lambda name: True)
    monkeypatch.setattr(service, "verify_account_proxy", AsyncMock())
    client = CleanupClient(raw.types.InputPeerChannel(channel_id=7, access_hash=9))
    monkeypatch.setattr(
        service, "_build_account_client", lambda *a, **kw: (client, None)
    )
    return service, client, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("peer", "target", "operation", "rpc_type"),
    [
        (
            raw.types.InputPeerChannel(channel_id=7, access_hash=9),
            -1000000000007,
            "leave_chat",
            raw.functions.channels.LeaveChannel,
        ),
        (
            raw.types.InputPeerChat(chat_id=7),
            -7,
            "leave_chat",
            raw.functions.messages.DeleteChatUser,
        ),
        (
            raw.types.InputPeerUser(user_id=7, access_hash=9),
            7,
            "block_user",
            raw.functions.contacts.Block,
        ),
    ],
)
async def test_cleanup_sends_single_rpc_without_history_deletion(
    cleanup, peer, target, operation, rpc_type
):
    service, client, _ = cleanup
    client.resolve_peer.return_value = peer
    if operation == "block_user":
        client.invoke.return_value = True
    result = await service.execute_cleanup_item("alpha", target, operation)
    assert result["status"] == "success"
    query = client.invoke.call_args.args[0]
    assert isinstance(query, rpc_type)
    assert not getattr(query, "revoke_history", False)
    assert client.invoke.call_args.kwargs["retries"] == 1
    assert client.invoke.call_args.kwargs["sleep_threshold"] == 0
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,target,peer",
    [
        ("leave_chat", 7, raw.types.InputPeerUser(user_id=7, access_hash=9)),
        ("block_user", -7, raw.types.InputPeerChat(chat_id=7)),
        ("leave_chat", -7, raw.types.InputPeerUser(user_id=7, access_hash=9)),
        ("block_user", 7, raw.types.InputPeerSelf()),
    ],
)
async def test_cleanup_rejects_incompatible_target(cleanup, operation, target, peer):
    service, client, _ = cleanup
    client.resolve_peer.return_value = peer
    result = await service.execute_cleanup_item("alpha", target, operation)
    assert result["status"] == "failed"
    assert result["code"] == "TARGET_TYPE_INVALID"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,target,error",
    [
        ("leave_chat", -7, errors.UserNotParticipant()),
        ("block_user", 7, errors.UserBlocked()),
    ],
)
async def test_cleanup_already_done_is_success(cleanup, operation, target, error):
    service, client, _ = cleanup
    if operation == "block_user":
        client.resolve_peer.return_value = raw.types.InputPeerUser(
            user_id=7, access_hash=9
        )
    client.invoke.side_effect = error
    result = await service.execute_cleanup_item("alpha", target, operation)
    assert result["status"] == "success"
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [errors.ChatAdminRequired(), errors.AuthKeyUnregistered()],
)
async def test_cleanup_permission_failures_are_explicit(cleanup, error):
    service, client, _ = cleanup
    client.invoke.side_effect = error
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "failed"
    assert result["code"] in {
        "PERMISSION_DENIED",
        "ACCOUNT_SESSION_INVALID",
        "TARGET_INVALID",
    }
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
async def test_cleanup_flood_wait_records_shared_cooldown_and_isolates_accounts(
    cleanup,
    monkeypatch,
):
    service, client, runtime = cleanup
    client.invoke.side_effect = errors.FloodWait(90)
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "cooldown"
    assert result["retry_after_seconds"] == 90
    assert runtime.rate_limiter.remaining_cooldown("alpha") > 0
    assert (await service.execute_cleanup_item("alpha", -8, "leave_chat"))[
        "status"
    ] == "cooldown"
    assert client.invoke.await_count == 1
    other_client = CleanupClient(raw.types.InputPeerChat(chat_id=7))
    monkeypatch.setattr(
        service, "_build_account_client", lambda *a, **kw: (other_client, None)
    )
    assert (await service.execute_cleanup_item("beta", -7, "leave_chat"))[
        "status"
    ] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("secret-token"),
        ConnectionResetError("secret-token"),
        RuntimeError("secret-token"),
    ],
)
async def test_cleanup_unknown_write_never_retries_or_exposes_exception(
    cleanup, failure
):
    service, client, _ = cleanup
    client.invoke.side_effect = failure
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "manual_review"
    assert "secret-token" not in str(result)
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
async def test_cleanup_unexpected_response_requires_manual_review(cleanup):
    service, client, _ = cleanup
    client.invoke.return_value = None
    assert (await service.execute_cleanup_item("alpha", -7, "leave_chat"))[
        "status"
    ] == "manual_review"


@pytest.mark.asyncio
async def test_cleanup_connection_failure_is_not_reported_as_sent(cleanup):
    service, client, _ = cleanup
    client.resolve_peer.side_effect = ConnectionError("secret")
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "failed"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_disconnect_failure_preserves_confirmed_result(cleanup):
    service, client, _ = cleanup
    client.exit_error = TimeoutError("secret")
    assert (await service.execute_cleanup_item("alpha", -7, "leave_chat"))[
        "status"
    ] == "success"


@pytest.mark.asyncio
async def test_cleanup_honors_account_and_gateway_write_locks(cleanup):
    service, client, runtime = cleanup
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_rpc(*args, **kwargs):
        entered.set()
        await release.wait()
        return raw.types.UpdatesTooLong()

    client.invoke.side_effect = hold_rpc
    first = asyncio.create_task(service.execute_cleanup_item("alpha", -7, "leave_chat"))
    await asyncio.wait_for(entered.wait(), 1)
    assert get_account_lock("alpha").locked()
    first_binding = runtime.binding_for_client(client)
    standard_spec = gateway_runtime.build_account_client_spec(
        "alpha", workdir=service.session_dir
    )
    regular_binding = await runtime.ensure_binding(client, standard_spec)
    assert regular_binding is first_binding
    actor = regular_binding.actor
    other_entered = asyncio.Event()

    async def other_write(active_client):
        other_entered.set()

    second = asyncio.create_task(actor.execute_write(other_write))
    await asyncio.sleep(0)
    assert not other_entered.is_set()
    release.set()
    assert (await first)["status"] == "success"
    await second
    assert other_entered.is_set()
    assert not get_account_lock("alpha").locked()


@pytest.mark.asyncio
async def test_cleanup_targets_uses_only_current_dialogs_without_self(cleanup):
    service, client, _ = cleanup
    client.dialogs = [
        SimpleNamespace(id=peer, title=title, type=SimpleNamespace(name=kind))
        for peer, title, kind in [
            (-7, "Group", "SUPERGROUP"),
            (8, "Bot", "BOT"),
            (9, "User", "PRIVATE"),
            (10, "Unsupported", "UNKNOWN"),
            (11, "Saved Messages", "PRIVATE"),
        ]
    ]
    targets = await service.list_cleanup_targets("alpha")
    assert [(item["id"], item["operation"]) for item in targets] == [
        (-7, "leave_chat"),
        (8, "block_user"),
        (9, "block_user"),
    ]
    client.invoke.assert_not_awaited()


def test_telegram_service_exposes_cleanup_entrypoints():
    assert callable(getattr(TelegramService, "execute_cleanup_item", None))
    assert callable(getattr(TelegramService, "list_cleanup_targets", None))


@pytest.mark.asyncio
async def test_cleanup_remote_user_blocking_us_is_not_idempotent_success(cleanup):
    service, client, _ = cleanup
    client.resolve_peer.return_value = raw.types.InputPeerUser(user_id=7, access_hash=9)
    client.invoke.side_effect = errors.UserIsBlocked()
    result = await service.execute_cleanup_item("alpha", 7, "block_user")
    assert result["status"] == "failed"


@pytest.mark.asyncio
async def test_cleanup_reuses_running_gateway_binding_without_reconfiguring_actor(
    cleanup, monkeypatch
):
    service, client, runtime = cleanup
    spec = gateway_runtime.build_account_client_spec(
        "alpha", workdir=service.session_dir
    )
    binding = await runtime.ensure_binding(client, spec)
    monkeypatch.setattr(
        runtime,
        "ensure_binding",
        AsyncMock(side_effect=AssertionError("must reuse existing binding")),
    )
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "success"
    assert runtime.binding_for_client(client) is binding


@pytest.mark.asyncio
async def test_cleanup_client_startup_flood_wait_records_cooldown(cleanup, monkeypatch):
    service, client, runtime = cleanup

    async def flooded_enter(self):
        raise errors.FloodWait(45)

    monkeypatch.setattr(CleanupClient, "__aenter__", flooded_enter)
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "cooldown"
    assert result["retry_after_seconds"] == 45
    assert runtime.rate_limiter.remaining_cooldown("alpha") > 0
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_total_deadline_marks_sent_rpc_unknown(cleanup, monkeypatch):
    from backend.services.telegram import cleanup as module

    service, client, _ = cleanup
    monkeypatch.setattr(module, "_CLEANUP_TIMEOUT_SECONDS", 0.03)

    async def delayed_rpc(*args, **kwargs):
        await asyncio.sleep(1)

    client.invoke.side_effect = delayed_rpc
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "manual_review"
    assert client.invoke.await_count == 1
    assert not get_account_lock("alpha").locked()


@pytest.mark.asyncio
async def test_cleanup_busy_account_never_sends_rpc(cleanup, monkeypatch):
    from backend.services.telegram import cleanup as module

    service, client, _ = cleanup
    monkeypatch.setattr(module, "_LOCK_TIMEOUT_SECONDS", 0.01)
    async with get_account_lock("alpha"):
        result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["code"] == "ACCOUNT_BUSY"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_unavailable_gateway_never_bypasses_write_lock(
    cleanup, monkeypatch
):
    service, client, runtime = cleanup
    monkeypatch.setattr(runtime, "ensure_binding", AsyncMock(return_value=None))
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["code"] == "GATEWAY_UNAVAILABLE"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing_peer",
    [
        errors.PeerIdInvalid(),
        errors.ChannelInvalid(),
        errors.ChannelPrivate(),
        errors.UserIdInvalid(),
    ],
)
async def test_cleanup_in_memory_resolves_peer_after_warming_current_dialogs(
    cleanup, missing_peer
):
    service, client, _ = cleanup
    client.in_memory = True
    client.dialogs = [SimpleNamespace(id=7)]
    client.resolve_peer.side_effect = [
        missing_peer,
        raw.types.InputPeerUser(user_id=7, access_hash=9),
    ]
    client.invoke.return_value = True
    result = await service.execute_cleanup_item("alpha", 7, "block_user")
    assert result["status"] == "success"
    assert client.resolve_peer.await_count == 2
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
async def test_cleanup_cannot_block_current_account_by_numeric_id(cleanup):
    service, client, _ = cleanup
    client.resolve_peer.return_value = raw.types.InputPeerUser(
        user_id=11, access_hash=9
    )
    result = await service.execute_cleanup_item("alpha", 11, "block_user")
    assert result["code"] == "TARGET_TYPE_INVALID"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_records_wrapped_startup_flood_wait(cleanup, monkeypatch):
    service, _, runtime = cleanup

    async def flooded_enter(self):
        raise ConnectionError("session check failed") from errors.FloodWait(47)

    monkeypatch.setattr(CleanupClient, "__aenter__", flooded_enter)
    result = await service.execute_cleanup_item("alpha", -7, "leave_chat")
    assert result["status"] == "cooldown"
    assert result["retry_after_seconds"] == 47
    assert runtime.rate_limiter.remaining_cooldown("alpha") > 0


@pytest.mark.asyncio
async def test_cleanup_forum_is_listed_and_uses_leave_channel(cleanup, monkeypatch):
    service, client, _ = cleanup
    monkeypatch.setattr(account_cleanup, "get_telegram_service", lambda: service)
    peer = client.resolve_peer.return_value
    forum = SimpleNamespace(
        id=-1000000000007, title="论坛群", type=enums.ChatType.FORUM
    )
    client.dialogs = [forum]

    targets = (await account_cleanup.list_cleanup_targets("alpha"))["targets"]
    assert targets == [
        {"id": forum.id, "title": "论坛群", "type": "forum", "operation": "leave_chat"}
    ]
    account_cleanup.CleanupTargetsResponse(targets=targets)
    result = await service.execute_cleanup_item("alpha", forum.id, "leave_chat")
    assert result["status"] == "success"
    query = client.invoke.call_args.args[0]
    assert isinstance(query, raw.functions.channels.LeaveChannel)
    assert query.channel is peer


@pytest.fixture
def dialog_flood(cleanup, monkeypatch):
    from backend.services.telegram import cleanup as module

    _, client, _ = cleanup
    attempts = []

    async def invoke_dialogs(client, query, **kwargs):
        assert isinstance(query, raw.functions.messages.GetDialogs)
        threshold = kwargs["sleep_threshold"]
        attempts.append(threshold)
        # 按锁定 SDK 的内联等待条件模拟 40 秒 FloodWait，缩短测试总时限。
        if threshold >= 40:
            await asyncio.Event().wait()
        raise errors.FloodWait(40)

    monkeypatch.setattr(module, "_CLEANUP_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(kurigram_compat, "_ORIGINAL_INVOKE", invoke_dialogs)
    client.get_dialogs = partial(Client.get_dialogs, client)
    client.invoke = partial(Client.invoke, client)
    return attempts


@pytest.mark.asyncio
async def test_cleanup_targets_dialog_flood_returns_429_and_records_cooldown(
    cleanup, dialog_flood, monkeypatch
):
    service, client, runtime = cleanup
    monkeypatch.setattr(account_cleanup, "get_telegram_service", lambda: service)

    with pytest.raises(HTTPException) as rejected:
        await account_cleanup.list_cleanup_targets("alpha")

    assert rejected.value.status_code == 429
    assert rejected.value.headers["Retry-After"] == "40"
    assert 39 < runtime.rate_limiter.remaining_cooldown("alpha") <= 40
    assert dialog_flood == [0]

    # 普通 SDK 会话读取仍使用自身阈值。
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(anext(client.get_dialogs()), timeout=0.01)
    assert dialog_flood == [0, 60]


@pytest.mark.asyncio
async def test_cleanup_peer_warmup_dialog_flood_returns_cooldown_before_write(
    cleanup, dialog_flood
):
    service, client, runtime = cleanup
    client.resolve_peer.side_effect = errors.PeerIdInvalid()

    result = await service.execute_cleanup_item("alpha", -1000000000007, "leave_chat")

    assert (result["status"], result["code"]) == ("cooldown", "FLOOD_WAIT")
    assert result["retry_after_seconds"] == 40
    assert 39 < runtime.rate_limiter.remaining_cooldown("alpha") <= 40
    assert dialog_flood == [0]


def raise_channel_private_406(query):
    RPCError.raise_it(
        raw.types.RpcError(error_code=406, error_message="CHANNEL_PRIVATE"),
        type(query),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["leave_chat", "block_user"])
async def test_cleanup_channel_private_406_after_rpc(cleanup, operation):
    service, client, _ = cleanup
    target = -1000000000007
    if operation == "block_user":
        target = 7
        client.resolve_peer.return_value = raw.types.InputPeerUser(
            user_id=7, access_hash=9
        )
    client.invoke.side_effect = lambda query, **kwargs: raise_channel_private_406(query)

    result = await service.execute_cleanup_item("alpha", target, operation)

    if operation == "leave_chat":
        assert (result["status"], result["code"]) == ("success", "ALREADY_LEFT")
    else:
        assert result["status"] == "failed"
    assert client.invoke.await_count == 1


@pytest.mark.asyncio
async def test_cleanup_channel_private_during_peer_resolution_is_not_already_left(
    cleanup,
):
    service, client, _ = cleanup
    with pytest.raises(errors.ChannelPrivate) as error:
        raise_channel_private_406(raw.functions.channels.GetChannels(id=[]))
    client.resolve_peer.side_effect = error.value

    result = await service.execute_cleanup_item("alpha", -1000000000007, "leave_chat")

    assert result["status"] == "failed"
    assert result["code"] != "ALREADY_LEFT"
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["targets", "peer_warmup"])
async def test_cleanup_preserves_dialog_flood_when_client_exit_times_out(
    cleanup, dialog_flood, monkeypatch, path
):
    service, client, runtime = cleanup
    cooldown_at_exit = []

    async def delayed_exit(self, *args):
        cooldown_at_exit.append(runtime.rate_limiter.remaining_cooldown("alpha"))
        await asyncio.Event().wait()

    monkeypatch.setattr(CleanupClient, "__aexit__", delayed_exit)
    monkeypatch.setattr(account_cleanup, "get_telegram_service", lambda: service)
    if path == "targets":
        with pytest.raises(HTTPException) as rejected:
            await account_cleanup.list_cleanup_targets("alpha")
        assert rejected.value.status_code == 429
        assert rejected.value.headers["Retry-After"] == "40"
    else:
        client.resolve_peer.side_effect = errors.PeerIdInvalid()
        result = await service.execute_cleanup_item(
            "alpha", -1000000000007, "leave_chat"
        )
        assert (result["status"], result["code"], result["retry_after_seconds"]) == (
            "cooldown",
            "FLOOD_WAIT",
            40,
        )
    assert len(cooldown_at_exit) == 1
    assert 39 < cooldown_at_exit[0] <= 40
    assert 39 < runtime.rate_limiter.remaining_cooldown("alpha") <= 40
    assert runtime.rate_limiter.get_stats("alpha")["flood_waits"] == 1
    assert dialog_flood == [0]
    assert not get_account_lock("alpha").locked()
