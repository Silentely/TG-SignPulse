from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from tg_signer.compat import raw
from tg_signer.core.kurigram_compat import (
    connect_session_sqlite,
    get_invoke_diagnostics,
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
    monkeypatch.setenv("TG_UPDATES_MAX_FLOOD_WAIT_SECONDS", "30")

    observed: list[tuple[float, str]] = []
    register_flood_wait_observer(lambda sec, name: observed.append((sec, name)))
    slept: list[float] = []
    attempts = 0

    async def fake_sleep(sec: float):
        slept.append(sec)

    async def fake_invoke(_self, _query, *_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _FakeFloodWait(12)
        return "recovered_updates"

    query = raw.functions.updates.GetChannelDifference(
        channel=MagicMock(), filter=MagicMock(), pts=5, limit=10, force=False
    )
    try:
        with patch(
            "tg_signer.core.kurigram_compat.asyncio.sleep", side_effect=fake_sleep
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
