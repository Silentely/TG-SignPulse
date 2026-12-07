"""账户应用用例可独立执行，保留 API 使用的导入及资料更新语义。"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("as_text", [False, True])
async def test_import_routes_zip_to_tdata_and_forwards_options(as_text):
    from backend.services.account_session_import import import_account_session

    archive = b"PK\x03\x04test archive"
    payload = base64.b64encode(archive).decode() if as_text else archive
    service = SimpleNamespace(
        import_session=AsyncMock(),
        import_tdata_session=AsyncMock(return_value={"user_id": 7}),
    )
    assert await import_account_session(
        service,
        "alice",
        payload,
        tdata_password="archive pass",
        force=True,
        proxy="socks5://test.invalid:1234",
        api_id=123,
        api_hash="test hash",
    ) == {"user_id": 7}
    service.import_tdata_session.assert_awaited_once_with(
        account_name="alice",
        zip_payload=archive,
        password="archive pass",
        force=True,
        proxy="socks5://test.invalid:1234",
        api_id=123,
        api_hash="test hash",
    )
    service.import_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_preserves_non_zip_input():
    from backend.services.account_session_import import import_account_session

    service = SimpleNamespace(
        import_session=AsyncMock(return_value={"user_id": 9}),
        import_tdata_session=AsyncMock(),
    )
    assert await import_account_session(
        service, "alice", "test session", session_type="string"
    ) == {
        "user_id": 9,
    }
    service.import_session.assert_awaited_once_with(
        account_name="alice",
        payload="test session",
        session_type="string",
        force=False,
        proxy=None,
        api_id=None,
        api_hash=None,
    )
    service.import_tdata_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("payload", "raises"),
    [(b"123456", False), (b"1234567", True), ("12345678", False), ("123456789", True)],
)
def test_import_size_limit_preserves_wire_encoding_allowance(
    monkeypatch, payload, raises
):
    from backend.services import account_session_import as service

    monkeypatch.setattr(service, "MAX_SESSION_UPLOAD_SIZE", 6)
    if raises:
        with pytest.raises(service.SessionPayloadTooLarge, match="50MB"):
            service.validate_session_import("alice", payload)
    else:
        assert service.validate_session_import("alice", payload) == "alice"


@pytest.mark.asyncio
async def test_update_profile_refreshes_dispatch_after_rename(monkeypatch):
    from backend.services.account_profile import (
        resolve_profile_account_name,
        update_account_profile,
    )

    old, updated = {"name": "Alice"}, {"name": "bob", "remark": "new"}
    service = SimpleNamespace(
        list_accounts=Mock(side_effect=[[old], [updated]]),
        rename_account=AsyncMock(return_value="bob"),
    )
    save = Mock()
    sync = AsyncMock(side_effect=RuntimeError("scheduler offline"))
    restart = AsyncMock(side_effect=RuntimeError("monitor offline"))
    monkeypatch.setattr("backend.utils.tg_session.set_account_profile", save)
    monkeypatch.setattr("backend.scheduler.sync_jobs", sync)
    monkeypatch.setattr(
        "backend.services.keyword_monitor.get_keyword_monitor_service",
        lambda: SimpleNamespace(restart_from_tasks=restart),
    )
    actual_name = resolve_profile_account_name(service, "alice")
    result = await update_account_profile(
        service, actual_name, new_account_name=" bob ", remark="new"
    )
    assert result == updated
    service.rename_account.assert_awaited_once_with("Alice", "bob")
    save.assert_called_once_with(
        "bob",
        remark="new",
        proxy=None,
        tags=None,
        device_family=None,
        device_profile=None,
    )
    sync.assert_awaited_once()
    restart.assert_awaited_once()


@pytest.mark.asyncio
async def test_status_batch_preserves_order_and_continues_after_failure(monkeypatch):
    from backend.services.account_status import stream_account_statuses

    service = SimpleNamespace(
        list_accounts=Mock(
            return_value=[{"name": "alice"}, {"name": "bob"}, {"name": "alice"}]
        ),
        check_account_status=AsyncMock(
            side_effect=[RuntimeError("transient"), {"account_name": "bob", "ok": True}]
        ),
    )
    wait = AsyncMock()
    monkeypatch.setattr("backend.services.account_status.asyncio.sleep", wait)
    result = [item async for item in stream_account_statuses(service, [], 100)]
    assert [item["account_name"] for item in result] == ["alice", "bob"]
    assert result[0]["code"] == "STATUS_CHECK_FAILED"
    assert result[1]["ok"] is True
    assert [
        params.kwargs["timeout_seconds"]
        for params in service.check_account_status.await_args_list
    ] == [20.0, 20.0]
    wait.assert_awaited_once_with(0.15)


@pytest.mark.asyncio
async def test_cached_account_avatar_reuses_download_and_preserves_no_avatar_marker(
    monkeypatch, tmp_path
):
    from backend.services.avatar_cache import get_cached_account_avatar

    monkeypatch.setattr(
        "backend.core.config.get_settings",
        lambda: SimpleNamespace(resolve_workdir=lambda: tmp_path),
    )
    download = AsyncMock(return_value=b"avatar")
    assert await get_cached_account_avatar("alice", download) == b"avatar"
    assert await get_cached_account_avatar("alice", download) == b"avatar"
    download.assert_awaited_once()
    download.reset_mock(return_value=True)
    download.return_value = None
    assert await get_cached_account_avatar("bob", download) is None
    assert (tmp_path / "avatars" / "bob.no_avatar").is_file()
    assert await get_cached_account_avatar("bob", download) is None
    download.assert_awaited_once()


@pytest.mark.parametrize(
    ("account_name", "payload", "error"),
    [
        ("", b"abc", "account_name is required"),
        ("alice", "", "No session payload provided"),
        ("..", b"abc", "account_name cannot be"),
    ],
)
def test_import_rejects_missing_or_invalid_input(account_name, payload, error):
    from backend.services.account_session_import import validate_session_import

    with pytest.raises(ValueError, match=error):
        validate_session_import(account_name, payload)


@pytest.mark.asyncio
async def test_profile_busy_run_prevents_credential_writes(monkeypatch):
    from backend.services.account_profile import (
        AccountProfileBusy,
        update_account_profile,
    )

    service = SimpleNamespace(session_dir=None)
    write_credentials = Mock()
    monkeypatch.setattr("tg_signer.core.is_account_client_active", lambda *args: False)
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service",
        lambda: SimpleNamespace(_active_tasks={("alice", "daily"): True}),
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.apply_account_credential_update",
        write_credentials,
    )
    with pytest.raises(AccountProfileBusy, match="ACCOUNT_BUSY"):
        await update_account_profile(
            service,
            "alice",
            api_id=1,
            api_hash="hash",
            fields_set={"api_id", "api_hash"},
        )
    write_credentials.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_profile", [True, False])
async def test_profile_device_family_validates_custom_or_selects_default(
    monkeypatch, explicit_profile
):
    from backend.services.account_profile import update_account_profile

    service = SimpleNamespace(
        list_accounts=Mock(return_value=[{"name": "alice"}]), session_dir=None
    )
    save = Mock()
    profile = {"device_model": "Test", "device_family": "android"}
    validate = Mock(return_value=profile)
    choose = Mock(return_value=profile)
    monkeypatch.setattr("tg_signer.core.is_account_client_active", lambda *args: False)
    monkeypatch.setattr("backend.utils.tg_session.set_account_profile", save)
    monkeypatch.setattr(
        "backend.services.telegram.device_profiles.validate_device_profile", validate
    )
    monkeypatch.setattr(
        "backend.services.telegram.device_profiles.get_random_profile", choose
    )
    monkeypatch.setattr(
        "backend.services.keyword_monitor.get_keyword_monitor_service",
        lambda: SimpleNamespace(restart_from_tasks=AsyncMock()),
    )

    original = {"device_model": "Test"}
    await update_account_profile(
        service,
        "alice",
        device_family="android",
        device_profile=original if explicit_profile else None,
    )
    if explicit_profile:
        validate.assert_called_once_with(profile)
        choose.assert_not_called()
        assert original == {"device_model": "Test"}
    else:
        choose.assert_called_once_with("android")
        validate.assert_not_called()
    assert save.call_args.kwargs["device_family"] == "android"
    assert save.call_args.kwargs["device_profile"] == profile


@pytest.mark.asyncio
async def test_profile_credential_update_survives_client_close_failure(monkeypatch):
    from backend.services.account_profile import update_account_profile

    account = {"name": "alice", "needs_relogin": True}
    service = SimpleNamespace(
        list_accounts=Mock(return_value=[account]), session_dir=None
    )
    update = Mock()
    save = Mock()
    close = AsyncMock(side_effect=RuntimeError("client already gone"))
    monitor = AsyncMock()
    monkeypatch.setattr("tg_signer.core.close_client_by_name", close)
    monkeypatch.setattr("tg_signer.core.is_account_client_active", lambda *args: False)
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service", SimpleNamespace
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.apply_account_credential_update", update
    )
    monkeypatch.setattr("backend.utils.tg_session.set_account_profile", save)
    monkeypatch.setattr(
        "backend.services.keyword_monitor.get_keyword_monitor_service",
        lambda: SimpleNamespace(restart_from_tasks=monitor),
    )

    result = await update_account_profile(
        service, "alice", api_id=None, api_hash=None, fields_set={"api_id", "api_hash"}
    )
    assert result == account
    update.assert_called_once_with(
        "alice", api_id=None, api_hash=None, fields_set={"api_id", "api_hash"}
    )
    close.assert_awaited_once_with("alice", workdir=None)
    save.assert_called_once()
    monitor.assert_awaited_once()
