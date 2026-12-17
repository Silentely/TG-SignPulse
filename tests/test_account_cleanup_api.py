"""Account cleanup API receipts use a durable at-most-once request claim."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes import account_cleanup as cleanup
from backend.core.auth import get_current_user
from backend.core.database import get_db
from backend.models.account_cleanup import AccountCleanupReceipt


def payload(**changes):
    return {
        "request_id": str(uuid4()),
        "confirmed": True,
        "items": [
            {"account_name": "alice", "target_id": -100123, "operation": "leave_chat"},
            {"account_name": "bob", "target_id": 123, "operation": "block_user"},
        ],
        **changes,
    }


def success(account_name, target_id, operation):
    return {
        "account_name": account_name,
        "target_id": target_id,
        "operation": operation,
        "status": "success",
        "code": "OK",
        "message": "完成",
    }


@pytest.fixture
def api(memory_session_local, monkeypatch):
    service = SimpleNamespace(
        list_cleanup_targets=AsyncMock(
            return_value=[
                {
                    "id": -100123,
                    "title": "群组",
                    "type": "supergroup",
                    "operation": "leave_chat",
                }
            ]
        ),
        execute_cleanup_item=AsyncMock(side_effect=success),
    )
    monkeypatch.setattr(cleanup, "get_telegram_service", lambda: service)
    app = FastAPI()
    app.include_router(cleanup.router, prefix="/api/accounts")
    user = SimpleNamespace(id=1)
    app.dependency_overrides[get_current_user] = lambda: user

    def sessions():
        with memory_session_local() as session:
            yield session

    app.dependency_overrides[get_db] = sessions
    with TestClient(app) as client:
        yield client, service, user, app


def test_cleanup_targets_and_completed_receipt(api):
    client, service, _, _ = api
    response = client.get("/api/accounts/alice/cleanup/targets")
    assert response.status_code == 200
    assert response.json()["targets"][0]["title"] == "群组"
    body = payload()
    response = client.post("/api/accounts/cleanup/execute", json=body)
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["results"]] == ["success", "success"]
    assert (
        client.get(f"/api/accounts/cleanup/receipts/{body['request_id']}").json()
        == response.json()
    )
    again = client.post("/api/accounts/cleanup/execute", json=body)
    assert again.json() == response.json()
    assert service.execute_cleanup_item.await_count == 2


def test_payload_collision_and_user_isolation(api):
    client, service, user, _ = api
    body = payload()
    assert client.post("/api/accounts/cleanup/execute", json=body).status_code == 200
    changed = {**body, "items": [body["items"][0]]}
    assert client.post("/api/accounts/cleanup/execute", json=changed).status_code == 409
    user.id = 2
    assert (
        client.get(f"/api/accounts/cleanup/receipts/{body['request_id']}").status_code
        == 404
    )
    assert client.post("/api/accounts/cleanup/execute", json=body).status_code == 409
    assert service.execute_cleanup_item.await_count == 2


def test_partial_failure_is_persisted_without_sensitive_error(api):
    client, service, _, _ = api
    service.execute_cleanup_item.side_effect = [
        RuntimeError("secret-session-data"),
        success("bob", 123, "block_user"),
    ]
    body = payload()
    response = client.post("/api/accounts/cleanup/execute", json=body)
    assert response.status_code == 200
    results = response.json()["results"]
    assert [r["status"] for r in results] == ["manual_review", "success"]
    assert "secret-session-data" not in response.text
    assert (
        client.get(f"/api/accounts/cleanup/receipts/{body['request_id']}").json()
        == response.json()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmed": False},
        {"confirmed": "true"},
        {"request_id": "bad-id"},
        {"items": []},
        {
            "items": [
                {"account_name": "../bad", "target_id": -1, "operation": "leave_chat"}
            ]
        },
        {
            "items": [
                {"account_name": "a", "target_id": True, "operation": "leave_chat"}
            ]
        },
        {"items": [{"account_name": "a", "target_id": 0, "operation": "leave_chat"}]},
        {
            "items": [
                {"account_name": "a", "target_id": 1, "operation": "delete_history"}
            ]
        },
    ],
)
def test_invalid_confirmation_or_items_rejected(api, changes):
    client, service, _, _ = api
    assert (
        client.post(
            "/api/accounts/cleanup/execute", json=payload(**changes)
        ).status_code
        == 422
    )
    service.execute_cleanup_item.assert_not_awaited()


def test_duplicate_and_oversized_batch_rejected(api):
    client, service, _, _ = api
    item = payload()["items"][0]
    for items in [[item, item], [dict(item, target_id=-i - 1) for i in range(101)]]:
        assert (
            client.post(
                "/api/accounts/cleanup/execute", json=payload(items=items)
            ).status_code
            == 422
        )
    service.execute_cleanup_item.assert_not_awaited()


def test_authentication_required_for_all_endpoints(api):
    client, service, _, app = api
    app.dependency_overrides.pop(get_current_user)
    assert client.get("/api/accounts/alice/cleanup/targets").status_code == 401
    assert (
        client.post("/api/accounts/cleanup/execute", json=payload()).status_code == 401
    )
    assert client.get(f"/api/accounts/cleanup/receipts/{uuid4()}").status_code == 401
    service.execute_cleanup_item.assert_not_awaited()


def test_unknown_receipt_and_target_failure(api):
    client, service, _, _ = api
    assert client.get(f"/api/accounts/cleanup/receipts/{uuid4()}").status_code == 404
    service.list_cleanup_targets.side_effect = RuntimeError("secret")
    response = client.get("/api/accounts/alice/cleanup/targets")
    assert response.status_code == 502
    assert "secret" not in response.text


@pytest.mark.asyncio
async def test_concurrent_retry_observes_durable_claim(
    memory_session_local, monkeypatch
):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def operation(*args):
        entered.set()
        await release.wait()
        return success(*args)

    service = SimpleNamespace(execute_cleanup_item=AsyncMock(side_effect=operation))
    monkeypatch.setattr(cleanup, "get_telegram_service", lambda: service)
    body = cleanup.CleanupExecuteRequest(**payload(items=[payload()["items"][0]]))
    user = SimpleNamespace(id=1)
    with memory_session_local() as first, memory_session_local() as second:
        running = asyncio.create_task(cleanup.execute_cleanup(body, user, first))
        await entered.wait()
        repeated = await cleanup.execute_cleanup(body, user, second)
        assert repeated["results"][0]["status"] == "manual_review"
        release.set()
        completed = await running
        assert completed["results"][0]["status"] == "success"
        assert service.execute_cleanup_item.await_count == 1


@pytest.mark.asyncio
async def test_cancelled_request_receipt_survives_and_is_never_replayed(
    memory_session_local, monkeypatch
):
    service = SimpleNamespace(
        execute_cleanup_item=AsyncMock(side_effect=asyncio.CancelledError)
    )
    monkeypatch.setattr(cleanup, "get_telegram_service", lambda: service)
    body = cleanup.CleanupExecuteRequest(**payload())
    user = SimpleNamespace(id=1)
    with memory_session_local() as session:
        with pytest.raises(asyncio.CancelledError):
            await cleanup.execute_cleanup(body, user, session)
    with memory_session_local() as session:
        saved = session.query(AccountCleanupReceipt).one()
        assert all(
            r["status"] == "manual_review" for r in json.loads(saved.results_json)
        )
        repeated = await cleanup.execute_cleanup(body, user, session)
        assert all(r["status"] == "manual_review" for r in repeated["results"])
    assert service.execute_cleanup_item.await_count == 1


@pytest.mark.parametrize(
    ("error", "status"),
    [(ValueError("private"), 400), (cleanup.AccountLockTimeout("private"), 409)],
)
def test_target_errors_are_sanitized(api, error, status):
    client, service, _, _ = api
    service.list_cleanup_targets.side_effect = error
    response = client.get("/api/accounts/alice/cleanup/targets")
    assert response.status_code == status
    assert "private" not in response.text


def test_target_flood_wait_returns_cooldown_header(api):
    client, service, _, _ = api
    service.list_cleanup_targets.side_effect = cleanup.FloodWaitActiveError(
        "alice", retry_after_seconds=2.5, cooldown_until=100
    )
    response = client.get("/api/accounts/alice/cleanup/targets")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "3"


def test_router_is_registered_on_normal_application_entrypoint():
    from backend.api import router

    routes = {route.path for route in router.routes}
    assert "/accounts/cleanup/execute" in routes
    assert "/accounts/cleanup/receipts/{request_id}" in routes
    assert "/accounts/{account_name}/cleanup/targets" in routes


def test_existing_database_gains_receipt_table_without_losing_rows(
    memory_session_local,
):
    from sqlalchemy import inspect, text

    from backend.core.database import Base

    with memory_session_local() as session:
        engine = session.get_bind()
    AccountCleanupReceipt.__table__.drop(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE legacy_cleanup_test (value INTEGER)"))
        connection.execute(text("INSERT INTO legacy_cleanup_test VALUES (42)"))
    Base.metadata.create_all(bind=engine)
    assert "account_cleanup_receipts" in inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT value FROM legacy_cleanup_test")
            ).scalar_one()
            == 42
        )


@pytest.mark.asyncio
async def test_unique_request_claim_wins_cross_worker_race(
    memory_session_local, monkeypatch
):
    from backend.utils.time import utc_now

    body = cleanup.CleanupExecuteRequest(**payload())
    user = SimpleNamespace(id=1)
    service = SimpleNamespace(execute_cleanup_item=AsyncMock())
    monkeypatch.setattr(cleanup, "get_telegram_service", lambda: service)
    initial_results = [
        {
            **item.dict(),
            "status": "manual_review",
            "code": "RESULT_UNCONFIRMED",
            "message": "等待核查",
        }
        for item in body.items
    ]
    with memory_session_local() as first, memory_session_local() as competitor:
        original_commit = first.commit

        def commit_after_competitor():
            competitor.add(
                AccountCleanupReceipt(
                    request_id=str(body.request_id),
                    user_id=1,
                    items_json=json.dumps(
                        [i.dict() for i in body.items],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    results_json=json.dumps(initial_results),
                    created_at=utc_now(),
                )
            )
            competitor.commit()
            original_commit()

        monkeypatch.setattr(first, "commit", commit_after_competitor)
        response = await cleanup.execute_cleanup(body, user, first)
        assert response["results"] == initial_results
        service.execute_cleanup_item.assert_not_awaited()


@pytest.mark.asyncio
async def test_receipt_update_failure_cannot_replay_sent_rpc(
    memory_session_local, monkeypatch
):
    service = SimpleNamespace(execute_cleanup_item=AsyncMock(side_effect=success))
    monkeypatch.setattr(cleanup, "get_telegram_service", lambda: service)
    body = cleanup.CleanupExecuteRequest(**payload())
    user = SimpleNamespace(id=1)
    with memory_session_local() as session:
        original_commit = session.commit
        commits = 0

        def fail_result_commit():
            nonlocal commits
            commits += 1
            if commits == 2:
                raise RuntimeError("database update failed")
            original_commit()

        monkeypatch.setattr(session, "commit", fail_result_commit)
        with pytest.raises(RuntimeError, match="database update failed"):
            await cleanup.execute_cleanup(body, user, session)
    with memory_session_local() as session:
        response = await cleanup.execute_cleanup(body, user, session)
        assert all(r["status"] == "manual_review" for r in response["results"])
    assert service.execute_cleanup_item.await_count == 1


@pytest.mark.parametrize("target_id", [2**53, -(2**53), 2**63 - 1])
def test_unsafe_javascript_integer_target_rejected(api, target_id):
    client, service, _, _ = api
    body = payload(
        items=[{"account_name": "a", "target_id": target_id, "operation": "leave_chat"}]
    )
    response = client.post("/api/accounts/cleanup/execute", json=body)
    assert response.status_code == 422
    service.execute_cleanup_item.assert_not_awaited()
