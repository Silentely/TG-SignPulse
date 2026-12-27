from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.core import database
from backend.core.auth import get_current_user
from backend.core.config import get_settings
from backend.infrastructure.persistence.uow import UnitOfWork
from backend.models.execution import FlowOperationIntentModel
from backend.services.flood_backoff import FloodBackoffManager
from tg_signer.core.flow_durable import (
    BusinessResult,
    DurableCheckpoint,
    ExecutionStatus,
    WaitCondition,
    WaitKind,
    build_execution_snapshot,
)

SENTINEL = "synthetic-credential-excluded"
PREFIX = "/api/runtime"
NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)


@pytest.fixture
def runtime_api(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("APP_SIGNER_WORKDIR", str(tmp_path / ".signer"))
    get_settings.cache_clear()
    from backend.main import app

    engine = create_engine(f"sqlite:///{tmp_path / 'runtime.db'}")
    database.Base.metadata.create_all(bind=engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "_SessionLocal", sessions)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    # No lifespan startup and no real Telegram operations.
    client = TestClient(app)
    try:
        yield client, sessions, engine, tmp_path
    finally:
        client.close()
        engine.dispose()


def _seed_runtime(sessions):
    with UnitOfWork(sessions) as uow:
        for run_id, state in (
            ("run-safe", ExecutionStatus.SUCCEEDED),
            ("run-uncertain", ExecutionStatus.UNCERTAIN),
        ):
            run = uow.executions.create_run(
                build_execution_snapshot(
                    run_id=run_id,
                    account_name="local-account",
                    task_name="daily",
                    config_revision="rev-2",
                    graph_definition={"message": SENTINEL},
                ),
                initial_status=state,
                business_status=(
                    BusinessResult.NEEDS_REVIEW
                    if state == ExecutionStatus.UNCERTAIN
                    else BusinessResult.CONFIRMED
                ),
                now=NOW,
            )
            run.error_message = SENTINEL
            job, _ = uow.queue.enqueue(
                job_id=f"job-{run_id}",
                account_name=run.account_name,
                task_name=run.task_name,
                run_id=run.run_id,
                trigger_source="manual",
                idempotency_key=SENTINEL + run_id,
                available_at=1_800_000_000,
                payload={"arbitrary": SENTINEL},
                now=NOW,
            )
            if state == ExecutionStatus.SUCCEEDED:
                job.status = "succeeded"

        for step in range(2):
            uow.checkpoints.save_checkpoint(
                DurableCheckpoint(
                    run_id="run-uncertain",
                    step_index=step,
                    current_node_id=f"node-{step}",
                    next_node_id="next",
                    recoverable=step == 0,
                    variables={"bare_value": SENTINEL},
                    wait_condition=WaitCondition(
                        kind=WaitKind.RETRY_BACKOFF, resume_deadline=1_800_000_005
                    ),
                ),
                now=NOW,
            )
        for i, state in enumerate(("attempted", "confirmed", "unknown")):
            uow.session.add(
                FlowOperationIntentModel(
                    operation_id=f"op-{i}",
                    run_id="run-uncertain",
                    node_id="node-1",
                    kind="send_message",
                    state=state,
                    remote_id=SENTINEL,
                    evidence_json=SENTINEL,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        uow.commit()


def test_runtime_read_requires_current_user(runtime_api):
    client, *_ = runtime_api
    client.app.dependency_overrides.pop(get_current_user)
    for path in ("/queue", "/runs", "/runs/missing", "/accounts", "/storage"):
        assert client.get(PREFIX + path).status_code == 401


def test_queue_and_runs_paginate_filter_and_exclude_payloads(runtime_api):
    client, sessions, engine, _ = runtime_api
    _seed_runtime(sessions)
    sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_statement(_conn, _cursor, statement, *_args):
        sql.append(statement)

    first = client.get(f"{PREFIX}/queue?limit=1")
    second = client.get(f"{PREFIX}/queue?limit=1&offset=1")
    queued = client.get(f"{PREFIX}/queue?status=queued")
    assert first.status_code == second.status_code == queued.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["has_more"] is True
    assert first.json()["items"][0]["job_id"] == "job-run-uncertain"
    assert first.json()["items"][0]["available_at"] == 1_800_000_000
    assert first.json()["items"][0]["created_at"] == "2026-12-08T00:00:00+00:00"
    assert second.json()["has_more"] is False
    assert second.json()["items"][0]["job_id"] == "job-run-safe"
    assert len(queued.json()["items"]) == 1

    runs = client.get(f"{PREFIX}/runs?status=UNCERTAIN")
    assert runs.status_code == 200
    assert [item["run_id"] for item in runs.json()["items"]] == ["run-uncertain"]
    assert runs.json()["items"][0]["business_status"] == "needs_review"
    assert SENTINEL not in first.text + second.text + queued.text + runs.text
    joined_sql = "\n".join(sql)
    for column in (
        "payload_json",
        "idempotency_key",
        "snapshot_json",
        "error_message",
        "lease_owner",
        "fencing_token",
    ):
        assert column not in joined_sql


def test_run_detail_contains_durable_path_deadline_and_uncertain_intents(runtime_api):
    client, sessions, engine, _ = runtime_api
    _seed_runtime(sessions)
    sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_statement(_conn, _cursor, statement, *_args):
        sql.append(statement)

    response = client.get(f"{PREFIX}/runs/run-uncertain?limit=1")
    assert response.status_code == 200
    body = response.json()
    assert body["run"]["execution_status"] == "UNCERTAIN"
    assert body["checkpoints"]["has_more"] is True
    assert body["checkpoints"]["items"][0]["current_node_id"] == "node-0"
    assert body["latest_checkpoint"]["current_node_id"] == "node-1"
    assert body["latest_checkpoint"]["wait_kind"] == WaitKind.RETRY_BACKOFF.value
    assert body["latest_checkpoint"]["resume_deadline"] == 1_800_000_005
    assert body["latest_checkpoint"]["recoverable"] is False
    assert body["uncertain_operations"]["has_more"] is True
    assert body["uncertain_operations"]["items"][0]["state"] == "attempted"

    next_page = client.get(
        f"{PREFIX}/runs/run-uncertain?limit=1&offset=1&operation_offset=1"
    ).json()
    assert next_page["checkpoints"]["has_more"] is False
    assert next_page["checkpoints"]["items"][0]["current_node_id"] == "node-1"
    assert next_page["uncertain_operations"]["has_more"] is False
    assert next_page["uncertain_operations"]["items"][0]["operation_id"] == "op-2"
    assert SENTINEL not in response.text
    joined_sql = "\n".join(sql)
    for column in ("snapshot_json", "checkpoint_json", "evidence_json", "remote_id"):
        assert column not in joined_sql

    assert client.get(f"{PREFIX}/runs/missing").status_code == 404
    body_without_checkpoints = client.get(f"{PREFIX}/runs/run-safe").json()
    assert body_without_checkpoints["latest_checkpoint"] is None
    assert body_without_checkpoints["uncertain_operations"]["items"] == []


def test_runtime_account_connections_and_cooldown_are_local(runtime_api, monkeypatch):
    client, _, _, tmp_path = runtime_api
    from backend.services import flood_backoff
    from tg_signer.core import client as telegram_client

    active = SimpleNamespace(is_connected=True, name="demo::mobile")
    disconnected = SimpleNamespace(is_connected=False, name="offline")
    other_workdir = SimpleNamespace(is_connected=True, name="different-dir")
    session_dir = tmp_path / "sessions"
    monkeypatch.setattr(
        telegram_client,
        "_CLIENT_INSTANCES",
        {
            f"{session_dir / active.name}::cred={SENTINEL}": active,
            f"{session_dir / active.name}::cred={SENTINEL}::memory": active,
            f"{session_dir / disconnected.name}::cred={SENTINEL}": disconnected,
            f"{tmp_path / other_workdir.name}::cred={SENTINEL}": other_workdir,
        },
    )
    manager = FloodBackoffManager()
    monkeypatch.setattr(flood_backoff, "_default_manager", manager)
    cooling = manager.record_flood_wait("limited", 60, reason=SENTINEL)
    response = client.get(f"{PREFIX}/accounts")
    assert response.status_code == 200
    active, limited = response.json()["items"]
    assert active == {
        "account_name": "demo::mobile",
        "connected_clients": 2,
        "cooldown_until": None,
        "cooldown_seconds": 0,
    }
    assert limited["account_name"] == "limited"
    assert limited["connected_clients"] == 0
    assert limited["cooldown_until"] == cooling.cooldown_until
    assert 0 < limited["cooldown_seconds"] <= 60
    assert SENTINEL not in response.text


def test_storage_status_requires_explicit_cutover(
    runtime_api,
):
    client, sessions, _, tmp_path = runtime_api
    assert client.get(f"{PREFIX}/storage").json() == {
        "migration_mode": "json",
        "task_storage": "json",
        "latest_migration": None,
    }
    state_file = tmp_path / ".signer" / ".storage_migration_state.json"
    state_file.parent.mkdir()
    state_file.write_text(
        '{"storage_mode":"orm","active_run_id":"migrated","backup_path":"'
        + SENTINEL
        + '"}',
        encoding="utf-8",
    )
    with UnitOfWork(sessions) as uow:
        uow.migrations.create_run(
            "migrated",
            status="COMPLETED",
            scanned_count=3,
            migrated_count=2,
            created_at=NOW,
        )
        uow.commit()
    response = client.get(f"{PREFIX}/storage")
    assert response.status_code == 200
    assert response.json() == {
        "migration_mode": "json",
        "task_storage": "json",
        "latest_migration": {
            "run_id": "migrated",
            "status": "COMPLETED",
            "scanned_count": 3,
            "migrated_count": 2,
            "created_at": "2026-12-08T00:00:00+00:00",
        },
    }
    assert SENTINEL not in response.text


def test_storage_status_reports_orm_after_apply_and_json_after_revert(runtime_api):
    from backend.infrastructure.persistence.migration import (
        StorageMigrationOrchestrator,
    )

    client, sessions, _, tmp_path = runtime_api
    signs_dir = tmp_path / ".signer" / "signs"
    signs_dir.mkdir(parents=True)
    orch = StorageMigrationOrchestrator(
        signs_dir, session_factory_provider=lambda: sessions
    )
    assert orch.cutover("verified", apply=True)["ok"]
    assert client.get(f"{PREFIX}/storage").json() == {
        "migration_mode": "orm",
        "task_storage": "orm",
        "latest_migration": None,
    }
    orch.revert()
    assert client.get(f"{PREFIX}/storage").json()["task_storage"] == "json"


def test_runtime_read_validates_bounds_and_returns_sanitized_db_error(runtime_api):
    client, _, engine, _ = runtime_api
    from sqlalchemy.exc import OperationalError

    for path in (
        "/queue?limit=0",
        "/queue?status=invalid",
        "/runs?status=invalid",
        "/runs?offset=-1",
        f"/runs?offset={1 << 63}",
        "/runs/run-uncertain?limit=101",
        "/runs/run-uncertain?operation_offset=-1",
    ):
        assert client.get(PREFIX + path).status_code == 422

    @event.listens_for(engine, "before_cursor_execute")
    def fail_query(_conn, _cursor, statement, params, *_args):
        raise OperationalError(statement, params, RuntimeError(SENTINEL))

    for path in ("/queue", "/runs", "/runs/missing", "/storage"):
        response = client.get(PREFIX + path)
        assert response.status_code == 503
        assert SENTINEL not in response.text
