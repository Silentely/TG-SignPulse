from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    UnitOfWork,
    is_sqlite_busy_error,
    run_with_sqlite_retry,
)
from backend.infrastructure.persistence.queue_repositories import QueueJobStatus
from tg_signer.core.flow_durable import ExecutionStatus, build_execution_snapshot


@pytest.fixture
def session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'repo_test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_task_repository_crud_pagination_and_cas(session_factory):
    with UnitOfWork(session_factory, immediate_write=True) as uow:
        row, action = uow.tasks.upsert(
            "acc1",
            "t1",
            config_json='{"sign_at":"08:00"}',
            cron_expr="08:00",
            enabled=True,
        )
        assert action == "inserted"
        assert row.revision == 1

        # Re-upserting identical payload is a no-op
        _, action_same = uow.tasks.upsert(
            "acc1",
            "t1",
            config_json='{"sign_at":"08:00"}',
            cron_expr="08:00",
            enabled=True,
        )
        assert action_same == "unchanged"

        # Changed payload bumps revision via CAS
        updated, action_upd = uow.tasks.upsert(
            "acc1",
            "t1",
            config_json='{"sign_at":"09:00"}',
            cron_expr="09:00",
            enabled=False,
        )
        assert action_upd == "updated"
        assert updated.revision == 2
        assert updated.enabled is False

        uow.tasks.upsert(
            "acc2",
            "t2",
            config_json='{"account_names":["*"]}',
            is_wildcard=True,
            enabled=True,
        )
        uow.commit()

    with UnitOfWork(session_factory) as uow:
        assert uow.tasks.count_tasks() == 2
        assert uow.tasks.count_tasks(account_name="acc1") == 1
        assert uow.tasks.count_tasks(enabled=True) == 1
        assert uow.tasks.count_tasks(is_wildcard=True) == 1

        page1 = uow.tasks.list_tasks(limit=1, offset=0)
        page2 = uow.tasks.list_tasks(limit=1, offset=1)
        assert [t.task_name for t in page1] == ["t1"]
        assert [t.task_name for t in page2] == ["t2"]

        t1 = uow.tasks.get_by_key("acc1", "t1")
        assert t1 is not None
        assert uow.tasks.cas_update(t1.id, expected_revision=999, enabled=True) is False
        assert uow.tasks.cas_update(t1.id, expected_revision=2, enabled=True) is True
        assert uow.tasks.delete_by_key("acc1", "t1", expected_revision=1) == 0
        assert uow.tasks.delete_by_key("acc1", "t1", expected_revision=3) == 1
        uow.commit()

    with UnitOfWork(session_factory) as uow:
        assert uow.tasks.count_tasks() == 1


def test_history_and_migration_ledger_repositories(session_factory):
    base_ts = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    with UnitOfWork(session_factory) as uow:
        h1 = uow.histories.record(
            "run_1",
            "acc1",
            "daily",
            status="success",
            message="ok",
            executed_at=base_ts,
        )
        # Idempotent by run_id
        h1_dup = uow.histories.record(
            "run_1",
            "acc1",
            "daily",
            status="failed",
            executed_at=base_ts,
        )
        assert h1_dup.id == h1.id
        assert h1_dup.status == "success"

        uow.histories.record(
            "run_2",
            "acc1",
            "daily",
            status="failed",
            message="err",
            executed_at=base_ts + timedelta(minutes=5),
        )

        uow.migrations.create_run("mig_1", status="RUNNING", scanned_count=2)
        uow.migrations.add_item("mig_1", "acc1", "daily", "abc123")
        assert (
            uow.migrations.update_run_status(
                "mig_1", "COMPLETED", scanned_count=2, migrated_count=1
            )
            is True
        )
        assert uow.migrations.update_run_status("missing", "FAILED") is False
        uow.commit()

    with UnitOfWork(session_factory) as uow:
        rows = uow.histories.list_history(
            account_name="acc1", task_name="daily", limit=10
        )
        assert [r.run_id for r in rows] == ["run_2", "run_1"]
        assert uow.histories.count_history(status="failed") == 1
        assert uow.histories.delete_history(account_name="acc1", task_name="daily") == 2

        runs = uow.migrations.list_runs(limit=5)
        assert len(runs) == 1
        assert runs[0].status == "COMPLETED"
        items = uow.migrations.list_items("mig_1")
        assert len(items) == 1
        assert items[0].source_sha256 == "abc123"
        uow.commit()


@pytest.mark.parametrize(
    ("repository", "cursor_arg", "timestamp_field"),
    [
        ("histories", "before", "executed_at"),
        ("executions", "before", "created_at"),
        ("queue", "before_id", None),
    ],
)
def test_repository_cursor_pagination(
    session_factory, repository, cursor_arg, timestamp_field
):
    now = datetime(2026, 12, 23, 8, 0, tzinfo=timezone.utc)
    with UnitOfWork(session_factory) as uow:
        for number in range(5):
            key = f"run-{number}"
            stamp = now - timedelta(days=1) if number == 0 else now
            if repository == "histories":
                uow.histories.record(
                    key,
                    "acc",
                    "daily",
                    status="success" if number != 2 else "failed",
                    executed_at=stamp,
                )
            elif repository == "executions":
                snapshot = build_execution_snapshot(
                    run_id=key,
                    account_name="acc",
                    task_name="daily",
                    config_revision="rev",
                    graph_definition={"entry": "s1"},
                )
                uow.executions.create_run(
                    snapshot,
                    initial_status=(
                        ExecutionStatus.PENDING
                        if number != 2
                        else ExecutionStatus.RUNNING
                    ),
                    now=stamp,
                )
            else:
                row, _ = uow.queue.enqueue(
                    job_id=key,
                    account_name="acc",
                    task_name="daily",
                    trigger_source="scheduled",
                    idempotency_key=key,
                )
                if number == 2:
                    row.status = QueueJobStatus.SUCCEEDED.value
        uow.commit()

    with UnitOfWork(session_factory) as uow:
        if repository == "histories":
            list_rows = uow.histories.list_history
            filters = {"account_name": "acc", "task_name": "daily", "status": "success"}
            key_field = "run_id"
            deferred = None
        elif repository == "executions":
            list_rows = uow.executions.list_runs
            filters = {
                "execution_status": ExecutionStatus.PENDING,
                "metadata_only": True,
            }
            key_field = "run_id"
            deferred = "snapshot_json"
        else:
            list_rows = uow.queue.list_recent_metadata
            filters = {"status": QueueJobStatus.QUEUED}
            key_field = "job_id"
            deferred = "payload_json"

        first = list_rows(**filters, limit=2)
        assert [getattr(row, key_field) for row in first] == ["run-4", "run-3"]
        last = first[-1]
        cursor = (
            (getattr(last, timestamp_field), last.id) if timestamp_field else last.id
        )
        second = list_rows(**filters, limit=2, **{cursor_arg: cursor})
        assert [getattr(row, key_field) for row in second] == ["run-1", "run-0"]
        assert second == list_rows(**filters, limit=2, offset=2)
        if deferred:
            assert all(deferred in inspect(row).unloaded for row in first + second)

        last = second[-1]
        cursor = (
            (getattr(last, timestamp_field), last.id) if timestamp_field else last.id
        )
        assert list_rows(**filters, limit=2, **{cursor_arg: cursor}) == []
        with pytest.raises(ValueError, match="offset"):
            list_rows(**filters, limit=2, offset=1, **{cursor_arg: cursor})
        with pytest.raises(ValueError, match="limit"):
            list_rows(**filters, limit=0, **{cursor_arg: cursor})


def test_uow_rollback_on_exception_and_sqlite_retry(session_factory):
    uow_unentered = UnitOfWork(session_factory)
    with pytest.raises(RuntimeError, match="must be entered"):
        _ = uow_unentered.session

    with pytest.raises(ValueError, match="abort"):
        with UnitOfWork(session_factory) as uow:
            uow.tasks.upsert("acc1", "temp", config_json="{}")
            raise ValueError("abort")

    with UnitOfWork(session_factory) as uow:
        assert uow.tasks.count_tasks() == 0

    # Retry transient SQLITE_BUSY
    attempts = 0

    def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return "ok"

    assert run_with_sqlite_retry(flaky, max_retries=4, base_delay=0.001) == "ok"
    assert attempts == 3
    assert is_sqlite_busy_error(Exception("SQLITE_BUSY")) is True
    assert is_sqlite_busy_error(Exception("syntax error")) is False
