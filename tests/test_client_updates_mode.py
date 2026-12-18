"""共享 Client 缓存切换 no_updates 模式的回归测试。"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from tg_signer.core import _CLIENT_INSTANCES, get_client
from tg_signer.core import client as client_module
from tg_signer.core.client import (
    _CLIENT_REFS,
    _PENDING_CLIENT_RETIRES,
    _await_pending_client_retires,
)


def _cleanup_key(key: str) -> None:
    _CLIENT_INSTANCES.pop(key, None)
    _CLIENT_REFS.pop(key, None)
    _PENDING_CLIENT_RETIRES.pop(key, None)


@pytest.mark.asyncio
async def test_connected_uninitialized_client_reuses_connection_and_updates_mode(
    tmp_path,
):
    """账号预检/保活遗留的已连接客户端应原地切换更新模式，而非继续无更新复用。"""
    name = f"updates_mode_{uuid.uuid4().hex[:8]}"
    keys_before = set(_CLIENT_INSTANCES)

    first = get_client(
        name=name,
        workdir=str(tmp_path),
        api_id=12345,
        api_hash="testhash",
        no_updates=True,
    )
    first.is_connected = True
    # 仅 connect() 过，尚未 initialize()（状态检查与保活路径的形态）
    first.is_initialized = False
    try:
        repaired = get_client(
            name=name,
            workdir=str(tmp_path),
            api_id=12345,
            api_hash="testhash",
            no_updates=False,
        )
        assert repaired is first
        assert repaired.no_updates is False
        assert repaired._tg_signpulse_no_updates is False

        restored = get_client(
            name=name,
            workdir=str(tmp_path),
            api_id=12345,
            api_hash="testhash",
            no_updates=True,
        )
        assert restored is first
        assert restored.no_updates is True
        assert restored._tg_signpulse_no_updates is True
    finally:
        first.is_connected = False
        first.is_initialized = False
        for key in list(_CLIENT_INSTANCES.keys()):
            if key not in keys_before:
                _cleanup_key(key)


@pytest.mark.asyncio
async def test_initialized_client_with_mismatched_updates_mode_is_recreated(
    tmp_path, monkeypatch
):
    """已启动分发器的旧客户端无法原地切换更新模式，应关闭并重建新客户端。"""
    name = f"updates_mode_init_{uuid.uuid4().hex[:8]}"
    keys_before = set(_CLIENT_INSTANCES)
    closed = []

    async def fake_close(client, timeout=5.0):
        closed.append(client)

    monkeypatch.setattr(client_module, "_safe_close_client", fake_close)

    old = get_client(
        name=name,
        workdir=str(tmp_path),
        api_id=12345,
        api_hash="testhash",
        no_updates=True,
    )
    old.is_connected = True
    old.is_initialized = True
    try:
        replacement = get_client(
            name=name,
            workdir=str(tmp_path),
            api_id=12345,
            api_hash="testhash",
            no_updates=False,
        )
        assert replacement is not old
        assert replacement.no_updates is False
        assert replacement._tg_signpulse_no_updates is False

        await _await_pending_client_retires(replacement.key)
        assert closed == [old]
    finally:
        old.is_connected = False
        old.is_initialized = False
        for key in list(_CLIENT_INSTANCES.keys()):
            if key not in keys_before:
                _cleanup_key(key)
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_shared_client_keeps_existing_mode_while_active_refs_exist(
    tmp_path, monkeypatch
):
    """仍有活跃引用时不得替换共享客户端，避免中断正在执行的任务。"""
    name = f"updates_mode_ref_{uuid.uuid4().hex[:8]}"
    keys_before = set(_CLIENT_INSTANCES)

    async def fake_close(client, timeout=5.0):
        raise AssertionError("不应回收仍被引用的客户端")

    monkeypatch.setattr(client_module, "_safe_close_client", fake_close)

    active = get_client(
        name=name,
        workdir=str(tmp_path),
        api_id=12345,
        api_hash="testhash",
        no_updates=True,
    )
    active.is_connected = True
    active.is_initialized = True
    _CLIENT_REFS[active.key] = 1
    try:
        reused = get_client(
            name=name,
            workdir=str(tmp_path),
            api_id=12345,
            api_hash="testhash",
            no_updates=False,
        )
        assert reused is active
        assert active.no_updates is True
    finally:
        active.is_connected = False
        active.is_initialized = False
        for key in list(_CLIENT_INSTANCES.keys()):
            if key not in keys_before:
                _cleanup_key(key)
        _CLIENT_REFS.pop(active.key, None)
