from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from tg_signer.compat import raw
from tg_signer.core.kurigram_compat import (
    cleanup_rpc_scope,
    connect_session_sqlite,
    get_invoke_diagnostics,
    managed_rpc_scope,
    patched_invoke,
    register_flood_wait_observer,
    reset_invoke_diagnostics,
)


class _FakeFloodWait(Exception):
    def __init__(self, value: float):
        super().__init__(f"FLOOD_WAIT_{value}")
        self.value = value


def test_backend_main_does_not_monkeypatch_global_sqlite3_connect(isolated_env):
    """后端入口不得再全局劫持 sqlite3.connect；会话超时由 Kurigram 适配层处理。"""
    import importlib

    before = sqlite3.connect
    importlib.import_module("backend.main")
    assert sqlite3.connect is before


def test_kurigram_compat_does_not_monkeypatch_global_sqlite3_connect(tmp_path):
    # Installing kurigram patches must NOT replace global sqlite3.connect
    from tg_signer.core.kurigram_compat import install_all_kurigram_patches

    before = sqlite3.connect
    install_all_kurigram_patches()
    assert sqlite3.connect is before
    assert sqlite3.connect is not connect_session_sqlite

    conn = connect_session_sqlite(str(tmp_path / "sess.sqlite"), timeout=1)
    try:
        assert conn is not None
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_patched_invoke_waits_full_flood_wait_instead_of_truncating_to_3s(
    monkeypatch,
):
    reset_invoke_diagnostics()
    monkeypatch.setenv("TG_UPDATES_MAX_RETRIES", "1")
    monkeypatch.setenv("TG_UPDATES_INVOKE_RETRIES", "3")
    monkeypatch.setenv("TG_UPDATES_MAX_FLOOD_WAIT_SECONDS", "30")

    observed: list[tuple[float, str]] = []
    register_flood_wait_observer(lambda sec, name: observed.append((sec, name)))
    slept: list[float] = []
    attempts = 0

    async def fake_sleep(sec: float):
        slept.append(sec)

    async def fake_invoke(_self, _query, *_args, **_kwargs):
        nonlocal attempts
        assert _kwargs["retries"] == 3
        attempts += 1
        if attempts == 1:
            raise _FakeFloodWait(12)
        return "recovered_updates"

    query = raw.functions.updates.GetChannelDifference(
        channel=MagicMock(), filter=MagicMock(), pts=5, limit=10, force=False
    )
    try:
        with (
            managed_rpc_scope(),
            patch(
                "tg_signer.core.kurigram_compat.asyncio.sleep", side_effect=fake_sleep
            ),
        ):
            res = await patched_invoke(MagicMock(), query, invoke_fn=fake_invoke)
        assert res == "recovered_updates"
        # Must wait the real 12s, NOT truncated to 3.0s
        assert slept == [12.0]
        assert observed == [(12.0, "GetChannelDifference")]
        diag = get_invoke_diagnostics()
        assert diag.flood_wait_events == 1
        assert diag.last_flood_wait_seconds == 12.0
    finally:
        register_flood_wait_observer(None)


@pytest.mark.asyncio
async def test_patched_invoke_propagates_long_flood_wait_without_forging_empty(
    monkeypatch,
):
    reset_invoke_diagnostics()
    monkeypatch.setenv("TG_UPDATES_MAX_RETRIES", "2")
    monkeypatch.setenv("TG_UPDATES_MAX_FLOOD_WAIT_SECONDS", "15")

    slept: list[float] = []

    async def fake_sleep(sec: float):
        slept.append(sec)

    async def fake_invoke(_self, _query, *_args, **_kwargs):
        raise _FakeFloodWait(120)

    query = raw.functions.updates.GetDifference(pts=10, date=1000, qts=0)
    with patch("tg_signer.core.kurigram_compat.asyncio.sleep", side_effect=fake_sleep):
        with pytest.raises(_FakeFloodWait, match="FLOOD_WAIT_120"):
            await patched_invoke(MagicMock(), query, invoke_fn=fake_invoke)

    # Long FloodWait > inline cap must NOT sleep/truncate and must NOT forge DifferenceEmpty
    assert slept == []
    diag = get_invoke_diagnostics()
    assert diag.flood_wait_events == 1
    assert diag.update_poll_failures == 1


@pytest.mark.asyncio
async def test_patched_invoke_never_forges_empty_updates_on_exhausted_timeout(
    monkeypatch,
):
    reset_invoke_diagnostics()
    monkeypatch.setenv("TG_UPDATES_MAX_RETRIES", "1")
    slept: list[float] = []

    async def fake_sleep(sec: float):
        slept.append(sec)

    async def fake_invoke(_self, _query, *_args, **_kwargs):
        raise asyncio.TimeoutError("dc timeout")

    query = raw.functions.updates.GetChannelDifference(
        channel=MagicMock(), filter=MagicMock(), pts=77, limit=10, force=False
    )
    with patch("tg_signer.core.kurigram_compat.asyncio.sleep", side_effect=fake_sleep):
        with pytest.raises(asyncio.TimeoutError, match="dc timeout"):
            await patched_invoke(MagicMock(), query, invoke_fn=fake_invoke)

    assert len(slept) == 1
    diag = get_invoke_diagnostics()
    assert diag.update_poll_failures == 1
    assert "dc timeout" in (diag.last_error or "")


def test_cleanup_protocol_debug_logs_hide_sensitive_envelopes(caplog):
    import logging

    from pyrogram.raw.core import Message, MsgContainer

    from tg_signer.compat import Session

    logger = logging.getLogger(Session.__module__)
    peer = raw.types.InputPeerUser(user_id=87654321, access_hash=98765432)
    dialog_query = raw.functions.messages.GetDialogs(
        offset_date=0, offset_id=0, offset_peer=peer, limit=100, hash=0
    )
    queries = [
        dialog_query,
        raw.functions.contacts.Block(id=peer),
        raw.functions.channels.LeaveChannel(
            channel=raw.types.InputChannel(channel_id=87654321, access_hash=98765432)
        ),
        raw.functions.messages.DeleteChatUser(
            chat_id=87654321, user_id=raw.types.InputUserSelf()
        ),
    ]
    dialog_data = {
        "dialogs": [],
        "messages": [
            raw.types.Message(
                id=1,
                peer_id=raw.types.PeerUser(user_id=87654321),
                date=0,
                message="synthetic-dialog-message",
            )
        ],
        "chats": [],
        "users": [peer],
    }
    replies = [
        raw.types.messages.Dialogs(**dialog_data),
        raw.types.messages.DialogsSlice(count=1, **dialog_data),
    ]

    with caplog.at_level(logging.DEBUG, logger=logger.name):
        for i, query in enumerate(queries, start=1):
            wrapped = raw.functions.InvokeWithoutUpdates(query=query)
            logger.debug("Sent: %s", Message(wrapped, i, 0, 0))
        for reply in replies:
            packet = Message(raw.types.RpcResult(req_msg_id=1, result=reply), 10, 0, 0)
            logger.debug("Received: %s", packet)
            logger.debug("Received: %s", Message(MsgContainer([packet]), 11, 0, 0))
        logger.debug(
            "Received: %s",
            Message(
                raw.types.RpcResult(
                    req_msg_id=3,
                    result=raw.types.Updates(
                        updates=[], users=[peer], chats=[], date=0, seq=1
                    ),
                ),
                12,
                0,
                0,
            ),
        )
        logger.debug("Sent: %s", Message(raw.functions.Ping(ping_id=21), 21, 0, 0))
        logger.debug(
            "Received: %s", Message(raw.types.Pong(msg_id=21, ping_id=21), 22, 0, 0)
        )
        with cleanup_rpc_scope():
            logger.debug(
                "Sent: %s",
                Message(
                    raw.functions.users.GetUsers(
                        id=[raw.types.InputUser(user_id=87654321, access_hash=98765432)]
                    ),
                    23,
                    0,
                    0,
                ),
            )
        logger.debug(
            "Received: %s",
            Message(
                raw.types.RpcResult(
                    req_msg_id=23, result=raw.types.UserEmpty(id=87654321)
                ),
                24,
                0,
                0,
            ),
        )
        logger.debug("Sent: %s", Message(raw.functions.users.GetUsers(id=[]), 25, 0, 0))
        logger.debug(
            "Received: %s",
            Message(
                raw.types.RpcResult(
                    req_msg_id=25, result=raw.types.UserEmpty(id=34567890)
                ),
                26,
                0,
                0,
            ),
        )
        logger.debug("Session already started")

    assert "synthetic-dialog-message" not in caplog.text
    assert "98765432" not in caplog.text
    assert "87654321" not in caplog.text
    assert "functions.Ping" in caplog.text
    assert "types.Pong" in caplog.text
    assert "functions.users.GetUsers" in caplog.text
    assert "34567890" in caplog.text
    assert "Session already started" in caplog.text
