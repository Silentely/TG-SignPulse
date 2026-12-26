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
async def test_failed_gateway_node_keeps_retry_budget_exhausted_after_resume():
    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node
    from tg_signer.core.gateway.rate_limit import FloodWaitActiveError

    engine = PulseFlowEngine()
    graph = ExecutionGraph(entry_node_id="read", nodes={"read": ActionNode(id="read")})
    sink = InMemoryCheckpointSink()
    requests = 0

    async def read(node, ctx):
        nonlocal requests
        requests += 1
        raise FloodWaitActiveError("acc", 60, 100)

    async def run(operation):
        return await operation(
            engine, graph, ScopedFlowContext(), read, run_id="gateway", sink=sink
        )

    initial = await run(run_pulseflow_with_checkpoints)
    resumed = await run(retry_pulseflow_from_failed_node)
    assert initial["status"] == resumed["status"] == "failed"
    assert initial["gateway_retried"] is resumed["gateway_retried"] is True
    assert requests == 1


@pytest.mark.asyncio
async def test_gateway_circuit_breaker_persists_terminal_checkpoint_without_replay(
    tmp_path,
):
    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node

    db = create_engine(f"sqlite:///{tmp_path / 'breaker.db'}")
    Base.metadata.create_all(bind=db)
    sink = _DbCheckpointSink(sessionmaker(bind=db))
    graph = ExecutionGraph(
        entry_node_id="read",
        consecutive_failure_limit=1,
        nodes={
            "read": ActionNode(id="read", on_failure_node_id="fallback"),
            "fallback": ActionNode(id="fallback"),
        },
    )
    calls = []

    async def execute(node, ctx):
        calls.append(node.id)
        error = ConnectionResetError("connection reset")
        error.gateway_retried = True
        return StepOutcome(node_id=node.id, status=NodeStatus.FAILED, error=error)

    async def run(operation):
        return await operation(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            execute,
            run_id="breaker",
            sink=sink,
        )

    try:
        initial = await run(run_pulseflow_with_checkpoints)
        assert initial["status"] == "failed"
        assert "Circuit breaker triggered" in initial["error"]
        latest = sink.load_latest("breaker")
        assert latest is not None
        assert latest.current_node_id == "read"
        assert latest.next_node_id == TERMINAL_FAIL_ID
        assert latest.node_results["read"]["gateway_retried"] is True
        resumed = await run(retry_pulseflow_from_failed_node)
        assert resumed["status"] == "failed"
        assert resumed["error"] == initial["error"]
        assert resumed["gateway_retried"] is True
        assert calls == ["read"]
    finally:
        db.dispose()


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
async def test_resume_and_retry_verify_checkpoint_identity_and_preserve_low_level_default():
    from tg_signer.core.flow_checkpoint_adapter import (
        CheckpointRevisionMismatchError,
        retry_pulseflow_from_failed_node,
    )
    from tg_signer.core.flow_durable import graph_hash

    graph_v1 = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0", params={"text": "a"}, next_node_id="step_1"
            ),
            "step_1": ActionNode(
                id="step_1", params={"text": "b"}, next_node_id=TERMINAL_COMPLETE_ID
            ),
        },
    )
    graph_v2 = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0", params={"text": "a"}, next_node_id="step_1"
            ),
            "step_1": ActionNode(
                id="step_1",
                params={"text": "changed"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    h1 = graph_hash(graph_v1)
    h2 = graph_hash(graph_v2)
    assert h1 != h2

    # 1) 低层 expected_*=None 对无身份旧检查点保持原行为
    legacy_sink = InMemoryCheckpointSink()
    legacy_sink.save(
        DurableCheckpoint(
            run_id="run_legacy",
            step_index=1,
            current_node_id="step_0",
            next_node_id="step_1",
            completed_node_ids=["step_0"],
            recoverable=True,
        )
    )
    executed: list[str] = []

    async def ok_exec(node, _ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await resume_pulseflow_from_checkpoint(
        PulseFlowEngine(),
        graph_v1,
        ScopedFlowContext(),
        ok_exec,
        run_id="run_legacy",
        sink=legacy_sink,
    )
    assert res["status"] == "success"
    assert executed == ["step_1"]

    # 2) 提供 expected_graph_hash 时，无身份旧检查点必须被拒绝且不执行任何节点
    legacy_sink2 = InMemoryCheckpointSink()
    legacy_sink2.save(
        DurableCheckpoint(
            run_id="run_legacy_strict",
            step_index=1,
            current_node_id="step_0",
            next_node_id="step_1",
            completed_node_ids=["step_0"],
            recoverable=True,
        )
    )
    executed.clear()
    with pytest.raises(CheckpointRevisionMismatchError) as exc_info:
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            graph_v1,
            ScopedFlowContext(),
            ok_exec,
            run_id="run_legacy_strict",
            sink=legacy_sink2,
            expected_config_revision="rev1",
            expected_graph_hash=h1,
        )
    assert executed == []
    assert exc_info.value.non_retryable is True
    assert exc_info.value.failure_code == "checkpoint_revision_mismatch"
    assert "<empty>" in str(exc_info.value)

    # 3) 图哈希或修订不一致时拒绝恢复与失败节点重试；一致时沿用原身份
    sink = InMemoryCheckpointSink()
    sink.save(
        DurableCheckpoint(
            run_id="run_id_check",
            step_index=1,
            current_node_id="step_0",
            next_node_id="step_1",
            completed_node_ids=["step_0"],
            config_revision="rev1",
            graph_hash=h1,
            recoverable=True,
        )
    )
    with pytest.raises(CheckpointRevisionMismatchError):
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            graph_v2,
            ScopedFlowContext(),
            ok_exec,
            run_id="run_id_check",
            sink=sink,
            expected_config_revision="rev1",
            expected_graph_hash=h2,
        )
    with pytest.raises(CheckpointRevisionMismatchError):
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            graph_v1,
            ScopedFlowContext(),
            ok_exec,
            run_id="run_id_check",
            sink=sink,
            expected_config_revision="rev2",
            expected_graph_hash=h1,
        )
    assert executed == []

    # 一致时恢复成功，且新检查点沿用 latest 身份
    res_ok = await resume_pulseflow_from_checkpoint(
        PulseFlowEngine(),
        graph_v1,
        ScopedFlowContext(),
        ok_exec,
        run_id="run_id_check",
        sink=sink,
        expected_config_revision="rev1",
        expected_graph_hash=h1,
    )
    assert res_ok["status"] == "success"
    assert executed == ["step_1"]
    final_cp = sink.load_latest("run_id_check")
    assert final_cp is not None
    assert final_cp.config_revision == "rev1"
    assert final_cp.graph_hash == h1

    # 失败节点重试分支同样受 expected 校验保护
    fail_sink = InMemoryCheckpointSink()
    fail_sink.save(
        DurableCheckpoint(
            run_id="run_fail_check",
            step_index=1,
            current_node_id="step_0",
            next_node_id=TERMINAL_FAIL_ID,
            completed_node_ids=[],
            config_revision="rev1",
            graph_hash=h1,
            recoverable=True,
        )
    )
    executed.clear()
    with pytest.raises(CheckpointRevisionMismatchError):
        await retry_pulseflow_from_failed_node(
            PulseFlowEngine(),
            graph_v2,
            ScopedFlowContext(),
            ok_exec,
            run_id="run_fail_check",
            sink=fail_sink,
            expected_config_revision="rev2",
            expected_graph_hash=h2,
        )
    assert executed == []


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


def test_graph_has_nested_execution_detects_subflow_and_parallel():
    """含嵌套执行节点的图需要保护并行分支的持久 Intent 写入。"""
    from tg_signer.core.flow_checkpoint_adapter import graph_has_nested_execution
    from tg_signer.core.flow_models import ParallelNode, SubflowNode

    leaf = ExecutionGraph(
        entry_node_id="leaf",
        nodes={"leaf": ActionNode(id="leaf", next_node_id=TERMINAL_COMPLETE_ID)},
    )
    linear = ExecutionGraph(
        entry_node_id="a",
        nodes={
            "a": ActionNode(id="a", next_node_id="b"),
            "b": ActionNode(id="b", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    assert graph_has_nested_execution(linear) is False

    subflow = ExecutionGraph(
        entry_node_id="s",
        nodes={
            "s": SubflowNode(
                id="s",
                subflow_graph=leaf,
                next_node_id=TERMINAL_COMPLETE_ID,
            )
        },
    )
    assert graph_has_nested_execution(subflow) is True

    parallel = ExecutionGraph(
        entry_node_id="p",
        nodes={
            "p": ParallelNode(
                id="p",
                branches=[leaf],
                next_node_id=TERMINAL_COMPLETE_ID,
            )
        },
    )
    assert graph_has_nested_execution(parallel) is True

    # 子流程里再套子流程也要识别（递归遍历）。
    nested = ExecutionGraph(
        entry_node_id="n",
        nodes={
            "n": SubflowNode(
                id="n",
                subflow_graph=subflow,
                next_node_id=TERMINAL_COMPLETE_ID,
            )
        },
    )
    assert graph_has_nested_execution(nested) is True


@pytest.mark.asyncio
async def test_checkpoint_persists_last_output_for_resume():
    """检查点保留上一步输出，供 ``{prev.output}`` 等模板在恢复后继续使用。"""
    from tg_signer.core.flow_checkpoint_adapter import InMemoryCheckpointSink

    sink = InMemoryCheckpointSink()
    graph = ExecutionGraph(
        entry_node_id="step",
        nodes={"step": ActionNode(id="step", next_node_id=TERMINAL_COMPLETE_ID)},
    )

    async def exec_step(node, ctx):
        ctx.last_output = "bot reply"
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        exec_step,
        run_id="run_output:chat:1",
        sink=sink,
    )

    latest = sink.load_latest("run_output:chat:1")
    assert latest is not None
    assert latest.last_output == "bot reply"
    assert latest.business_status == "not_evaluated"
    # JSON 往返（DB 落盘路径）后仍保留。
    restored = DurableCheckpoint.from_dict(latest.to_dict())
    assert restored.last_output == "bot reply"
    assert restored.business_status == "not_evaluated"


def test_derive_business_status_prefers_uncertain_and_partial():
    """终态恢复的业务状态推导顺序：unknown > partial > confirmed > failed。"""
    from tg_signer.core.flow_checkpoint_adapter import _derive_business_status

    assert (
        _derive_business_status(
            {"w": {"status": "success", "wait_confirmed": True}},
            [{"state": "unknown"}],
        )
        == "unknown"
    )
    assert (
        _derive_business_status(
            {
                "w": {"status": "success", "wait_confirmed": True},
                "p": {"status": "success", "business_status": "partial"},
            },
            [],
        )
        == "partial"
    )
    assert (
        _derive_business_status(
            {"w": {"status": "success", "wait_confirmed": True}}, []
        )
        == "confirmed"
    )
    assert _derive_business_status({"a": {"status": "failed"}}, []) == "failed"
    assert _derive_business_status({"a": {"status": "success"}}, []) == "not_evaluated"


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
