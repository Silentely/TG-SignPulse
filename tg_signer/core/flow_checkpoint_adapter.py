"""Checkpoint persistence & safe-resume adapter for existing PulseFlowEngine.

Evolves the existing ``PulseFlowEngine`` via its ``on_step_finish`` hook and
``ExecutionGraph.resume_from_node_id`` without creating a parallel engine.
"""

from __future__ import annotations

import copy
import inspect
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol

from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    DurableCheckpoint,
    classify_node_recoverability,
)
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_event_bus import TelegramEventBus
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    TERMINAL_FAIL_ID,
    BaseFlowNode,
    ExecutionGraph,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import (
    OperationIntentSink,
    UncertainSideEffectError,
    UncertainSideEffectPolicy,
    inspect_run_side_effect_safety,
    wrap_executor_with_side_effect_guard,
)


class NonRecoverableCheckpointError(RuntimeError):
    """Raised when attempting to resume a checkpoint marked non-recoverable."""

    non_retryable = True
    failure_code = "checkpoint_non_recoverable"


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


async def run_pulseflow_with_checkpoints(
    engine: PulseFlowEngine,
    graph: ExecutionGraph,
    ctx: ScopedFlowContext,
    executor: Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]],
    *,
    run_id: str,
    sink: CheckpointSink,
    workflow_version: str = "pulseflow-v4",
    event_bus: Optional[TelegramEventBus] = None,
    on_step_start: Optional[Callable[[BaseFlowNode, ScopedFlowContext], Any]] = None,
    on_step_finish: Optional[
        Callable[[BaseFlowNode, StepOutcome, ScopedFlowContext], Any]
    ] = None,
    initial_completed: Optional[List[str]] = None,
    initial_step_index: int = 0,
    initial_node_results: Optional[Dict[str, Any]] = None,
    intent_sink: Optional[OperationIntentSink] = None,
    uncertain_policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
) -> Dict[str, Any]:
    """Run existing PulseFlowEngine while persisting a DurableCheckpoint per step."""
    completed_ids: List[str] = list(initial_completed or [])
    node_results: Dict[str, Any] = dict(initial_node_results or {})
    step_counter = int(initial_step_index)
    effective_executor = (
        wrap_executor_with_side_effect_guard(
            executor,
            run_id=run_id,
            intent_sink=intent_sink,
            policy=uncertain_policy,
        )
        if intent_sink is not None
        else executor
    )

    async def _wrapped_finish(
        node: BaseFlowNode, outcome: StepOutcome, context: ScopedFlowContext
    ) -> None:
        nonlocal step_counter
        step_counter += 1
        if node.id not in completed_ids:
            completed_ids.append(node.id)
        next_target, failure_error, _ = PulseFlowEngine.resolve_next_transition(
            graph, node, outcome
        )
        node_result_entry: Dict[str, Any] = {
            "status": getattr(outcome.status, "value", str(outcome.status)),
            "output_text": getattr(outcome, "output_text", None),
            "next_node_id": next_target,
        }
        if failure_error is not None:
            node_result_entry["error"] = failure_error
        node_results[node.id] = node_result_entry
        receipts = _extract_receipts_from_ctx(context)
        rec = classify_node_recoverability(node, receipts)
        cp = DurableCheckpoint(
            run_id=run_id,
            step_index=step_counter,
            current_node_id=node.id,
            next_node_id=next_target,
            completed_node_ids=list(completed_ids),
            node_results=dict(node_results),
            variables=_extract_variables_from_ctx(context),
            operation_receipts=receipts,
            workflow_version=workflow_version,
            recoverable=rec.recoverable,
            non_recoverable_reason="" if rec.recoverable else rec.reason,
        )
        sink.save(cp)

        if on_step_finish is not None:
            res = on_step_finish(node, outcome, context)
            if inspect.isawaitable(res):
                await res

    return await engine.run(
        graph,
        ctx,
        effective_executor,
        event_bus=event_bus,
        on_step_start=on_step_start,
        on_step_finish=_wrapped_finish,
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
) -> Dict[str, Any]:
    """Safely resume an interrupted PulseFlow run from its latest durable checkpoint."""
    if intent_sink is not None:
        safety = inspect_run_side_effect_safety(
            run_id, intent_sink, policy=uncertain_policy
        )
        if not safety.safe_to_resume:
            raise UncertainSideEffectError(
                safety.reason,
                operation_ids=list(safety.uncertain_operation_ids),
                policy=uncertain_policy,
            )

    latest = sink.load_latest(run_id)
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
        event_bus=event_bus,
        initial_completed=latest.completed_node_ids,
        initial_step_index=latest.step_index,
        initial_node_results=latest.node_results,
        intent_sink=intent_sink,
        uncertain_policy=uncertain_policy,
    )
