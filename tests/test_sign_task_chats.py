"""sign_task_chats 纯函数测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.services.sign_task_chats import (
    empty_chat_search_page,
    load_chats_cache_file,
    map_pyrogram_chat,
    save_chats_cache_file,
    search_chats_in_cache,
)


def test_empty_page_clamps_limit():
    page = empty_chat_search_page(limit=0, offset=-3)
    assert page["limit"] == 1
    assert page["offset"] == 0
    assert page["items"] == []


def test_search_by_title_and_username():
    data = [
        {"id": 1, "title": "签到群", "username": "checkin"},
        {"id": 2, "title": "Other", "username": "foo"},
    ]
    res = search_chats_in_cache(data, "签到", limit=10, offset=0)
    assert res["total"] == 1
    assert res["items"][0]["id"] == 1
    res2 = search_chats_in_cache(data, "FOO", limit=10, offset=0)
    assert res2["total"] == 1
    assert res2["items"][0]["id"] == 2


def test_search_by_numeric_id():
    data = [
        {"id": -100123, "title": "A", "username": None},
        {"id": 42, "title": "B", "username": None},
    ]
    res = search_chats_in_cache(data, "-100", limit=10, offset=0)
    assert res["total"] == 1
    assert res["items"][0]["id"] == -100123
    res2 = search_chats_in_cache(data, "42", limit=10, offset=0)
    assert res2["total"] == 1


def test_numeric_search_tolerates_non_string_cache_fields():
    data = [{"id": None, "title": 123, "username": None}]
    res = search_chats_in_cache(data, "123")
    assert res["total"] == 1


def test_search_pagination_and_empty_query():
    data = [{"id": i, "title": f"t{i}", "username": None} for i in range(5)]
    res = search_chats_in_cache(data, "", limit=2, offset=2)
    assert res["total"] == 5
    assert [c["id"] for c in res["items"]] == [2, 3]


def test_search_invalid_data_returns_empty():
    res = search_chats_in_cache({"not": "list"}, "x", limit=5, offset=0)
    assert res["total"] == 0
    assert res["items"] == []


def test_map_pyrogram_chat():
    chat = SimpleNamespace(
        id=99,
        title="Hello",
        username="hello",
        type=SimpleNamespace(name="SUPERGROUP"),
        first_name=None,
    )
    mapped = map_pyrogram_chat(chat)
    assert mapped == {
        "id": 99,
        "title": "Hello",
        "username": "hello",
        "type": "supergroup",
    }
    assert map_pyrogram_chat(None) is None
    assert map_pyrogram_chat(SimpleNamespace(id=None)) is None


def test_resolve_telegram_api_credentials():
    from backend.services.telegram.credentials import resolve_telegram_api_credentials

    api_id, api_hash = resolve_telegram_api_credentials(
        {"api_id": "123", "api_hash": " abc "},
    )
    assert api_id == 123
    assert api_hash == "abc"
    # 未配置面板/环境变量时回退内置默认对
    default_id, default_hash = resolve_telegram_api_credentials({})
    assert default_id == 611335
    assert default_hash == "d524b414d21f4d37f08684c1df41ac9c"


@pytest.mark.parametrize(
    ("tg_config", "env_id", "env_hash", "expected"),
    [
        # 完整 env 对优先于面板配置
        ({"api_id": "111", "api_hash": "cfg"}, "222", "env", (222, "env")),
        # int 型 api_id 原样可用，返回类型统一为 (int, str)
        ({"api_id": 42, "api_hash": "h"}, None, None, (42, "h")),
        # env 为纯空白字符串时视为未配置，平滑回退到面板对
        ({"api_id": "111", "api_hash": "cfg"}, "   ", "   ", (111, "cfg")),
    ],
)
def test_resolve_telegram_api_credentials_precedence(
    tg_config, env_id, env_hash, expected
):
    from backend.services.telegram.credentials import resolve_telegram_api_credentials

    assert (
        resolve_telegram_api_credentials(
            tg_config, env_api_id=env_id, env_api_hash=env_hash
        )
        == expected
    )


@pytest.mark.parametrize(
    ("tg_config", "env_id", "env_hash"),
    [
        # 单边 env 绝不与面板配置拼接
        ({"api_id": "111", "api_hash": "cfg"}, "222", None),
        ({"api_id": "111", "api_hash": "cfg"}, None, "env"),
        ({"api_id": "111", "api_hash": "cfg"}, "   ", "env"),
        # 单边面板配置同样 fail-closed
        ({"api_id": "111"}, None, None),
        ({"api_hash": "cfg"}, None, None),
    ],
)
def test_resolve_telegram_api_credentials_rejects_one_sided(
    tg_config, env_id, env_hash
):
    from backend.services.telegram.credentials import (
        ApiCredentialsPairRequired,
        resolve_telegram_api_credentials,
    )

    with pytest.raises(ApiCredentialsPairRequired):
        resolve_telegram_api_credentials(
            tg_config, env_api_id=env_id, env_api_hash=env_hash
        )


@pytest.mark.parametrize(
    ("tg_config", "env_id", "env_hash"),
    [
        # api_id 为 0 / "0"（Telegram 合法 id 从 1 起，0 视为无效）
        ({"api_id": 0, "api_hash": "h"}, None, None),
        ({"api_id": "0", "api_hash": "h"}, None, None),
        # 非数字 id
        ({"api_id": "abc", "api_hash": "h"}, None, None),
        # hash 缺失 / 空串 / 纯空白
        ({"api_id": "1"}, None, None),
        ({"api_id": "1", "api_hash": ""}, None, None),
        ({"api_id": "1", "api_hash": "   "}, None, None),
    ],
)
def test_resolve_telegram_api_credentials_rejects_invalid(tg_config, env_id, env_hash):
    from backend.services.telegram.credentials import resolve_telegram_api_credentials

    with pytest.raises(ValueError):
        resolve_telegram_api_credentials(
            tg_config, env_api_id=env_id, env_api_hash=env_hash
        )


def test_resolve_account_session_string_mode(tmp_path: Path):
    from backend.services.sign_task_chats import resolve_account_session_for_chats

    info = resolve_account_session_for_chats(
        "acc1",
        session_dir=tmp_path,
        session_mode="string",
        get_session_string=lambda n: "sess-token",
        load_session_string_file_fn=lambda d, n: None,
    )
    assert info["session_string"] == "sess-token"
    assert info["used_fallback_session"] is False


def test_load_save_cache_roundtrip(tmp_path: Path):
    path = tmp_path / "acc" / "chats_cache.json"
    chats = [{"id": 1, "title": "A", "username": None, "type": "private"}]
    assert save_chats_cache_file(path, chats) is True
    loaded = load_chats_cache_file(path)
    assert loaded == chats
    assert load_chats_cache_file(tmp_path / "missing.json") is None


def test_chats_cache_expired_by_mtime(tmp_path: Path):
    from backend.services.sign_task_chats import _chats_cache_expired

    path = tmp_path / "acc" / "chats_cache.json"
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    now = 1_000_000.0
    # 刚写入：未过期
    import os

    os.utime(path, (now - 10, now - 10))
    assert _chats_cache_expired(path, now=now) is False
    # 超过 TTL：过期
    os.utime(path, (now - 3600, now - 3600))
    assert _chats_cache_expired(path, now=now) is True
    # 文件缺失：视为过期
    assert _chats_cache_expired(tmp_path / "missing.json", now=now) is True


def test_is_invalid_session_error_matches_authorization_failures():
    """会话失效判定：授权族错误码必须命中（真实 pyrogram 异常与裸文本两种形态）。"""
    from pyrogram import errors as pyro_errors

    from backend.services.sign_task_chats import is_invalid_session_error

    real_errors = [
        pyro_errors.Unauthorized(value="session revoked"),
        pyro_errors.AuthKeyUnregistered(),
        pyro_errors.AuthKeyInvalid(),
        pyro_errors.SessionRevoked(),
        pyro_errors.SessionExpired(),
        pyro_errors.UserDeactivated(),
    ]
    for err in real_errors:
        assert is_invalid_session_error(err), f"should match: {err!r}"

    plain_text_errors = [
        Exception("UNAUTHORIZED"),
        Exception("Telegram says: [401 AUTH_KEY_UNREGISTERED] - ..."),
        Exception("[401 SESSION_REVOKED] the authorization has been invalidated"),
    ]
    for err in plain_text_errors:
        assert is_invalid_session_error(err), f"should match: {err!r}"


def test_session_invalid_rejects_transient_and_parse_failures():
    from backend.services.sign_task_chats import is_invalid_session_error

    non_invalid = [
        TypeError("object NoneType can't be used in 'await' expression"),
        asyncio.TimeoutError("request timed out"),
        ConnectionError("database is locked"),
        Exception("FLOOD_WAIT 5 seconds"),
        # 判定依据是 Telegram 错误码（下划线形式）；自由文本不参与判定
        Exception("session expired"),
        None,
    ]
    for err in non_invalid:
        assert not is_invalid_session_error(err), f"不该误判: {err!r}"


@pytest.mark.asyncio
async def test_handle_invalid_session_cleanup_uses_public_cache_invalidation(
    tmp_path: Path, monkeypatch
):
    from unittest.mock import AsyncMock, MagicMock

    from backend.services.sign_task_chats import (
        cleanup_invalid_session_and_chat_cache,
    )

    fake_tg = SimpleNamespace(
        session_dir=tmp_path / "sessions",
        invalidate_accounts_cache=MagicMock(),
    )
    monkeypatch.setattr(
        "backend.services.telegram.get_telegram_service", lambda: fake_tg
    )
    monkeypatch.setattr(
        "backend.services.account_session_recovery.backup_and_reset_account_session",
        AsyncMock(),
    )
    monkeypatch.setattr("backend.utils.tg_session.set_account_status", MagicMock())

    signs_dir = tmp_path / "signs"
    cache_file = signs_dir / "alice" / "chats_cache.json"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("[]", encoding="utf-8")

    await cleanup_invalid_session_and_chat_cache("alice", signs_dir=signs_dir)

    fake_tg.invalidate_accounts_cache.assert_called_once()
    assert not cache_file.exists()
