"""原子安全 Session 备份与重置服务测试。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import stat
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.services.account_session_recovery import (
    backup_and_reset_account_session,
    is_session_invalid_error,
)
from backend.utils import tg_session
from tg_signer.core import client as client_module


def _make_valid_session_string(user_id: int = 123456) -> str:
    packed = struct.pack(
        ">BI?256sQ?",
        2,
        12345,
        False,
        b"A" * 256,
        user_id,
        False,
    )
    return base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_is_session_invalid_error_ignores_transient_and_floodwait():
    """临时网络抖动/超时/FloodWait 绝不判定为会话作废。"""
    assert is_session_invalid_error(TimeoutError("connection timed out")) is False
    assert is_session_invalid_error(ConnectionError("network reset")) is False
    assert is_session_invalid_error(RuntimeError("FLOOD_WAIT_30")) is False
    assert (
        is_session_invalid_error(
            RuntimeError("Telegram says: [401 AUTH_KEY_UNREGISTERED]")
        )
        is True
    )
    assert (
        is_session_invalid_error(RuntimeError("Telegram says: [401 SESSION_REVOKED]"))
        is True
    )


@pytest.mark.asyncio
async def test_backup_and_reset_file_mode_archives_all_session_suffixes_with_0700_0600_perms(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """file 模式覆盖全部 _SESSION_SUFFIXES，校验 SHA256、0700/0600 权限，并清理原文件。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    account_name = "acc_file"

    suffix_payloads = {
        ".session": b"sqlite-main-payload-01",
        ".session-wal": b"sqlite-wal-payload-02",
        ".session-shm": b"sqlite-shm-payload-03",
        ".session-journal": b"sqlite-journal-payload-04",
    }
    expected_hashes: dict[str, str] = {}
    for suffix, payload in suffix_payloads.items():
        file_path = session_dir / f"{account_name}{suffix}"
        file_path.write_bytes(payload)
        expected_hashes[file_path.name] = hashlib.sha256(payload).hexdigest()

    caplog.set_level(logging.INFO, logger="backend.audit.account_session_recovery")
    with patch(
        "backend.services.account_session_recovery.close_client_by_name",
        new_callable=AsyncMock,
    ) as mock_close:
        result = await backup_and_reset_account_session(
            session_dir,
            account_name,
            session_mode="file",
            reason="SESSION_REVOKED",
            trigger="background",
        )

    mock_close.assert_awaited_once_with(account_name, workdir=session_dir, strict=True)
    assert result["backed_up"] is True
    assert result["partial_cleanup"] is False
    assert result["reason"] == "SESSION_REVOKED"
    backup_dir = Path(result["backup_dir"])
    assert backup_dir.is_dir()
    assert backup_dir.parent == session_dir / "session_backup"
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700

    for filename, expected_hash in expected_hashes.items():
        # 原文件已被清理
        assert not (session_dir / filename).exists()
        # 备份文件存在、SHA256 一致且权限为 0600
        archived = backup_dir / filename
        assert archived.is_file()
        assert _sha256(archived) == expected_hash
        assert stat.S_IMODE(archived.stat().st_mode) == 0o600

    # 校验清单存在且权限收敛
    manifest_path = backup_dir / "manifest.json"
    assert manifest_path.is_file()
    assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["account_name"] == account_name
    assert manifest["reason"] == "SESSION_REVOKED"
    assert manifest["trigger"] == "background"

    # 审计日志已记录且无临时目录残留
    assert any("account_session_reset" in rec.message for rec in caplog.records)
    leftover_tmp = [
        p
        for p in (session_dir / "session_backup").iterdir()
        if p.name.startswith(".tmp-")
    ]
    assert leftover_tmp == []


@pytest.mark.asyncio
async def test_backup_failure_aborts_without_deleting_original_session(tmp_path: Path):
    """模拟备份校验失败时，必须中止且原会话文件毫发无损。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    account_name = "acc_safe"
    orig_session = session_dir / f"{account_name}.session"
    orig_wal = session_dir / f"{account_name}.session-wal"
    orig_session.write_bytes(b"precious-session-bytes")
    orig_wal.write_bytes(b"precious-wal-bytes")

    with (
        patch(
            "backend.services.account_session_recovery.close_client_by_name",
            new_callable=AsyncMock,
        ),
        patch(
            "backend.services.account_session_recovery._verify_copied_file",
            side_effect=RuntimeError("simulated hash mismatch"),
        ),
    ):
        with pytest.raises(RuntimeError, match="simulated hash mismatch"):
            await backup_and_reset_account_session(
                session_dir,
                account_name,
                session_mode="file",
                reason="manual",
                trigger="manual",
            )

    # 原文件毫发无损
    assert orig_session.is_file()
    assert orig_session.read_bytes() == b"precious-session-bytes"
    assert orig_wal.is_file()
    assert orig_wal.read_bytes() == b"precious-wal-bytes"

    # 临时目录已清理，且无半成品备份目录
    backup_root = session_dir / "session_backup"
    if backup_root.exists():
        assert list(backup_root.iterdir()) == []


@pytest.mark.asyncio
async def test_string_mode_store_read_failure_preserves_session_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    account_name = "acc_read_failure"
    store_path = tmp_path / "accounts.json"
    store_path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(tg_session, "_account_store_path", lambda: store_path)
    session_file = tmp_path / f"{account_name}.session_string"
    session_file.write_text("session-secret", encoding="utf-8")

    with patch(
        "backend.services.account_session_recovery.close_client_by_name",
        new_callable=AsyncMock,
    ):
        with pytest.raises(RuntimeError, match="SESSION_STORE_READ_FAILED"):
            await backup_and_reset_account_session(
                tmp_path, account_name, session_mode="string"
            )

    assert store_path.read_text(encoding="utf-8") == "{"
    assert session_file.read_text(encoding="utf-8") == "session-secret"


@pytest.mark.asyncio
async def test_client_close_failure_aborts_before_reading_or_deleting_session(
    tmp_path: Path,
):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    account_name = "acc_close_failure"
    session_file = session_dir / f"{account_name}.session"
    session_file.write_bytes(b"session-data")

    client = SimpleNamespace(
        is_connected=True,
        is_initialized=False,
        disconnect=AsyncMock(side_effect=OSError("client is still active")),
    )
    key = str((session_dir / account_name).resolve())
    with patch.dict(client_module._CLIENT_INSTANCES, {key: client}):
        with pytest.raises(RuntimeError, match="SESSION_CLIENT_CLOSE_FAILED"):
            await backup_and_reset_account_session(
                session_dir, account_name, session_mode="file"
            )
        assert client_module._CLIENT_INSTANCES[key] is client

    client.disconnect.assert_awaited_once()
    assert session_file.read_bytes() == b"session-data"


@pytest.mark.asyncio
async def test_backup_and_reset_string_mode_clears_store_and_session_string_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """string 模式同时清理账号存储记录与 .session_string 文件，重置后不可复活，且审计不含明文。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    store_path = tmp_path / "accounts.json"
    monkeypatch.setattr(tg_session, "_account_store_path", lambda: store_path)
    tg_session._account_store_cache.clear()
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-for-session-recovery-32b")

    account_name = "acc_str"
    raw_session_string = _make_valid_session_string(user_id=987654)
    tg_session.set_account_session_string(account_name, raw_session_string)
    tg_session.save_session_string_file(session_dir, account_name, raw_session_string)

    assert (
        tg_session.load_account_session_string(
            account_name, session_dir=session_dir, session_mode="string"
        )
        == raw_session_string
    )

    caplog.set_level(logging.INFO, logger="backend.audit.account_session_recovery")
    with patch(
        "backend.services.account_session_recovery.close_client_by_name",
        new_callable=AsyncMock,
    ):
        result = await backup_and_reset_account_session(
            session_dir,
            account_name,
            session_mode="string",
            reason="AUTH_KEY_UNREGISTERED",
            trigger="login_auto_heal",
        )

    assert result["backed_up"] is True
    assert result["partial_cleanup"] is False
    backup_dir = Path(result["backup_dir"])
    assert backup_dir.is_dir()
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700

    # .session_string 文件与存储归档都在备份目录且权限为 0600
    archived_file = backup_dir / f"{account_name}.session_string"
    assert archived_file.is_file()
    assert stat.S_IMODE(archived_file.stat().st_mode) == 0o600
    archived_store = backup_dir / f"{account_name}.store_session_string"
    assert archived_store.is_file()
    assert stat.S_IMODE(archived_store.stat().st_mode) == 0o600

    # 原 .session_string 文件与存储记录均已清空，load_account_session_string 返回 None
    assert not tg_session.session_string_file_path(session_dir, account_name).exists()
    assert tg_session.get_account_session_string(account_name) is None
    assert (
        tg_session.load_account_session_string(
            account_name, session_dir=session_dir, session_mode="string"
        )
        is None
    )

    # 审计日志与 manifest 绝不包含明文 session_string
    for rec in caplog.records:
        assert raw_session_string not in rec.message
    manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
    assert raw_session_string not in manifest_text


@pytest.mark.asyncio
async def test_path_traversal_account_name_rejected_via_validate_storage_name(
    tmp_path: Path,
):
    """非法路径穿越账号名必须被 validate_storage_name 拒绝。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    for bad_name in ("../evil", "a/b", "a\\b", "..", "", "bad\x00name"):
        with pytest.raises(ValueError):
            await backup_and_reset_account_session(
                session_dir,
                bad_name,
                session_mode="file",
                reason="manual",
                trigger="manual",
            )
