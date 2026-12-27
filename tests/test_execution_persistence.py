import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import UnitOfWork
from backend.models.execution import (
    FlowCheckpointModel,
    FlowOperationIntentModel,
    FlowRunModel,
)
from backend.services import durable_execution
from tg_signer.core.flow_durable import (
    BusinessResult,
    DurableCheckpoint,
    ExecutionStatus,
    InvalidStateTransitionError,
    WaitCondition,
    WaitKind,
    build_execution_snapshot,
)


@pytest.fixture
def exec_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'exec.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def test_execution_models_compile_for_postgresql():
    pg = postgresql.dialect()
    for model in (FlowRunModel, FlowCheckpointModel, FlowOperationIntentModel):
        ddl = str(CreateTable(model.__table__).compile(dialect=pg))
        assert model.__tablename__ in ddl


_RETENTION_NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)
_RETENTION_OLD = _RETENTION_NOW - timedelta(days=31)
_DURABLE_TABLES = (FlowRunModel, FlowCheckpointModel, FlowOperationIntentModel)


@pytest.fixture
def retention_session_factory(exec_session_factory, isolated_env, monkeypatch):
    monkeypatch.chdir(isolated_env)
    monkeypatch.delenv("APP_DURABLE_RUN_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(durable_execution, "utc_now", lambda: _RETENTION_NOW)
    monkeypatch.setattr(
        "backend.infrastructure.persistence.uow.get_session_local",
        lambda: exec_session_factory,
    )
    return exec_session_factory


def _add_retention_run(session, run_id, status, finished_at, *, scope=None):
    session.add_all(
        [
            FlowRunModel(
                run_id=run_id,
                account_name="acc",
                task_name="daily",
                execution_status=status,
                snapshot_sha256="snapshot",
                snapshot_json="{}",
                created_at=_RETENTION_OLD,
                updated_at=finished_at or _RETENTION_OLD,
                finished_at=finished_at,
            ),
            FlowCheckpointModel(
                run_id=scope or run_id,
                step_index=1,
                current_node_id="n1",
                checkpoint_json="{}",
                created_at=_RETENTION_OLD,
            ),
            FlowOperationIntentModel(
                operation_id=f"{run_id}:n1",
                run_id=scope or run_id,
                node_id="n1",
                kind="send",
                state="confirmed",
                created_at=_RETENTION_OLD,
                updated_at=_RETENTION_OLD,
            ),
        ]
    )


@pytest.mark.parametrize("chat", [123, "long" * 30])
def test_retention_removes_chat_scopes_only_for_expired_run(
    retention_session_factory, chat
):
    from tg_signer.core.flow_durable_binding import DurableRunBinding

    def scope(root):
        binding = DurableRunBinding(root, "acc", "daily", None, None)
        return binding.scope_run_id(chat, 42)

    with retention_session_factory.begin() as session:
        _add_retention_run(
            session, "run_1", "SUCCEEDED", _RETENTION_OLD, scope=scope("run_1")
        )
        for root in ("run_10", "runX1", "RUN_1"):
            _add_retention_run(
                session, root, "UNCERTAIN", _RETENTION_OLD, scope=scope(root)
            )

    assert durable_execution.prune_durable_run_history() == 1
    with retention_session_factory() as session:
        for model in (FlowCheckpointModel, FlowOperationIntentModel):
            assert set(session.scalars(session.query(model.run_id).statement)) == {
                scope(root) for root in ("run_10", "runX1", "RUN_1")
            }


def test_durable_retention_only_removes_expired_allowlisted_runs(
    retention_session_factory,
):
    expired_statuses = {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"}
    preserved_ids = {status.value for status in ExecutionStatus} - expired_statuses
    preserved_ids.update({"FUTURE_STATUS", "cutoff", "recent", "unfinished"})
    with retention_session_factory.begin() as session:
        for status in ExecutionStatus:
            _add_retention_run(session, status.value, status.value, _RETENTION_OLD)
        _add_retention_run(session, "FUTURE_STATUS", "FUTURE_STATUS", _RETENTION_OLD)
        _add_retention_run(
            session, "cutoff", "FAILED", _RETENTION_NOW - timedelta(days=30)
        )
        _add_retention_run(session, "recent", "SUCCEEDED", _RETENTION_NOW)
        _add_retention_run(session, "unfinished", "CANCELLED", None)

    assert durable_execution.prune_durable_run_history() == 4
    assert durable_execution.prune_durable_run_history() == 0
    with retention_session_factory() as session:
        for model in _DURABLE_TABLES:
            assert {
                run_id for (run_id,) in session.query(model.run_id)
            } == preserved_ids


@pytest.mark.parametrize(
    ("value", "deleted"), [("7", 1), ("31", 0), ("0", 0), ("-1", 0), ("bad", 0)]
)
def test_durable_retention_env_override(
    retention_session_factory, monkeypatch, value, deleted
):
    monkeypatch.setenv("APP_DURABLE_RUN_RETENTION_DAYS", value)
    with retention_session_factory.begin() as session:
        _add_retention_run(session, "run", "FAILED", _RETENTION_NOW - timedelta(days=8))

    assert durable_execution.prune_durable_run_history() == deleted


def test_durable_retention_maintenance_limit(retention_session_factory):
    with retention_session_factory.begin() as session:
        for index in range(5001):
            _add_retention_run(session, f"run-{index}", "SUCCEEDED", _RETENTION_OLD)

    assert durable_execution.prune_durable_run_history() == 5000
    with retention_session_factory() as session:
        for model in _DURABLE_TABLES:
            assert session.query(model.run_id).all() == [("run-5000",)]
    assert durable_execution.prune_durable_run_history() == 1
    assert durable_execution.prune_durable_run_history() == 0


def test_durable_retention_rolls_back_dependent_deletes(retention_session_factory):
    with retention_session_factory.begin() as session:
        _add_retention_run(session, "run", "SUCCEEDED", _RETENTION_OLD)

    def fail_run_delete(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM flow_runs "):
            raise RuntimeError("run delete failed")

    engine = retention_session_factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", fail_run_delete)
    try:
        with pytest.raises(RuntimeError, match="run delete failed"):
            durable_execution.prune_durable_run_history()
    finally:
        event.remove(engine, "before_cursor_execute", fail_run_delete)

    with retention_session_factory() as session:
        for model in _DURABLE_TABLES:
            assert session.query(model.run_id).all() == [("run",)]
    assert durable_execution.prune_durable_run_history() == 1


def test_execution_repository_cas_and_terminal_protection(exec_session_factory):
    snap = build_execution_snapshot(
        run_id="run_cas_1",
        account_name="acc1",
        task_name="daily",
        config_revision="rev1",
        graph_definition={"entry": "n1", "nodes": [{"id": "n1"}]},
    )

    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        row = uow.executions.create_run(snap)
        assert row.execution_status == ExecutionStatus.PENDING.value
        assert row.state_version == 1
        uow.commit()

    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        assert (
            uow.executions.cas_transition(
                "run_cas_1",
                expected_version=1,
                target_status=ExecutionStatus.RUNNING,
            )
            is True
        )
        # Stale version rejected by CAS
        assert (
            uow.executions.cas_transition(
                "run_cas_1",
                expected_version=1,
                target_status=ExecutionStatus.WAITING,
            )
            is False
        )
        assert (
            uow.executions.cas_transition(
                "run_cas_1",
                expected_version=2,
                target_status=ExecutionStatus.SUCCEEDED,
                business_status=BusinessResult.CONFIRMED,
            )
            is True
        )
        uow.commit()

    with UnitOfWork(exec_session_factory) as uow:
        loaded = uow.executions.get_by_run_id("run_cas_1")
        assert loaded is not None
        assert loaded.execution_status == ExecutionStatus.SUCCEEDED.value
        assert loaded.business_status == BusinessResult.CONFIRMED.value
        assert loaded.state_version == 3
        assert loaded.started_at is not None
        assert loaded.finished_at is not None

        loaded_snap = uow.executions.get_snapshot("run_cas_1")
        assert loaded_snap is not None
        assert loaded_snap.snapshot_sha256 == snap.snapshot_sha256

        # Terminal status cannot transition
        with pytest.raises(InvalidStateTransitionError):
            uow.executions.cas_transition(
                "run_cas_1",
                expected_version=3,
                target_status=ExecutionStatus.RUNNING,
            )


def test_checkpoint_repository_and_recoverable_queries(exec_session_factory):
    now = time.time()
    snap = build_execution_snapshot(
        run_id="run_cp_1",
        account_name="acc2",
        task_name="wait_task",
        config_revision="rev2",
        graph_definition={"entry": "s1"},
    )
    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
        uow.executions.cas_transition(
            "run_cp_1", expected_version=1, target_status=ExecutionStatus.WAITING
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_cp_1",
                step_index=1,
                current_node_id="s1",
                next_node_id="s2",
                completed_node_ids=["s1"],
            )
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_cp_1",
                step_index=2,
                current_node_id="s2",
                next_node_id="s3",
                completed_node_ids=["s1", "s2"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 5.0,
                    wait_seconds=60.0,
                ),
                recoverable=True,
            )
        )
        uow.commit()

    with UnitOfWork(exec_session_factory) as uow:
        latest = uow.checkpoints.get_latest("run_cp_1")
        assert latest is not None
        assert latest.step_index == 2
        assert latest.next_node_id == "s3"
        assert len(uow.checkpoints.list_for_run("run_cp_1")) == 2

        due = uow.checkpoints.list_due_waits(now_ts=now)
        assert len(due) == 1
        assert due[0].run_id == "run_cp_1"

        recoverable = uow.executions.list_recoverable_runs()
        assert [r.run_id for r in recoverable] == ["run_cp_1"]
        assert len(uow.executions.list_runs(account_name="acc2")) == 1
        assert (
            len(
                uow.executions.list_runs(
                    account_name="acc2",
                    task_name="wait_task",
                    execution_status=ExecutionStatus.WAITING,
                    limit=10,
                    offset=0,
                )
            )
            == 1
        )
        assert uow.executions.list_runs(offset=10, limit=5) == []
        assert uow.executions.get_snapshot("missing_run") is None
        assert (
            uow.executions.cas_transition(
                "missing_run",
                expected_version=1,
                target_status=ExecutionStatus.RUNNING,
            )
            is False
        )
        assert uow.checkpoints.get_latest("missing_run") is None

    # Update existing step_index checkpoint & transition with failure_code/error_message
    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_cp_1",
                step_index=2,
                current_node_id="s2",
                next_node_id="s4",
                completed_node_ids=["s1", "s2"],
                recoverable=False,
                non_recoverable_reason="manual_stop",
            )
        )
        assert (
            uow.executions.cas_transition(
                "run_cp_1",
                expected_version=2,
                target_status=ExecutionStatus.FAILED,
                business_status=BusinessResult.FAILED,
                failure_code="wait_timeout",
                error_message="deadline exceeded",
            )
            is True
        )
        uow.commit()

    with UnitOfWork(exec_session_factory) as uow:
        latest = uow.checkpoints.get_latest("run_cp_1")
        assert latest is not None
        assert latest.next_node_id == "s4"
        assert latest.recoverable is False
        row = uow.executions.get_by_run_id("run_cp_1")
        assert row is not None
        assert row.failure_code == "wait_timeout"
        assert row.error_message == "deadline exceeded"


def test_cas_transition_stale_version_against_terminal_run_returns_false(
    exec_session_factory,
):
    snap = build_execution_snapshot(
        run_id="run_cas_race",
        account_name="acc1",
        task_name="daily",
        config_revision="rev1",
        graph_definition={"entry": "n1"},
    )
    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
        # Worker A transitions RUNNING (v1) -> SUCCEEDED (v2, terminal)
        assert (
            uow.executions.cas_transition(
                "run_cas_race",
                expected_version=1,
                target_status=ExecutionStatus.SUCCEEDED,
                business_status=BusinessResult.CONFIRMED,
            )
            is True
        )
        # Worker B with stale version=1 tries RUNNING -> WAITING: must return False, NOT raise
        assert (
            uow.executions.cas_transition(
                "run_cas_race",
                expected_version=1,
                target_status=ExecutionStatus.WAITING,
            )
            is False
        )
        # Current version=2 attempting illegal transition from terminal still raises
        with pytest.raises(InvalidStateTransitionError):
            uow.executions.cas_transition(
                "run_cas_race",
                expected_version=2,
                target_status=ExecutionStatus.RUNNING,
            )
        uow.commit()


def test_list_due_waits_excludes_stale_steps_and_non_waiting_runs(exec_session_factory):
    now = time.time()

    def _snap(run_id: str):
        return build_execution_snapshot(
            run_id=run_id,
            account_name="acc_wait",
            task_name="wait_task",
            config_revision="rev1",
            graph_definition={"entry": "s1"},
        )

    with UnitOfWork(exec_session_factory, immediate_write=True) as uow:
        # 1. Active WAITING run whose latest step (step 2) is a due wait -> MUST be returned
        uow.executions.create_run(
            _snap("run_active_wait"), initial_status=ExecutionStatus.RUNNING
        )
        uow.executions.cas_transition(
            "run_active_wait",
            expected_version=1,
            target_status=ExecutionStatus.WAITING,
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_active_wait",
                step_index=1,
                current_node_id="s1",
                next_node_id="s2",
                completed_node_ids=["s1"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 100.0,
                    wait_seconds=10.0,
                ),
                recoverable=True,
            )
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_active_wait",
                step_index=2,
                current_node_id="s2",
                next_node_id="s3",
                completed_node_ids=["s1", "s2"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 5.0,
                    wait_seconds=10.0,
                ),
                recoverable=True,
            )
        )

        # 2. WAITING run whose step 1 was a due wait, but step 2 moved past wait -> MUST NOT be returned
        uow.executions.create_run(
            _snap("run_superseded_wait"), initial_status=ExecutionStatus.RUNNING
        )
        uow.executions.cas_transition(
            "run_superseded_wait",
            expected_version=1,
            target_status=ExecutionStatus.WAITING,
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_superseded_wait",
                step_index=1,
                current_node_id="s1",
                next_node_id="s2",
                completed_node_ids=["s1"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 50.0,
                    wait_seconds=10.0,
                ),
                recoverable=True,
            )
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_superseded_wait",
                step_index=2,
                current_node_id="s2",
                next_node_id="s3",
                completed_node_ids=["s1", "s2"],
                recoverable=True,
            )
        )

        # 3. Terminal (SUCCEEDED) run whose latest checkpoint was a due wait -> MUST NOT be returned
        uow.executions.create_run(
            _snap("run_completed_wait"), initial_status=ExecutionStatus.RUNNING
        )
        uow.executions.cas_transition(
            "run_completed_wait",
            expected_version=1,
            target_status=ExecutionStatus.SUCCEEDED,
            business_status=BusinessResult.CONFIRMED,
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_completed_wait",
                step_index=1,
                current_node_id="s1",
                next_node_id="s2",
                completed_node_ids=["s1"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 20.0,
                    wait_seconds=10.0,
                ),
                recoverable=True,
            )
        )

        # 4. RUNNING run whose latest checkpoint was a due wait -> MUST NOT be returned
        uow.executions.create_run(
            _snap("run_already_running"), initial_status=ExecutionStatus.RUNNING
        )
        uow.checkpoints.save_checkpoint(
            DurableCheckpoint(
                run_id="run_already_running",
                step_index=1,
                current_node_id="s1",
                next_node_id="s2",
                completed_node_ids=["s1"],
                wait_condition=WaitCondition(
                    kind=WaitKind.LONG_TIMER,
                    resume_deadline=now - 10.0,
                    wait_seconds=10.0,
                ),
                recoverable=True,
            )
        )
        uow.commit()

    with UnitOfWork(exec_session_factory) as uow:
        due = uow.checkpoints.list_due_waits(now_ts=now)
        assert [(cp.run_id, cp.step_index) for cp in due] == [("run_active_wait", 2)]
