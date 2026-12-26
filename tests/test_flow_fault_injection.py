"""Fault-injection tests for Durable PulseFlow (Batch 3b).

Covers:
1. Crash before external execution (not_started -> safe resume, 0 duplicate ops)
2. Crash after external execution before receipt persisted (attempted -> UNCERTAIN, 0 resends)
3. Crash after node completed (checkpointed -> resume skips completed, 0 duplicate ops)
4. Transient DB unavailability (bounded retry recovers without state loss)
5. SQLite write-lock contention (concurrent claimers/CAS -> exact single winner, 0 corruption)
6. User cancellation (graceful unwind, CANCELLED/UNCERTAIN convergence, 0 leaked background tasks)
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    DbOperationIntentSink,
    DurableWaitScheduler,
    UnitOfWork,
    run_with_sqlite_retry,
)
from tg_signer.core.flow_checkpoint_adapter import (
    resume_pulseflow_from_checkpoint,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    DurableCheckpoint,
    ExecutionStatus,
    WaitKind,
    build_execution_snapshot,
)
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    ActionNode,
    ExecutionGraph,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import (
    UncertainSideEffectError,
    inspect_run_side_effect_safety,
)
from tg_signer.core.flow_wait_scheduler import build_wait_condition
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    mark_operation_attempted,
)
from tg_signer.runtime.supervisor import TaskSupervisor


class _DbCheckpointSink:
    def __init__(self, factory) -> None:
        self._factory = factory

    def save(self, checkpoint: DurableCheckpoint) -> None:
        def _op():
            with UnitOfWork(self._factory, immediate_write=True) as uow:
                uow.checkpoints.save_checkpoint(checkpoint)
                uow.commit()

        run_with_sqlite_retry(_op)

    def load_latest(self, run_id: str):
        with UnitOfWork(self._factory) as uow:
            return uow.checkpoints.get_latest(run_id)


@pytest.fixture
def fi_session_factory(tmp_path):
    factory = _fault_injection_session_factory(tmp_path)
    yield factory
    factory.kw["bind"].dispose()


def _fault_injection_session_factory(path: Path):
    engine = create_engine(
        f"sqlite:///{path / 'fault_injection.db'}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_wal(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _restart_graph() -> ExecutionGraph:
    return ExecutionGraph(
        entry_node_id="send_confirmation",
        nodes={
            "send_confirmation": ActionNode(
                id="send_confirmation", next_node_id="claim_reward"
            ),
            "claim_reward": ActionNode(
                id="claim_reward", next_node_id=TERMINAL_COMPLETE_ID
            ),
        },
    )


def _record_external_operation(path: Path, node_id: str) -> None:
    mark_operation_attempted()
    with (path / "mock_telegram.log").open("a", encoding="utf-8") as log:
        log.write(f"{node_id}\n")


async def _run_worker_until_killed(path: Path, kill_point: str) -> None:
    """Run in a separate interpreter so SIGKILL bypasses every cleanup hook."""
    factory = _fault_injection_session_factory(path)

    async def execute(node, ctx):
        if node.id == "claim_reward" and kill_point == "before_operation":
            os.kill(os.getpid(), signal.SIGKILL)
        _record_external_operation(path, node.id)
        if node.id == "claim_reward" and kill_point == "after_operation":
            os.kill(os.getpid(), signal.SIGKILL)
        if node.id == "send_confirmation":
            ctx.set_var("confirmed_points", 12)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    async def after_checkpoint(node, _outcome, _ctx):
        if node.id == "send_confirmation" and kill_point == "after_checkpoint":
            os.kill(os.getpid(), signal.SIGKILL)

    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        _restart_graph(),
        ScopedFlowContext(),
        execute,
        run_id="restarted_workflow",
        sink=_DbCheckpointSink(factory),
        intent_sink=DbOperationIntentSink(factory),
        on_step_finish=after_checkpoint,
    )


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="Requires POSIX SIGKILL")
@pytest.mark.parametrize(
    "kill_point", ["before_operation", "after_operation", "after_checkpoint"]
)
@pytest.mark.asyncio
async def test_worker_sigkill_recovers_from_sqlite_without_repeating_external_operations(
    tmp_path, kill_point
):
    repo_root = Path(__file__).resolve().parents[1]
    isolated_env = {
        **os.environ,
        "PYTHONPATH": str(repo_root),
        "APP_DATA_DIR": str(tmp_path),
        "DATA_DIR": str(tmp_path),
    }
    isolated_env.pop("APP_DATABASE_URL", None)
    worker = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-c",
            "import asyncio, sys; from pathlib import Path; "
            "from tests.test_flow_fault_injection import _run_worker_until_killed; "
            "asyncio.run(_run_worker_until_killed(Path(sys.argv[1]), sys.argv[2]))",
            str(tmp_path),
            kill_point,
        ],
        cwd=tmp_path,
        env=isolated_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert worker.returncode == -signal.SIGKILL, worker.stderr

    factory = _fault_injection_session_factory(tmp_path)
    checkpoint_sink = _DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    log_path = tmp_path / "mock_telegram.log"
    initial_operations = log_path.read_text(encoding="utf-8").splitlines()
    assert initial_operations == (
        ["send_confirmation", "claim_reward"]
        if kill_point == "after_operation"
        else ["send_confirmation"]
    )

    async def resume_operation(node, ctx):
        assert node.id == "claim_reward"
        assert ctx.get("vars.confirmed_points") == 12
        _record_external_operation(tmp_path, node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    try:
        resume = resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            _restart_graph(),
            ScopedFlowContext(),
            resume_operation,
            run_id="restarted_workflow",
            sink=checkpoint_sink,
            intent_sink=intent_sink,
        )
        if kill_point in {"before_operation", "after_operation"}:
            # PERF-1 将 planned+attempted 合并为进入节点执行器前的单次 ATTEMPTED 落库，
            # 进程在进入 claim_reward 执行器后被 SIGKILL（即使尚未触发外部 RPC）会更保守地
            # 进入 UNCERTAIN 阻断，避免在崩溃边界发生重复发送。
            with pytest.raises(UncertainSideEffectError):
                await resume
            expected_ops = (
                ["send_confirmation", "claim_reward"]
                if kill_point == "after_operation"
                else ["send_confirmation"]
            )
            assert log_path.read_text(encoding="utf-8").splitlines() == expected_ops
        else:
            result = await resume
            assert result["status"] == "success"
            assert result["path"] == ["claim_reward"]
            assert log_path.read_text(encoding="utf-8").splitlines() == [
                "send_confirmation",
                "claim_reward",
            ]
    finally:
        factory.kw["bind"].dispose()


@pytest.mark.asyncio
async def test_fi_1_crash_before_external_operation_resumes_safely_without_duplicate(
    fi_session_factory,
):
    cp_sink = _DbCheckpointSink(fi_session_factory)
    intent_sink = DbOperationIntentSink(fi_session_factory)
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    step1_ops = 0
    step2_ops = 0

    async def crash_before_step2_send(node, _ctx):
        nonlocal step1_ops
        if node.id == "step_1":
            mark_operation_attempted()
            step1_ops += 1
            return StepOutcome(node_id="step_1", status=NodeStatus.SUCCESS)
        # Crash BEFORE mark_operation_attempted() -> intent stays NOT_STARTED
        raise asyncio.CancelledError("worker killed before step_2 send")

    with pytest.raises(asyncio.CancelledError):
        await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            crash_before_step2_send,
            run_id="fi_crash_before_op",
            sink=cp_sink,
            intent_sink=intent_sink,
        )

    assert step1_ops == 1
    assert step2_ops == 0
    # Intent for step_2 is NOT_STARTED -> safe to resume
    assert (
        inspect_run_side_effect_safety("fi_crash_before_op", intent_sink).safe_to_resume
        is True
    )

    async def healthy_exec(node, _ctx):
        nonlocal step1_ops, step2_ops
        mark_operation_attempted()
        if node.id == "step_1":
            step1_ops += 1
        else:
            step2_ops += 1
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await resume_pulseflow_from_checkpoint(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        healthy_exec,
        run_id="fi_crash_before_op",
        sink=cp_sink,
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    assert step1_ops == 1
    assert step2_ops == 1


@pytest.mark.asyncio
async def test_fi_2_crash_after_external_op_before_receipt_becomes_uncertain_no_resend(
    fi_session_factory,
):
    cp_sink = _DbCheckpointSink(fi_session_factory)
    intent_sink = DbOperationIntentSink(fi_session_factory)
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    step2_external_sends = 0

    async def crash_after_step2_send(node, _ctx):
        nonlocal step2_external_sends
        if node.id == "step_1":
            return StepOutcome(node_id="step_1", status=NodeStatus.SUCCESS)
        mark_operation_attempted()
        step2_external_sends += 1
        # Simulate crash right after send, before receipt confirmation
        raise asyncio.CancelledError("SIGKILL after external send")

    with pytest.raises(asyncio.CancelledError):
        await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            crash_after_step2_send,
            run_id="fi_crash_after_send",
            sink=cp_sink,
            intent_sink=intent_sink,
        )

    assert step2_external_sends == 1
    uncertain = intent_sink.list_uncertain_for_run("fi_crash_after_send")
    assert len(uncertain) == 1
    assert uncertain[0].state == OperationAttemptState.UNKNOWN

    async def resend_exec(node, _ctx):
        nonlocal step2_external_sends
        step2_external_sends += 1
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    with pytest.raises(UncertainSideEffectError):
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            resend_exec,
            run_id="fi_crash_after_send",
            sink=cp_sink,
            intent_sink=intent_sink,
        )
    assert step2_external_sends == 1


@pytest.mark.asyncio
async def test_fi_3_crash_after_node_completed_skips_completed_without_state_loss(
    fi_session_factory,
):
    cp_sink = _DbCheckpointSink(fi_session_factory)
    intent_sink = DbOperationIntentSink(fi_session_factory)
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    executed: list[str] = []

    async def ok_exec(node, ctx):
        mark_operation_attempted()
        executed.append(node.id)
        if node.id == "step_1":
            ctx.set_var("checkin_streak", "preserved_42")
        return StepOutcome(
            node_id=node.id, status=NodeStatus.SUCCESS, output_text=f"out:{node.id}"
        )

    async def crash_right_after_step1_checkpoint(node, _outcome, _ctx):
        if node.id == "step_1":
            raise asyncio.CancelledError("crash after step_1 checkpoint persisted")

    with pytest.raises(asyncio.CancelledError):
        await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            ok_exec,
            run_id="fi_crash_after_node",
            sink=cp_sink,
            intent_sink=intent_sink,
            on_step_finish=crash_right_after_step1_checkpoint,
        )

    assert executed == ["step_1"]
    res = await resume_pulseflow_from_checkpoint(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        ok_exec,
        run_id="fi_crash_after_node",
        sink=cp_sink,
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    assert executed == ["step_1", "step_2"]
    latest = cp_sink.load_latest("fi_crash_after_node")
    assert latest is not None
    assert latest.variables.get("checkin_streak") == "preserved_42"
    assert set(latest.node_results.keys()) == {"step_1", "step_2"}


def test_fi_4_transient_db_unavailability_recovers_via_bounded_retry(
    fi_session_factory,
):
    intent_sink = DbOperationIntentSink(fi_session_factory)
    attempts = 0
    real_factory = fi_session_factory

    def flaky_factory():
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OperationalError(
                "BEGIN IMMEDIATE", {}, Exception("database is locked")
            )
        return real_factory()

    flaky_sink = DbOperationIntentSink(flaky_factory)
    flaky_sink.record_planned(
        operation_id="fi_db_flaky:s1:1",
        run_id="fi_db_flaky",
        node_id="s1",
        attempt=1,
        kind="telegram",
    )
    assert attempts == 3
    persisted = intent_sink.list_for_run("fi_db_flaky")
    assert len(persisted) == 1
    assert persisted[0].state == OperationAttemptState.NOT_STARTED


def test_fi_5_sqlite_write_lock_contention_exact_single_cas_winner(
    fi_session_factory,
):
    scheduler = DurableWaitScheduler(fi_session_factory)
    now = time.time()
    snap = build_execution_snapshot(
        run_id="fi_lock_race",
        account_name="acc_race",
        task_name="daily",
        config_revision="r1",
        graph_definition={"entry": "w1"},
    )
    with UnitOfWork(fi_session_factory, immediate_write=True) as uow:
        uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
        uow.commit()

    wc = build_wait_condition(WaitKind.LONG_TIMER, wait_seconds=1.0, now_ts=now - 10.0)
    cp = DurableCheckpoint(
        run_id="fi_lock_race",
        step_index=1,
        current_node_id="w1",
        next_node_id="w2",
        completed_node_ids=["w1"],
        recoverable=True,
    )
    assert scheduler.suspend_run_for_wait(
        run_id="fi_lock_race",
        expected_version=1,
        checkpoint=cp,
        wait_condition=wc,
    )

    def _claim_worker(_idx: int):
        return DurableWaitScheduler(fi_session_factory).claim_due_waits(now_ts=now)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_claim_worker, range(6)))

    winners = [r for r in results if r]
    assert len(winners) == 1
    assert winners[0][0].run_id == "fi_lock_race"
    assert winners[0][0].state_version == 3


@pytest.mark.asyncio
async def test_fi_6_user_cancellation_unwinds_cleanly_without_task_leak(
    fi_session_factory,
):
    supervisor = TaskSupervisor()
    cp_sink = _DbCheckpointSink(fi_session_factory)
    intent_sink = DbOperationIntentSink(fi_session_factory)

    snap = build_execution_snapshot(
        run_id="fi_user_cancel",
        account_name="acc_c",
        task_name="cancel_task",
        config_revision="r1",
        graph_definition={"entry": "slow_step"},
    )
    with UnitOfWork(fi_session_factory, immediate_write=True) as uow:
        uow.executions.create_run(snap, initial_status=ExecutionStatus.RUNNING)
        uow.commit()

    graph = ExecutionGraph(
        entry_node_id="slow_step",
        nodes={
            "slow_step": ActionNode(id="slow_step", next_node_id=TERMINAL_COMPLETE_ID)
        },
    )
    started = asyncio.Event()

    async def slow_executor(_node, _ctx):
        started.set()
        await asyncio.sleep(30.0)
        return StepOutcome(node_id="slow_step", status=NodeStatus.SUCCESS)

    async def run_job():
        try:
            await run_pulseflow_with_checkpoints(
                PulseFlowEngine(),
                graph,
                ScopedFlowContext(),
                slow_executor,
                run_id="fi_user_cancel",
                sink=cp_sink,
                intent_sink=intent_sink,
            )
        except asyncio.CancelledError:
            with UnitOfWork(fi_session_factory, immediate_write=True) as uow:
                uow.executions.cas_transition(
                    "fi_user_cancel",
                    expected_version=1,
                    target_status=ExecutionStatus.CANCELLED,
                )
                uow.commit()
            raise

    task = supervisor.spawn(run_job(), name="fi_cancel_job")
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await supervisor.shutdown(timeout=2.0)

    assert task.cancelled() is True
    assert supervisor.active_count() == 0
    with UnitOfWork(fi_session_factory) as uow:
        row = uow.executions.get_by_run_id("fi_user_cancel")
        assert row is not None
        assert row.execution_status == ExecutionStatus.CANCELLED.value
