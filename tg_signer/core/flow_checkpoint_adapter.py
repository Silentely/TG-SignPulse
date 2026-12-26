"""Checkpoint persistence & safe-resume adapter for existing PulseFlowEngine.

Evolves the existing ``PulseFlowEngine`` via its ``on_step_finish`` hook and
``ExecutionGraph.resume_from_node_id`` without creating a parallel engine.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol

from tg_signer.core.durable_executor import run_durable_io
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    DurableCheckpoint,
    classify_node_recoverability,
)
from tg_signer.core.flow_durable import (
    graph_hash as _compute_graph_hash,
)
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_event_bus import TelegramEventBus
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    TERMINAL_FAIL_ID,
    BaseFlowNode,
    ExecutionGraph,
    NodeStatus,
    ParallelNode,
    StepOutcome,
    SubflowNode,
    WaitEventNode,
)
from tg_signer.core.flow_side_effects import (
    OperationIntentRecord,
    OperationIntentSink,
    SideEffectSafetyReport,
    UncertainSideEffectError,
    UncertainSideEffectPolicy,
    inspect_run_side_effect_safety,
    wrap_executor_with_side_effect_guard,
)
from tg_signer.core.operation_receipts import OperationAttemptState

graph_hash = _compute_graph_hash


class NonRecoverableCheckpointError(RuntimeError):
    """Raised when attempting to resume a checkpoint marked non-recoverable."""

    non_retryable = True
    failure_code = "checkpoint_non_recoverable"


class CheckpointRevisionMismatchError(NonRecoverableCheckpointError):
    """Raised when a durable checkpoint does not match the current config revision or graph hash."""

    non_retryable = True
    failure_code = "checkpoint_revision_mismatch"

    def __init__(
        self,
        message: str,
        *,
        checkpoint_config_revision: str = "",
        expected_config_revision: str = "",
        checkpoint_graph_hash: str = "",
        expected_graph_hash: str = "",
    ) -> None:
        super().__init__(message)
        self.checkpoint_config_revision = checkpoint_config_revision
        self.expected_config_revision = expected_config_revision
        self.checkpoint_graph_hash = checkpoint_graph_hash
        self.expected_graph_hash = expected_graph_hash


def _short_digest(value: str) -> str:
    return value[:12] if value else "<empty>"


def verify_checkpoint_identity(
    checkpoint: DurableCheckpoint,
    *,
    expected_config_revision: Optional[str] = None,
    expected_graph_hash: Optional[str] = None,
) -> None:
    """校验检查点记录的流程身份（config_revision / graph_hash）是否与当前执行图一致。

    * ``expected_*`` 为 ``None`` 时跳过对应维度校验（兼容低层组件调用方）。
    * ``expected_*`` 非 ``None`` 时要求与检查点值严格一致；旧检查点缺字段（""）
      而 expected 非空视为不一致，安全拒绝按旧位置恢复。
    """
    rev_mismatch = (
        expected_config_revision is not None
        and checkpoint.config_revision != expected_config_revision
    )
    hash_mismatch = (
        expected_graph_hash is not None and checkpoint.graph_hash != expected_graph_hash
    )
    if rev_mismatch or hash_mismatch:
        exp_rev = expected_config_revision or ""
        exp_hash = expected_graph_hash or ""
        raise CheckpointRevisionMismatchError(
            f"Durable checkpoint for run '{checkpoint.run_id}' does not match current "
            f"flow identity (checkpoint rev={_short_digest(checkpoint.config_revision)} "
            f"graph={_short_digest(checkpoint.graph_hash)}, "
            f"expected rev={_short_digest(exp_rev)} "
            f"graph={_short_digest(exp_hash)})",
            checkpoint_config_revision=checkpoint.config_revision,
            expected_config_revision=exp_rev,
            checkpoint_graph_hash=checkpoint.graph_hash,
            expected_graph_hash=exp_hash,
        )


def graph_has_nested_execution(graph: ExecutionGraph) -> bool:
    """检测子流程或并行节点，以便在写入持久 Intent 时串行化动作。"""
    return any(
        isinstance(node, (SubflowNode, ParallelNode)) for node in graph.nodes.values()
    )


class CheckpointSink(Protocol):
    def save(self, checkpoint: DurableCheckpoint) -> None: ...

    def load_latest(self, run_id: str) -> Optional[DurableCheckpoint]: ...


class InMemoryCheckpointSink:
    """In-memory CheckpointSink for unit tests and replay verification."""

    def __init__(self) -> None:
        self._store: Dict[str, List[DurableCheckpoint]] = {}

    def save(self, checkpoint: DurableCheckpoint) -> None:
        self._store.setdefault(checkpoint.run_id, []).append(checkpoint)

    def load_latest(self, run_id: str) -> Optional[DurableCheckpoint]:
        items = self._store.get(run_id) or []
        return items[-1] if items else None

    def list_for_run(self, run_id: str) -> List[DurableCheckpoint]:
        return list(self._store.get(run_id) or [])


def _extract_receipts_from_ctx(ctx: ScopedFlowContext) -> List[Dict[str, Any]]:
    raw = getattr(ctx, "operation_receipts", None)
    if not raw:
        return []
    out: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(dict(item))
        else:
            state_val = getattr(item, "state", "")
            out.append(
                {
                    "operation_id": getattr(item, "operation_id", ""),
                    "node_id": getattr(item, "node_id", ""),
                    "attempt": getattr(item, "attempt", 1),
                    "kind": getattr(item, "kind", ""),
                    "state": getattr(state_val, "value", str(state_val)),
                    "remote_id": getattr(item, "remote_id", None),
                }
            )
    return out


def _extract_variables_from_ctx(ctx: ScopedFlowContext) -> Dict[str, Any]:
    vars_dict = getattr(ctx, "vars", None)
    if isinstance(vars_dict, dict):
        return dict(vars_dict)
    return {}


def _derive_business_status(
    node_results: Dict[str, Any], receipts: List[Dict[str, Any]]
) -> str:
    """按引擎最终判定口径增量推导业务状态，供终态检查点恢复使用。

    持久运行可能在“全部节点完成、结果尚未提交”时崩溃；若恢复一律返回
    ``not_evaluated``，会把已确认的等待节点或 partial 结果误降级。
    """
    states = {str(r.get("state") or "") for r in receipts if isinstance(r, dict)}
    if states & {
        OperationAttemptState.ATTEMPTED.value,
        OperationAttemptState.UNKNOWN.value,
    } or any(
        isinstance(result, dict) and result.get("business_status") == "unknown"
        for result in node_results.values()
    ):
        return "unknown"
    if any(
        isinstance(result, dict)
        and (
            result.get("join_status") in {"PENDING_APPROVAL", "NEEDS_MANUAL"}
            or (
                result.get("join_status") == "JOINED"
                and result.get("status")
                in {NodeStatus.FAILED.value, NodeStatus.TIMEOUT.value}
            )
        )
        for result in node_results.values()
    ):
        return "failed"
    if any(
        isinstance(result, dict) and result.get("business_status") == "partial"
        for result in node_results.values()
    ):
        return "partial"
    if any(
        isinstance(result, dict) and result.get("wait_confirmed")
        for result in node_results.values()
    ):
        return "confirmed"
    if any(
        isinstance(result, dict) and result.get("status") == "failed"
        for result in node_results.values()
    ):
        return "failed"
    return "not_evaluated"


async def run_pulseflow_with_checkpoints(
    engine: PulseFlowEngine,
    graph: ExecutionGraph,
    ctx: ScopedFlowContext,
    executor: Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]],
    *,
    run_id: str,
    sink: CheckpointSink,
    workflow_version: str = "pulseflow-v4",
    config_revision: str = "",
    graph_hash: str = "",
    event_bus: Optional[TelegramEventBus] = None,
    on_step_start: Optional[Callable[[BaseFlowNode, ScopedFlowContext], Any]] = None,
    on_step_finish: Optional[
        Callable[[BaseFlowNode, StepOutcome, ScopedFlowContext], Any]
    ] = None,
    initial_completed: Optional[List[str]] = None,
    initial_step_index: int = 0,
    initial_node_results: Optional[Dict[str, Any]] = None,
    initial_previous_node_id: Optional[str] = None,
    intent_sink: Optional[OperationIntentSink] = None,
    uncertain_policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    initial_safety: Optional[SideEffectSafetyReport] = None,
) -> Dict[str, Any]:
    """Run existing PulseFlowEngine while persisting a DurableCheckpoint per step."""
    effective_graph_hash = graph_hash or _compute_graph_hash(graph)
    completed_ids: List[str] = list(initial_completed or [])
    node_results: Dict[str, Any] = dict(initial_node_results or {})
    step_counter = int(initial_step_index)
    resume_node = graph.nodes.get(graph.resume_from_node_id or "")
    for node_id in completed_ids:
        saved = node_results.get(node_id) or {}
        if "reply_fields" in saved:
            restored = StepOutcome.from_dict(
                {"node_id": node_id, **saved, "details": saved["reply_fields"]}
            )
            ctx.step_outcomes.setdefault(node_id, restored)
            if node_id == initial_previous_node_id and not ctx.step_history:
                ctx.step_history.append(restored)
    if isinstance(resume_node, WaitEventNode) and resume_node.action_node_id:
        action_id = resume_node.action_node_id
        previous = node_results.get(action_id) or {}
        if (
            previous.get("status") == NodeStatus.SUCCESS.value
            and previous.get("next_node_id") == resume_node.id
            and previous.get("callback_answer")
        ):
            ctx.record_step_outcome(
                StepOutcome.from_dict({"node_id": action_id, **previous})
            )

    guarded_executor = (
        wrap_executor_with_side_effect_guard(
            executor,
            run_id=run_id,
            intent_sink=intent_sink,
            policy=uncertain_policy,
            initial_safety=initial_safety,
        )
        if intent_sink is not None
        else executor
    )

    execution_lock = (
        asyncio.Lock()
        if intent_sink is not None and graph_has_nested_execution(graph)
        else None
    )

    async def _execute(node: BaseFlowNode, context: ScopedFlowContext) -> StepOutcome:
        if execution_lock is None:
            return await guarded_executor(node, context)
        # 同一运行作用域里的并行分支不能把另一个分支正在执行的 Intent 当作崩溃残留。
        async with execution_lock:
            return await guarded_executor(node, context)

    async def _notify_finish(
        node: BaseFlowNode, outcome: StepOutcome, context: ScopedFlowContext
    ) -> None:
        if on_step_finish is not None:
            res = on_step_finish(node, outcome, context)
            if inspect.isawaitable(res):
                await res

    async def _wrapped_finish(
        node: BaseFlowNode, outcome: StepOutcome, context: ScopedFlowContext
    ) -> None:
        nonlocal step_counter
        if context is not ctx:
            await _notify_finish(node, outcome, context)
            return
        step_counter += 1
        if node.id not in completed_ids:
            completed_ids.append(node.id)
        next_target, failure_error, _ = PulseFlowEngine.resolve_next_transition(
            graph, node, outcome
        )
        status_value = getattr(outcome.status, "value", str(outcome.status))
        node_result_entry: Dict[str, Any] = {
            "status": status_value,
            "output_text": getattr(outcome, "output_text", None),
            "next_node_id": next_target,
        }
        details = getattr(outcome, "details", None)
        if isinstance(details, dict) and details.get("join_status"):
            node_result_entry["join_status"] = details["join_status"]
        if isinstance(details, dict) and details.get("business_status"):
            node_result_entry["business_status"] = str(details["business_status"])
        if isinstance(node, WaitEventNode) and status_value == "success":
            node_result_entry["wait_confirmed"] = True
            if outcome.reply_fields:
                node_result_entry["reply_fields"] = outcome.reply_fields
                node_result_entry["step_index"] = step_counter
        successor = graph.nodes.get(next_target)
        if (
            outcome.callback_answer
            and isinstance(successor, WaitEventNode)
            and successor.metadata.get("action_node_id") == node.id
        ):
            node_result_entry["callback_answer"] = outcome.callback_answer
        if failure_error is not None:
            node_result_entry["error"] = failure_error
        if outcome.gateway_retried:
            node_result_entry["gateway_retried"] = True
        node_results[node.id] = node_result_entry
        receipts = _extract_receipts_from_ctx(context)
        business_status = _derive_business_status(node_results, receipts)
        rec = classify_node_recoverability(node, receipts)
        cp = DurableCheckpoint(
            run_id=run_id,
            step_index=step_counter,
            current_node_id=node.id,
            next_node_id=next_target,
            completed_node_ids=list(completed_ids),
            node_results=dict(node_results),
            variables=_extract_variables_from_ctx(context),
            last_output=str(getattr(context, "last_output", "") or ""),
            business_status=business_status,
            operation_receipts=receipts,
            workflow_version=workflow_version,
            config_revision=config_revision,
            graph_hash=effective_graph_hash,
            recoverable=rec.recoverable,
            non_recoverable_reason="" if rec.recoverable else rec.reason,
        )
        await run_durable_io(sink.save, cp)

        await _notify_finish(node, outcome, context)

    return await engine.run(
        graph,
        ctx,
        _execute,
        event_bus=event_bus,
        on_step_start=on_step_start,
        on_step_finish=_wrapped_finish,
    )


def _recover_join_stop(
    run_id: str,
    latest: Optional[DurableCheckpoint],
    receipts: list[OperationIntentRecord],
) -> Optional[DurableCheckpoint]:
    # 可能在分支回执已提交、顶层节点尚未提交时停机。先前的审批结果足以终止运行，
    # 无需重进组合节点。其他已确认副作用继续走原有的保守恢复规则。
    for status, message in (
        ("NEEDS_MANUAL", "已记录加群需人工验证"),
        ("PENDING_APPROVAL", "已记录加群待管理员审批"),
    ):
        record = next(
            (r for r in receipts if r.evidence.get("join_status") == status), None
        )
        if record is None:
            continue
        checkpoint = latest or DurableCheckpoint(
            run_id=run_id, step_index=0, current_node_id=record.node_id
        )
        return replace(
            checkpoint,
            step_index=checkpoint.step_index + 1,
            current_node_id=record.node_id,
            next_node_id=TERMINAL_FAIL_ID,
            completed_node_ids=list(
                dict.fromkeys([*checkpoint.completed_node_ids, record.node_id])
            ),
            node_results={
                **checkpoint.node_results,
                record.node_id: {
                    "status": NodeStatus.FAILED.value,
                    "join_status": status,
                    "error": f"{status}：{message}",
                    "next_node_id": TERMINAL_FAIL_ID,
                },
            },
            operation_receipts=[
                *checkpoint.operation_receipts,
                {
                    "operation_id": record.operation_id,
                    "node_id": record.node_id,
                    "attempt": record.attempt,
                    "kind": record.kind,
                    "state": record.state.value,
                    "remote_id": record.remote_id,
                    "evidence": record.evidence,
                },
            ],
            business_status="failed",
        )
    return None


def assess_run_start_safety(
    run_id: str,
    *,
    intent_sink: Optional[OperationIntentSink],
    checkpoint_sink: CheckpointSink,
    policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    expected_config_revision: Optional[str] = None,
    expected_graph_hash: Optional[str] = None,
) -> Optional[DurableCheckpoint]:
    """执行/恢复前的安全检查，返回可恢复的最新检查点（无则 ``None``）。

    覆盖两类真实崩溃窗口：

    1. 外部操作已尝试/结果未知（``attempted``/``unknown``）—— 任何情况下都
       禁止自动重发。
    2. 外部操作已确认（``confirmed``），但对应节点尚未写入检查点：
       - 完全没有检查点时，说明崩溃发生在第一个节点提交前，无法判断节点是否
         完整执行，禁止从流程起点重放；
       - 已有检查点时，若“下一个待执行节点”已存在确认回执，说明该节点可能
         已在崩溃前执行，同样禁止盲目重发。
    """
    if intent_sink is not None:
        safety = inspect_run_side_effect_safety(run_id, intent_sink, policy=policy)
        if not safety.safe_to_resume:
            raise UncertainSideEffectError(
                safety.reason,
                operation_ids=list(safety.uncertain_operation_ids),
                policy=policy,
            )
    latest = checkpoint_sink.load_latest(run_id)
    if latest is not None and latest.business_status == "unknown":
        raise UncertainSideEffectError(
            f"Run '{run_id}' has a checkpoint with an unknown external operation result",
            policy=policy,
        )
    if latest is not None:
        verify_checkpoint_identity(
            latest,
            expected_config_revision=expected_config_revision,
            expected_graph_hash=expected_graph_hash,
        )
    if intent_sink is not None and (latest is None or latest.next_node_id):
        receipts = [
            record
            for record in intent_sink.list_for_run(run_id)
            if (latest is None or record.node_id == latest.next_node_id)
            and (
                record.state == OperationAttemptState.CONFIRMED
                or (
                    record.state == OperationAttemptState.NOT_STARTED
                    and record.evidence.get("join_status") == "NEEDS_MANUAL"
                )
            )
        ]
        join_stop = _recover_join_stop(run_id, latest, receipts)
        if join_stop is not None:
            return join_stop
        confirmed = [
            record
            for record in receipts
            if record.state == OperationAttemptState.CONFIRMED
        ]
        if confirmed:
            if latest is None:
                reason = (
                    f"Run '{run_id}' has confirmed external operation(s) without a "
                    "committed checkpoint; restart from the beginning is unsafe"
                )
            else:
                reason = (
                    f"Next node '{latest.next_node_id}' of run '{run_id}' already has "
                    "confirmed external operation(s) without a committed checkpoint; "
                    "automatic resend is blocked"
                )
            raise UncertainSideEffectError(
                reason,
                operation_ids=[record.operation_id for record in confirmed],
                policy=policy,
            )
    return latest


async def assess_run_start_safety_async(
    run_id: str,
    *,
    intent_sink: Optional[OperationIntentSink],
    checkpoint_sink: CheckpointSink,
    policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    expected_config_revision: Optional[str] = None,
    expected_graph_hash: Optional[str] = None,
) -> Optional[DurableCheckpoint]:
    """Off-loop async wrapper for :func:`assess_run_start_safety`."""
    return await run_durable_io(
        assess_run_start_safety,
        run_id,
        intent_sink=intent_sink,
        checkpoint_sink=checkpoint_sink,
        policy=policy,
        expected_config_revision=expected_config_revision,
        expected_graph_hash=expected_graph_hash,
    )


async def resume_pulseflow_from_checkpoint(
    engine: PulseFlowEngine,
    graph: ExecutionGraph,
    ctx: ScopedFlowContext,
    executor: Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]],
    *,
    run_id: str,
    sink: CheckpointSink,
    event_bus: Optional[TelegramEventBus] = None,
    intent_sink: Optional[OperationIntentSink] = None,
    uncertain_policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    expected_config_revision: Optional[str] = None,
    expected_graph_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """Safely resume an interrupted PulseFlow run from its latest durable checkpoint."""
    latest = await assess_run_start_safety_async(
        run_id,
        intent_sink=intent_sink,
        checkpoint_sink=sink,
        policy=uncertain_policy,
        expected_config_revision=expected_config_revision,
        expected_graph_hash=expected_graph_hash,
    )
    if latest is None:
        raise NonRecoverableCheckpointError(f"No checkpoint found for run '{run_id}'")
    if not latest.recoverable:
        raise NonRecoverableCheckpointError(
            f"Checkpoint step {latest.step_index} for run '{run_id}' is non-recoverable: "
            f"{latest.non_recoverable_reason or 'unknown'}"
        )
    if not latest.next_node_id or latest.next_node_id in {
        TERMINAL_COMPLETE_ID,
        TERMINAL_FAIL_ID,
    }:
        raise NonRecoverableCheckpointError(
            f"Checkpoint step {latest.step_index} has no resumable next_node_id"
        )

    for k, v in latest.variables.items():
        ctx.set_var(k, v)
    if latest.last_output:
        ctx.last_output = latest.last_output

    resumed_graph = copy.deepcopy(graph)
    resumed_graph.resume_from_node_id = latest.next_node_id

    return await run_pulseflow_with_checkpoints(
        engine,
        resumed_graph,
        ctx,
        executor,
        run_id=run_id,
        sink=sink,
        workflow_version=latest.workflow_version,
        config_revision=latest.config_revision,
        graph_hash=latest.graph_hash,
        event_bus=event_bus,
        initial_completed=latest.completed_node_ids,
        initial_step_index=latest.step_index,
        initial_node_results=latest.node_results,
        initial_previous_node_id=latest.current_node_id,
        intent_sink=intent_sink,
        uncertain_policy=uncertain_policy,
        initial_safety=(
            SideEffectSafetyReport(safe_to_resume=True, reason="assessed_at_run_start")
            if intent_sink is not None
            else None
        ),
    )


async def retry_pulseflow_from_failed_node(
    engine: PulseFlowEngine,
    graph: ExecutionGraph,
    ctx: ScopedFlowContext,
    executor: Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]],
    *,
    run_id: str,
    sink: CheckpointSink,
    event_bus: Optional[TelegramEventBus] = None,
    intent_sink: Optional[OperationIntentSink] = None,
    uncertain_policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    expected_config_revision: Optional[str] = None,
    expected_graph_hash: Optional[str] = None,
) -> Dict[str, Any]:
    """流级重试：从失败检查点定点重跑失败节点，不重放已完成节点。

    仅当失败节点没有任何外部操作记录（``not_started``）时才允许重试；一旦
    该节点已尝试/确认过外部操作，重跑可能造成重复副作用，直接抛
    ``UncertainSideEffectError`` 交给上层标记 UNCERTAIN。
    """

    latest = await assess_run_start_safety_async(
        run_id,
        intent_sink=intent_sink,
        checkpoint_sink=sink,
        policy=uncertain_policy,
        expected_config_revision=expected_config_revision,
        expected_graph_hash=expected_graph_hash,
    )
    if latest is None:
        raise NonRecoverableCheckpointError(f"No checkpoint found for run '{run_id}'")
    if not latest.recoverable:
        raise NonRecoverableCheckpointError(
            f"Checkpoint step {latest.step_index} for run '{run_id}' is non-recoverable: "
            f"{latest.non_recoverable_reason or 'unknown'}"
        )
    if latest.next_node_id != TERMINAL_FAIL_ID:
        # 非“失败终态”检查点走普通恢复路径，保持既有语义。
        return await resume_pulseflow_from_checkpoint(
            engine,
            graph,
            ctx,
            executor,
            run_id=run_id,
            sink=sink,
            event_bus=event_bus,
            intent_sink=intent_sink,
            uncertain_policy=uncertain_policy,
            expected_config_revision=expected_config_revision,
            expected_graph_hash=expected_graph_hash,
        )

    last_result = latest.node_results.get(latest.current_node_id) or {}
    if join_status := last_result.get("join_status"):
        return {
            "status": "failed",
            "error": last_result.get("error"),
            "failure_code": (
                "join_chat_failed"
                if join_status == "JOINED"
                else f"join_chat_{join_status.lower()}"
            ),
            "business_status": "failed",
            "non_retryable": True,
            "operation_receipts": latest.operation_receipts,
        }

    if intent_sink is not None:
        all_intents = await run_durable_io(intent_sink.list_for_run, run_id)
        side_effect_records = [
            record.operation_id
            for record in all_intents
            if record.node_id == latest.current_node_id
            and record.state != OperationAttemptState.NOT_STARTED
        ]
        if side_effect_records:
            raise UncertainSideEffectError(
                f"Failed node '{latest.current_node_id}' of run '{run_id}' already "
                "attempted an external operation; retry is blocked",
                operation_ids=side_effect_records,
                policy=uncertain_policy,
            )

    if last_result.get("gateway_retried"):
        return {
            "status": "failed",
            "error": last_result.get("error"),
            "business_status": latest.business_status,
            "gateway_retried": True,
            "operation_receipts": latest.operation_receipts,
        }

    for k, v in latest.variables.items():
        ctx.set_var(k, v)
    if latest.last_output:
        ctx.last_output = latest.last_output

    resumed_graph = copy.deepcopy(graph)
    resumed_graph.resume_from_node_id = latest.current_node_id
    previous_completed = [
        node_id
        for node_id in latest.completed_node_ids
        if node_id != latest.current_node_id
    ]
    previous_node_results = {
        node_id: result
        for node_id, result in latest.node_results.items()
        if node_id != latest.current_node_id
    }
    previous_reply_id = next(
        (
            node_id
            for node_id, result in previous_node_results.items()
            if result.get("step_index") == latest.step_index - 1
        ),
        None,
    )
    return await run_pulseflow_with_checkpoints(
        engine,
        resumed_graph,
        ctx,
        executor,
        run_id=run_id,
        sink=sink,
        workflow_version=latest.workflow_version,
        config_revision=latest.config_revision,
        graph_hash=latest.graph_hash,
        event_bus=event_bus,
        initial_completed=previous_completed,
        # 复用失败节点的步号：重试结果覆盖旧失败检查点，避免留下陈旧记录。
        initial_step_index=max(0, latest.step_index - 1),
        initial_node_results=previous_node_results,
        initial_previous_node_id=previous_reply_id,
        intent_sink=intent_sink,
        uncertain_policy=uncertain_policy,
        initial_safety=(
            SideEffectSafetyReport(safe_to_resume=True, reason="assessed_at_run_start")
            if intent_sink is not None
            else None
        ),
    )
