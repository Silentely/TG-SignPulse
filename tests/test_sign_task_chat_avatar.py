from unittest.mock import AsyncMock, Mock

import pytest

from backend.services import avatar_cache, sign_task_chat_avatar


@pytest.fixture
def avatar_service(isolated_env, monkeypatch):
    from backend.core.config import get_settings

    download = AsyncMock()
    monkeypatch.setattr(
        "backend.services.telegram.get_telegram_service",
        lambda: Mock(download_chat_avatar=download),
    )
    monkeypatch.setattr(
        "backend.utils.tg_session.list_account_names",
        lambda: ["primary", "", "fallback", "fallback"],
    )
    directory = get_settings().resolve_workdir() / "avatars" / "chats"
    directory.mkdir(parents=True)
    return directory, download


@pytest.mark.asyncio
async def test_legacy_avatar_migrates_to_the_shared_cache(avatar_service):
    directory, download = avatar_service
    image = b"\xff\xd8\xfflegacy"
    (directory / "primary_42.jpg").write_bytes(image)

    assert await sign_task_chat_avatar.get_cached_chat_avatar("primary", 42) == image
    assert (directory / "chat_42.jpg").read_bytes() == image
    assert await sign_task_chat_avatar.get_cached_chat_avatar("other", 42) == image
    download.assert_not_awaited()


@pytest.mark.asyncio
async def test_avatar_falls_back_after_copy_and_download_errors(
    avatar_service, monkeypatch
):
    directory, download = avatar_service
    image = b"\xff\xd8\xfffallback"
    (directory / "primary_42.jpg").write_bytes(b"legacy")
    monkeypatch.setattr(
        sign_task_chat_avatar.shutil, "copy2", Mock(side_effect=OSError("no space"))
    )
    download.side_effect = [RuntimeError("temporary error"), image]

    assert await sign_task_chat_avatar.get_cached_chat_avatar("primary", 42) == image
    assert [call.args for call in download.await_args_list] == [
        ("primary", 42),
        ("fallback", 42),
    ]
    assert not (directory / "chat_42.no_avatar").exists()


@pytest.mark.asyncio
async def test_missing_avatar_is_cached_even_if_other_accounts_cannot_be_listed(
    avatar_service, monkeypatch
):
    directory, download = avatar_service
    monkeypatch.setattr(
        "backend.utils.tg_session.list_account_names", Mock(side_effect=OSError)
    )
    download.return_value = None

    assert await sign_task_chat_avatar.get_cached_chat_avatar("primary", 42) is None
    assert avatar_cache.marker_hits_no_avatar(directory / "chat_42.no_avatar")
    assert await sign_task_chat_avatar.get_cached_chat_avatar("primary", 42) is None
    download.assert_awaited_once_with("primary", 42)
