import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import UnitOfWork
from tg_signer.core.flow_checkpoint_adapter import (
    InMemoryCheckpointSink,
    NonRecoverableCheckpointError,
    resume_pulseflow_from_checkpoint,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import DurableCheckpoint
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    TERMINAL_FAIL_ID,
    ActionNode,
    ExecutionGraph,
    FlowSignal,
    NodeStatus,
    StepOutcome,
    TerminalPolicy,
)


class _DbCheckpointSink:
    def __init__(self, factory) -> None:
        self._factory = factory

    def save(self, checkpoint: DurableCheckpoint) -> None:
        with UnitOfWork(self._factory, immediate_write=True) as uow:
            uow.checkpoints.save_checkpoint(checkpoint)
            uow.commit()

    def load_latest(self, run_id: str):
        with UnitOfWork(self._factory) as uow:
            return uow.checkpoints.get_latest(run_id)


@pytest.mark.asyncio
async def test_pulseflow_persists_checkpoints_and_resumes_skipping_completed(tmp_path):
    engine_db = create_engine(
        f"sqlite:///{tmp_path / 'cp_resume.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine_db)
    factory = sessionmaker(bind=engine_db, autoflush=False, autocommit=False)
    sink = _DbCheckpointSink(factory)

    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id="step_3"),
            "step_3": ActionNode(id="step_3", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    pf_engine = PulseFlowEngine()
    executed_before_crash: list[str] = []

    async def crashing_executor(node, ctx):
        executed_before_crash.append(node.id)
        if node.id == "step_1":
            ctx.set_var("step1_marker", "carried_over")
            return StepOutcome(
                node_id="step_1", status=NodeStatus.SUCCESS, output_text="s1 ok"
            )
        # Simulate worker interruption/SIGTERM during step_2 before finish hook
        raise asyncio.CancelledError("simulated worker crash")

    with pytest.raises(asyncio.CancelledError, match="simulated worker crash"):
        await run_pulseflow_with_checkpoints(
            pf_engine,
            graph,
            ScopedFlowContext(),
            crashing_executor,
            run_id="run_resume_db",
            sink=sink,
        )

    assert executed_before_crash == ["step_1", "step_2"]
    latest = sink.load_latest("run_resume_db")
    assert latest is not None
    assert latest.current_node_id == "step_1"
    assert latest.next_node_id == "step_2"
    assert latest.recoverable is True

    # Resume on a fresh context: must skip step_1 and execute step_2 -> step_3
    executed_after_resume: list[str] = []
    seen_vars: list[object] = []

    async def healthy_executor(node, ctx):
        executed_after_resume.append(node.id)
        if node.id == "step_2":
            seen_vars.append(ctx.get_var("step1_marker"))
        return StepOutcome(
            node_id=node.id, status=NodeStatus.SUCCESS, output_text=f"{node.id} ok"
        )

    res = await resume_pulseflow_from_checkpoint(
        pf_engine,
        graph,
        ScopedFlowContext(),
        healthy_executor,
        run_id="run_resume_db",
        sink=sink,
    )
    assert res["status"] == "success"
    assert executed_after_resume == ["step_2", "step_3"]
    assert seen_vars == ["carried_over"]
    final_cp = sink.load_latest("run_resume_db")
    assert final_cp is not None
    assert final_cp.completed_node_ids == ["step_1", "step_2", "step_3"]
    assert set(final_cp.node_results.keys()) == {"step_1", "step_2", "step_3"}
    assert final_cp.node_results["step_1"]["output_text"] == "s1 ok"
    assert final_cp.node_results["step_2"]["output_text"] == "step_2 ok"
    assert final_cp.node_results["step_3"]["output_text"] == "step_3 ok"

    # Attempting to resume after terminal step must raise NonRecoverableCheckpointError
    with pytest.raises(
        NonRecoverableCheckpointError, match="no resumable next_node_id"
    ):
        await resume_pulseflow_from_checkpoint(
            pf_engine,
            graph,
            ScopedFlowContext(),
            healthy_executor,
            run_id="run_resume_db",
            sink=sink,
        )


@pytest.mark.asyncio
async def test_resume_blocks_non_recoverable_uncertain_checkpoint():
    sink = InMemoryCheckpointSink()
    sink.save(
        DurableCheckpoint(
            run_id="run_uncertain",
            step_index=1,
            current_node_id="step_1",
            next_node_id="step_2",
            completed_node_ids=["step_1"],
            recoverable=False,
            non_recoverable_reason="action_side_effect_uncertain",
        )
    )
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    pf_engine = PulseFlowEngine()

    async def never_called(node, ctx):
        raise AssertionError("must not execute non-recoverable checkpoint")

    with pytest.raises(
        NonRecoverableCheckpointError, match="action_side_effect_uncertain"
    ):
        await resume_pulseflow_from_checkpoint(
            pf_engine,
            graph,
            ScopedFlowContext(),
            never_called,
            run_id="run_uncertain",
            sink=sink,
        )

    with pytest.raises(NonRecoverableCheckpointError, match="No checkpoint found"):
        await resume_pulseflow_from_checkpoint(
            pf_engine,
            graph,
            ScopedFlowContext(),
            never_called,
            run_id="missing_run",
            sink=sink,
        )


@pytest.mark.asyncio
async def test_checkpoint_adapter_captures_receipts_and_forwards_hook():
    from tg_signer.core.operation_receipts import (
        OperationAttemptState,
        OperationReceipt,
    )

    sink = InMemoryCheckpointSink()
    graph = ExecutionGraph(
        entry_node_id="s1",
        nodes={"s1": ActionNode(id="s1", next_node_id=TERMINAL_COMPLETE_ID)},
    )
    ctx = ScopedFlowContext()
    ctx.operation_receipts.append(
        OperationReceipt(
            operation_id="op_1",
            node_id="s1",
            attempt=1,
            kind="send_message",
            state=OperationAttemptState.ATTEMPTED,
        )
    )
    hook_seen: list[str] = []

    async def on_finish(node, outcome, _ctx):
        hook_seen.append(node.id)

    async def ok_exec(node, _ctx):
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ctx,
        ok_exec,
        run_id="run_receipts",
        sink=sink,
        on_step_finish=on_finish,
    )
    assert hook_seen == ["s1"]
    cps = sink.list_for_run("run_receipts")
    assert len(cps) == 1
    assert cps[0].recoverable is False
    assert cps[0].non_recoverable_reason == "action_side_effect_uncertain"


@pytest.mark.asyncio
async def test_failed_node_checkpoint_records_terminal_fail_and_blocks_resume():
    sink = InMemoryCheckpointSink()
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    pf_engine = PulseFlowEngine()

    async def failing_executor(node, _ctx):
        return StepOutcome(
            node_id=node.id,
            status=NodeStatus.FAILED,
            output_text="boom",
        )

    res = await run_pulseflow_with_checkpoints(
        pf_engine,
        graph,
        ScopedFlowContext(),
        failing_executor,
        run_id="run_failed_step",
        sink=sink,
    )
    assert res["status"] == "failed"
    latest = sink.load_latest("run_failed_step")
    assert latest is not None
    assert latest.current_node_id == "step_1"
    assert latest.next_node_id == TERMINAL_FAIL_ID
    assert latest.node_results["step_1"]["error"] == "boom"

    async def should_not_run(node, _ctx):
        raise AssertionError(f"must not resume past failure into {node.id}")

    with pytest.raises(
        NonRecoverableCheckpointError, match="no resumable next_node_id"
    ):
        await resume_pulseflow_from_checkpoint(
            pf_engine,
            graph,
            ScopedFlowContext(),
            should_not_run,
            run_id="run_failed_step",
            sink=sink,
        )


def test_resolve_next_transition_matches_all_engine_routing_rules():
    graph = ExecutionGraph(
        entry_node_id="n1",
        error_handler_node_id="global_err",
        nodes={
            "n1": ActionNode(
                id="n1",
                next_node_id="n2",
                terminal_policy=TerminalPolicy.STOP_FLOW,
            ),
            "n2": ActionNode(
                id="n2",
                next_node_id="n3",
                terminal_policy=TerminalPolicy.BRANCH_TO,
                terminal_branch_target="done_branch",
            ),
            "n3": ActionNode(
                id="n3",
                next_node_id="n4",
                on_failure_node_id="local_err",
            ),
            "global_err": ActionNode(id="global_err", next_node_id=TERMINAL_FAIL_ID),
        },
    )
    n1, n2, n3, global_err = (
        graph.nodes["n1"],
        graph.nodes["n2"],
        graph.nodes["n3"],
        graph.nodes["global_err"],
    )

    # HALT_SUCCESS -> TERMINAL_COMPLETE_ID
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n1,
        StepOutcome(
            node_id="n1", status=NodeStatus.SUCCESS, signal=FlowSignal.HALT_SUCCESS
        ),
    )
    assert (nxt, err, halt) == (TERMINAL_COMPLETE_ID, None, True)

    # HALT_FAIL -> TERMINAL_FAIL_ID with error
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n1,
        StepOutcome(
            node_id="n1",
            status=NodeStatus.FAILED,
            signal=FlowSignal.HALT_FAIL,
            output_text="explicit halt fail",
        ),
    )
    assert (nxt, err, halt) == (TERMINAL_FAIL_ID, "explicit halt fail", True)

    # BRANCH -> normalized target
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n1,
        StepOutcome(
            node_id="n1",
            status=NodeStatus.SUCCESS,
            signal=FlowSignal.BRANCH,
            target_node_id="COMPLETE",
        ),
    )
    assert (nxt, err, halt) == (TERMINAL_COMPLETE_ID, None, False)

    # matched_terminal + STOP_FLOW -> TERMINAL_COMPLETE_ID
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n1,
        StepOutcome(node_id="n1", status=NodeStatus.SUCCESS, matched_terminal=True),
    )
    assert (nxt, err, halt) == (TERMINAL_COMPLETE_ID, None, True)

    # matched_terminal + BRANCH_TO -> terminal_branch_target
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n2,
        StepOutcome(node_id="n2", status=NodeStatus.SUCCESS, matched_terminal=True),
    )
    assert (nxt, err, halt) == ("done_branch", None, False)

    # Failure with node on_failure_node_id -> local_err
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n3,
        StepOutcome(node_id="n3", status=NodeStatus.FAILED, output_text="n3 err"),
    )
    assert (nxt, err, halt) == ("local_err", "n3 err", False)

    # Failure without node on_failure_node_id -> graph error_handler_node_id
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        n1,
        StepOutcome(node_id="n1", status=NodeStatus.FAILED, output_text="n1 err"),
    )
    assert (nxt, err, halt) == ("global_err", "n1 err", False)

    # Failure inside global_err itself -> must not self-loop, goes to TERMINAL_FAIL_ID
    nxt, err, halt = PulseFlowEngine.resolve_next_transition(
        graph,
        global_err,
        StepOutcome(
            node_id="global_err", status=NodeStatus.FAILED, output_text="err failed"
        ),
    )
    assert (nxt, err, halt) == (TERMINAL_FAIL_ID, "err failed", False)
