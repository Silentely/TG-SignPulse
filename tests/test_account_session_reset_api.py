"""账号会话手动重置 API、登录单次自愈与后台失效安全备份清理测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.sign_task_chats import cleanup_invalid_session_and_chat_cache
from backend.services.telegram.login_phone import TelegramPhoneLoginMixin
from backend.services.telegram.sessions import _login_sessions
from backend.utils import tg_session
from backend.utils.account_locks import AccountLockTimeout
from tests.test_api import _auth, _login, api_client, db  # noqa: F401


def test_manual_session_reset_endpoint_and_409_when_busy(api_client, db):  # noqa: F811
    """测试 POST /api/accounts/{account_name}/session/reset 成功、忙 409 与 404。"""
    token = _login(api_client)

    svc = MagicMock()
    svc.reset_account_session = AsyncMock(
        return_value={
            "ok": True,
            "backed_up": True,
            "backup_dir": "/tmp/sessions/session_backup/acc1-20261224T000000Z",
            "message": "会话已安全备份并重置，请重新登录",
        }
    )

    with patch("backend.api.routes.accounts.get_telegram_service", return_value=svc):
        resp = api_client.post(
            "/api/accounts/acc1/session/reset",
            headers=_auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["backed_up"] is True
        assert "session_backup" in body["backup_dir"]
        assert body["message"]

        # 账号忙（AccountLockTimeout） -> 409 ACCOUNT_BUSY
        svc.reset_account_session.side_effect = AccountLockTimeout("busy")
        busy_resp = api_client.post(
            "/api/accounts/acc1/session/reset",
            headers=_auth(token),
        )
        assert busy_resp.status_code == 409
        assert busy_resp.json()["detail"] == "ACCOUNT_BUSY"

        # 账号忙（assert_account_idle ValueError） -> 409 ACCOUNT_BUSY
        svc.reset_account_session.side_effect = ValueError(
            "ACCOUNT_BUSY: finish or cancel active runs before changing the account"
        )
        busy_resp2 = api_client.post(
            "/api/accounts/acc1/session/reset",
            headers=_auth(token),
        )
        assert busy_resp2.status_code == 409
        assert busy_resp2.json()["detail"] == "ACCOUNT_BUSY"

        # 账号不存在 -> 404
        svc.reset_account_session.side_effect = FileNotFoundError("账号不存在")
        missing_resp = api_client.post(
            "/api/accounts/no_such_acc/session/reset",
            headers=_auth(token),
        )
        assert missing_resp.status_code == 404


def test_login_start_route_exposes_session_reset_notice(api_client, db):  # noqa: F811
    """发码路由应透传可选的 session_reset_notice 字段。"""
    token = _login(api_client)
    svc = MagicMock()
    svc.start_login = AsyncMock(
        return_value={
            "phone_code_hash": "hash-123",
            "phone_number": "+8613800138000",
            "account_name": "acc1",
            "session_reset_notice": "检测到旧会话已失效，已自动备份并重置会话后重新发送验证码",
        }
    )

    with patch("backend.api.routes.accounts.get_telegram_service", return_value=svc):
        resp = api_client.post(
            "/api/accounts/login/start",
            json={
                "account_name": "acc1",
                "phone_number": "+8613800138000",
            },
            headers=_auth(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["phone_code_hash"] == "hash-123"
        assert "已自动备份并重置会话" in (body.get("session_reset_notice") or "")


class _DummyPhoneLoginService(TelegramPhoneLoginMixin):
    def __init__(self, session_dir: Path):
        self.session_dir = session_dir
        self._accounts_cache = None

    def _normalize_account_name(self, account_name: str) -> str:
        return account_name.strip()

    async def verify_account_proxy(self, account_name: str, proxy_dict=None) -> None:
        return None


@pytest.mark.asyncio
async def test_send_code_auto_resets_revoked_session_once_and_returns_notice(
    tmp_path: Path,
):
    """主动发码遇到作废会话时，最多自动备份重置 1 次并重试返回 session_reset_notice。"""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    account_name = "acc_auto_heal"
    phone = "+8613800138000"
    (session_dir / f"{account_name}.session").write_bytes(b"revoked-session-bytes")

    svc = _DummyPhoneLoginService(session_dir)

    client_1 = MagicMock()
    client_1.connect = AsyncMock()
    client_1.disconnect = AsyncMock()
    client_1.send_code = AsyncMock(
        side_effect=RuntimeError("Telegram says: [401 AUTH_KEY_UNREGISTERED]")
    )

    client_2 = MagicMock()
    client_2.connect = AsyncMock()
    client_2.disconnect = AsyncMock()
    client_2.send_code = AsyncMock(
        return_value=SimpleNamespace(phone_code_hash="recovered-hash-001")
    )

    fake_cfg_svc = MagicMock()
    fake_cfg_svc.get_telegram_config.return_value = {
        "api_id": 12345,
        "api_hash": "0123456789abcdef0123456789abcdef",
    }
    fake_cfg_svc.get_global_proxy.return_value = None
    fake_cfg_svc.require_proxy_for_telegram.return_value = False

    _login_sessions.clear()
    try:
        with (
            patch("pyrogram.Client", side_effect=[client_1, client_2]),
            patch("tg_signer.core.close_client_by_name", new_callable=AsyncMock),
            patch(
                "backend.services.config.get_config_service",
                return_value=fake_cfg_svc,
            ),
            patch(
                "backend.services.telegram.login_phone.get_session_mode",
                return_value="file",
            ),
            patch(
                "backend.services.telegram.login_phone.backup_and_reset_account_session",
                new_callable=AsyncMock,
                return_value={
                    "backed_up": True,
                    "backup_dir": str(session_dir / "session_backup" / "acc_auto_heal"),
                    "removed_files": [f"{account_name}.session"],
                    "partial_cleanup": False,
                    "reason": "AUTH_KEY_UNREGISTERED",
                },
            ) as mock_reset,
        ):
            result = await svc.start_login(account_name, phone)

        mock_reset.assert_awaited_once()
        assert result["phone_code_hash"] == "recovered-hash-001"
        assert result.get("session_reset_notice")
        assert client_1.send_code.await_count == 1
        assert client_2.send_code.await_count == 1
    finally:
        for key, item in list(_login_sessions.items()):
            lease = item.get("lock_lease")
            if lease is not None:
                lease.release()
            _login_sessions.pop(key, None)


@pytest.mark.asyncio
async def test_background_invalid_session_cleanup_backups_and_marks_needs_relogin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """后台失效清理必须走原子备份重置并标记 needs_relogin，绝不直接 delete_account 或伪重连。"""
    session_dir = tmp_path / "sessions"
    signs_dir = tmp_path / "signs"
    session_dir.mkdir(parents=True)
    account_name = "acc_bg_invalid"

    orig_session = session_dir / f"{account_name}.session"
    orig_session.write_bytes(b"bg-revoked-session-content")

    cache_dir = signs_dir / account_name
    cache_dir.mkdir(parents=True)
    cache_file = cache_dir / "chats_cache.json"
    cache_file.write_text('[{"id": 1001, "title": "Test"}]', encoding="utf-8")

    store_path = tmp_path / "accounts.json"
    monkeypatch.setattr(tg_session, "_account_store_path", lambda: store_path)
    tg_session._account_store_cache.clear()

    fake_tg_svc = MagicMock()
    fake_tg_svc.session_dir = session_dir
    fake_tg_svc.delete_account = AsyncMock()
    fake_tg_svc._accounts_cache = [{"name": account_name}]
    fake_tg_svc.invalidate_accounts_cache = MagicMock(
        side_effect=lambda: setattr(fake_tg_svc, "_accounts_cache", None)
    )

    with (
        patch(
            "backend.services.telegram.get_telegram_service",
            return_value=fake_tg_svc,
        ),
        patch(
            "backend.services.account_session_recovery.close_client_by_name",
            new_callable=AsyncMock,
        ),
        patch("backend.utils.tg_session.get_session_mode", return_value="file"),
    ):
        await cleanup_invalid_session_and_chat_cache(
            account_name,
            signs_dir=signs_dir,
        )

    # 绝不走 delete_account 直接 unlink
    fake_tg_svc.delete_account.assert_not_awaited()
    # 原 session 和 chats_cache 均已清理
    assert not orig_session.exists()
    assert not cache_file.exists()
    # 备份目录存在且保留了原文件
    backup_dirs = list((session_dir / "session_backup").glob(f"{account_name}-*"))
    assert len(backup_dirs) == 1
    assert (backup_dirs[0] / f"{account_name}.session").read_bytes() == (
        b"bg-revoked-session-content"
    )
    # 已标记 needs_relogin=True 且 status="invalid"
    st = tg_session.get_account_status(account_name)
    assert st["status"] == "invalid"
    assert st["needs_relogin"] is True
    fake_tg_svc.invalidate_accounts_cache.assert_called_once()
    assert fake_tg_svc._accounts_cache is None
