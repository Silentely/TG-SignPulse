from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pyrogram.enums import ChatType

from backend.api.routes import ai_group_reply, router
from backend.utils.account_locks import get_account_lock
from tg_signer.ai_tools import ai_endpoint_fingerprint
from tg_signer.core.ai_group_reply import edit_group_reply_state

PREVIEW = "/api/sign-tasks/ai-group-reply/preview"
STATUS = "/api/sign-tasks/ai-group-reply/status"
ACCOUNT = "test"
STORAGE_ID = "account-storage-id"
CHAT_ID = -1001234567890
CONFIRMATION = {
    "account_name": ACCOUNT,
    "chat_id": CHAT_ID,
    "confirmed_provider": "openai",
    "confirmed_model": "test-model",
    "confirmed_endpoint_fingerprint": ai_endpoint_fingerprint({}),
    "confirmed_chat_id": CHAT_ID,
}


@pytest.fixture
def reply_api(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(router, prefix="/api")

    chat = SimpleNamespace(id=CHAT_ID, type=ChatType.SUPERGROUP, is_forum=False)
    read_ids = []

    async def history(chat_id, *, limit):
        assert chat_id == CHAT_ID
        assert limit == 20
        for message_id in range(21, 0, -1):
            read_ids.append(message_id)
            yield SimpleNamespace(
                id=message_id,
                text=(
                    "候选 2 微信号：abcde12345 QQ:12345"
                    if message_id == 2
                    else f"候选 {message_id}"
                ),
                empty=False,
                service=None,
                outgoing=False,
                from_user=SimpleNamespace(is_bot=False),
            )

    telegram = AsyncMock()
    telegram.__aenter__.return_value = telegram
    telegram.get_chat.return_value = chat
    telegram.get_chat_history = history
    get_client = Mock(return_value=telegram)
    ai = SimpleNamespace(
        choose_group_reply=AsyncMock(return_value=(1, "预览回复")),
        group_reply_temperature=lambda: 0.75,
    )
    settings = SimpleNamespace(resolve_workdir=lambda: tmp_path)

    async def resolve_credentials(state):
        assert get_account_lock(ACCOUNT).locked()
        state.update(
            proxy_dict=None,
            session_dir=tmp_path,
            session_string=None,
            use_in_memory=False,
            api_id=123,
            api_hash="fake",
        )

    monkeypatch.setattr(ai_group_reply, "get_settings", lambda: settings)
    monkeypatch.setattr(
        ai_group_reply, "get_account_storage_id", lambda account: STORAGE_ID
    )
    monkeypatch.setattr(
        ai_group_reply,
        "get_sign_task_service",
        lambda: SimpleNamespace(workdir=tmp_path),
    )
    monkeypatch.setattr(
        ai_group_reply,
        "get_telegram_service",
        lambda: SimpleNamespace(account_exists=lambda name: name == ACCOUNT),
    )
    monkeypatch.setattr(
        ai_group_reply, "_runner_resolve_credentials", resolve_credentials
    )
    monkeypatch.setattr(ai_group_reply, "get_client", get_client)
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setattr(ai_group_reply, "AITools", lambda config: ai)
    return SimpleNamespace(
        app=app,
        client=TestClient(app),
        telegram=telegram,
        get_client=get_client,
        read_ids=read_ids,
        ai=ai,
    )


def test_preview_and_status_require_login(reply_api):
    assert reply_api.client.post(PREVIEW, json=CONFIRMATION).status_code == 401
    assert reply_api.client.get(STATUS).status_code == 401
    reply_api.get_client.assert_not_called()


@pytest.fixture
def authenticated_api(reply_api):
    reply_api.app.dependency_overrides[ai_group_reply.get_current_user] = lambda: (
        object()
    )
    return reply_api


def test_preview_reads_only_latest_twenty_and_never_sends(authenticated_api, tmp_path):
    api = authenticated_api
    response = api.client.post(
        PREVIEW, json={**CONFIRMATION, "reply_requirement": "简短接话"}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "status": "ready",
        "reason": "",
        "quote_message_id": 2,
        "quote_text": "候选 2",
        "reply_text": "预览回复",
        "candidates_count": 20,
        "temperature": 0.75,
        "candidates": [
            {
                "index": idx,
                "message_id": message_id,
                "text": f"候选 {message_id}",
                "prompt_text": f"候选 {message_id}",
                "speaker": None,
                "reply_to_index": None,
            }
            for idx, message_id in enumerate(range(2, 22), 1)
        ],
    }
    assert api.read_ids == list(range(21, 1, -1))
    api.ai.choose_group_reply.assert_awaited_once_with(
        [f"候选 {message_id}" for message_id in range(2, 22)], "简短接话"
    )
    assert api.get_client.call_args.kwargs["no_updates"] is True
    api.telegram.send_message.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_preview_accepts_confirmation_from_effective_config_api(
    authenticated_api, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "env-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env.example/v1?tenant=original")
    monkeypatch.setenv("OPENAI_MODEL", "env-test-model")
    config = authenticated_api.client.get("/api/config/ai")
    assert config.status_code == 200
    assert "env-test-key" not in config.text
    payload = config.json()
    preview = authenticated_api.client.post(
        PREVIEW,
        json={
            **CONFIRMATION,
            "confirmed_provider": payload["provider"],
            "confirmed_model": payload["model"],
            "confirmed_endpoint_fingerprint": payload["endpoint_fingerprint"],
        },
    )
    assert preview.status_code == 200
    assert preview.json()["status"] == "ready"
    authenticated_api.telegram.send_message.assert_not_called()


@pytest.mark.parametrize(
    "override",
    [
        {"confirmed_provider": "cloudflare"},
        {"confirmed_model": "other"},
        {"confirmed_endpoint_fingerprint": None},
        {"confirmed_endpoint_fingerprint": "old"},
        {"confirmed_chat_id": -9999},
        {"confirmed_provider": None},
    ],
)
def test_preview_confirmation_blocks_external_calls(authenticated_api, override):
    api = authenticated_api
    response = api.client.post(PREVIEW, json={**CONFIRMATION, **override})
    assert response.status_code == 400
    assert response.json()["detail"] == "AI_GROUP_REPLY_CONFIRMATION_REQUIRED"
    api.get_client.assert_not_called()
    api.ai.choose_group_reply.assert_not_called()


def test_preview_returns_404_for_unknown_account(authenticated_api):
    api = authenticated_api
    response = api.client.post(
        PREVIEW, json={**CONFIRMATION, "account_name": "unknown"}
    )
    assert response.status_code == 404
    api.get_client.assert_not_called()


@pytest.mark.parametrize("account", ["..", "a/b", "a\\b"])
def test_account_paths_are_rejected_for_both_endpoints(authenticated_api, account):
    api = authenticated_api
    response = api.client.post(PREVIEW, json={**CONFIRMATION, "account_name": account})
    assert response.status_code == 422
    response = api.client.get(
        STATUS, params={"account_name": account, "chat_id": CHAT_ID}
    )
    assert response.status_code == 422
    api.get_client.assert_not_called()


def test_preview_returns_sanitized_history_failure(authenticated_api):
    api = authenticated_api
    api.telegram.get_chat.side_effect = RuntimeError("私群原文")
    response = api.client.post(PREVIEW, json=CONFIRMATION)
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["reason"] == "无法读取群历史"
    assert "私群原文" not in response.text
    api.ai.choose_group_reply.assert_not_called()


def test_preview_skips_when_message_thread_id_is_set(authenticated_api):
    """配置了话题/主题的预览必须与执行一致地跳过，而不是返回 ready。"""
    api = authenticated_api
    response = api.client.post(PREVIEW, json={**CONFIRMATION, "message_thread_id": 7})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "skipped"
    assert body["candidates_count"] == 0
    assert api.read_ids == []
    api.ai.choose_group_reply.assert_not_called()


@pytest.mark.parametrize("thread_id", [0, -1, 1.5, True, []])
def test_preview_rejects_invalid_message_thread_id(authenticated_api, thread_id):
    api = authenticated_api
    response = api.client.post(
        PREVIEW, json={**CONFIRMATION, "message_thread_id": thread_id}
    )
    assert response.status_code == 422
    api.get_client.assert_not_called()
    api.telegram.send_message.assert_not_called()


def test_status_reads_persisted_success_without_creating_state(
    authenticated_api, tmp_path
):
    url = f"{STATUS}?account_name={ACCOUNT}&chat_id={CHAT_ID}"
    client = authenticated_api.client
    response = client.get(url)
    assert response.status_code == 200
    assert response.json() == {
        "account_name": ACCOUNT,
        "chat_id": CHAT_ID,
        "last_success_at": None,
        "last_success_message_id": None,
        "handled_count": 0,
    }
    assert list(tmp_path.iterdir()) == []

    sent_at = "2026-12-28T10:45:00+00:00"
    with edit_group_reply_state(tmp_path, STORAGE_ID, CHAT_ID) as state:
        state.update(
            last_success_at=sent_at,
            last_success_message_id=24,
            handled={"2": {"status": "replied", "at": sent_at}},
        )
    assert client.get(url).json() == {
        "account_name": ACCOUNT,
        "chat_id": CHAT_ID,
        "last_success_at": sent_at,
        "last_success_message_id": 24,
        "handled_count": 1,
    }
    authenticated_api.get_client.assert_not_called()


@pytest.mark.parametrize("provider", ["openai", "cloudflare"])
@pytest.mark.parametrize("query", ["", "?tenant=original"])
def test_preview_refuses_changed_endpoint_before_login(
    authenticated_api, monkeypatch, provider, query
):
    old = {
        "provider": provider,
        "model": "test-model",
        "base_url": "https://old.example/v1" + query,
        "api_key": "first",
    }
    monkeypatch.setattr(
        ai_group_reply.OpenAIConfigManager,
        "load_config",
        lambda self: {
            **old,
            "base_url": "https://old.example/v1?tenant=other",
            "api_key": "second",
        },
    )
    response = authenticated_api.client.post(
        PREVIEW,
        json={
            **CONFIRMATION,
            "confirmed_provider": provider,
            "confirmed_endpoint_fingerprint": ai_endpoint_fingerprint(old),
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "AI_GROUP_REPLY_CONFIRMATION_REQUIRED"
    authenticated_api.get_client.assert_not_called()
    authenticated_api.ai.choose_group_reply.assert_not_called()
    authenticated_api.telegram.send_message.assert_not_called()
