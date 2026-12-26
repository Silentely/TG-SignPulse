"""External side-effect safety closed loop for Durable PulseFlow.

Implements the five-stage lifecycle:
    Operation Planned -> Intent Persisted -> External Operation ->
    Receipt Persisted -> Node Committed

Explicitly does NOT claim global Exactly-Once semantics: when a crash or
transport failure occurs after an external action is attempted and before a
receipt is persisted, the operation is classified as UNCERTAIN so recovery
stops/pauses for review instead of blindly resending or falling back to a
legacy engine.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol
from uuid import uuid4

from tg_signer.core.durable_executor import run_durable_io
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import ExecutionStatus
from tg_signer.core.flow_models import BaseFlowNode, StepOutcome
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    OperationReceipt,
    UnknownOperationResult,
    current_operation,
    operation_attempted_hook,
)
from tg_signer.runtime.errors import ErrorClassification, ErrorClassifier


class UncertainSideEffectPolicy(str, Enum):
    """Policy governing what recovery/runtime does upon UNCERTAIN side effects."""

    TERMINATE_UNCERTAIN = "terminate_uncertain"
    PAUSE_FOR_REVIEW = "pause_for_review"
    MANUAL_INTERVENTION = "manual_intervention"

    @property
    def target_execution_status(self) -> ExecutionStatus:
        if self == UncertainSideEffectPolicy.PAUSE_FOR_REVIEW:
            return ExecutionStatus.PAUSED
        return ExecutionStatus.UNCERTAIN


class UncertainSideEffectError(UnknownOperationResult):
    """Raised when an external side effect is in an unconfirmed/uncertain state."""

    non_retryable = True
    failure_code = "uncertain_side_effect"

    def __init__(
        self,
        message: str,
        *,
        operation_ids: Optional[List[str]] = None,
        policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    ) -> None:
        super().__init__(message)
        self.operation_ids: List[str] = list(operation_ids or [])
        self.policy = policy


@dataclass
class OperationIntentRecord:
    operation_id: str
    run_id: str
    node_id: str
    attempt: int
    kind: str
    state: OperationAttemptState
    remote_id: Optional[str] = None
    evidence: Dict[str, Any] = field(default_factory=dict)


class OperationIntentSink(Protocol):
    """Persistence contract for operation intents and receipts."""

    def record_planned(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def record_attempted(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def mark_attempted(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def mark_confirmed(
        self,
        operation_id: str,
        *,
        remote_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def mark_unknown(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def list_for_run(self, run_id: str) -> List[OperationIntentRecord]: ...

    def list_uncertain_for_run(self, run_id: str) -> List[OperationIntentRecord]: ...


class InMemoryOperationIntentSink:
    """In-memory OperationIntentSink for unit tests and zero-side-effect replay."""

    def __init__(self) -> None:
        self._records: Dict[str, OperationIntentRecord] = {}

    def record_planned(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        existing = self._records.get(operation_id)
        if existing is not None:
            if evidence:
                existing.evidence.update(evidence)
            return
        self._records[operation_id] = OperationIntentRecord(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            attempt=attempt,
            kind=kind,
            state=OperationAttemptState.NOT_STARTED,
            evidence=dict(evidence or {}),
        )

    def record_attempted(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        existing = self._records.get(operation_id)
        if existing is not None:
            existing.state = OperationAttemptState.ATTEMPTED
            if evidence:
                existing.evidence.update(evidence)
            return
        self._records[operation_id] = OperationIntentRecord(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            attempt=attempt,
            kind=kind,
            state=OperationAttemptState.ATTEMPTED,
            evidence=dict(evidence or {}),
        )

    def mark_not_started(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec = self._records.get(operation_id)
        if rec is None:
            return
        rec.state = OperationAttemptState.NOT_STARTED
        if evidence:
            rec.evidence.update(evidence)

    def mark_attempted(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec = self._records.get(operation_id)
        if rec is None:
            return
        rec.state = OperationAttemptState.ATTEMPTED
        if evidence:
            rec.evidence.update(evidence)

    def mark_confirmed(
        self,
        operation_id: str,
        *,
        remote_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec = self._records.get(operation_id)
        if rec is None:
            return
        rec.state = OperationAttemptState.CONFIRMED
        if remote_id is not None:
            rec.remote_id = remote_id
        if evidence:
            rec.evidence.update(evidence)

    def mark_unknown(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        rec = self._records.get(operation_id)
        if rec is None:
            return
        rec.state = OperationAttemptState.UNKNOWN
        if evidence:
            rec.evidence.update(evidence)

    def list_for_run(self, run_id: str) -> List[OperationIntentRecord]:
        return [r for r in self._records.values() if r.run_id == run_id]

    def list_uncertain_for_run(self, run_id: str) -> List[OperationIntentRecord]:
        return [
            r
            for r in self._records.values()
            if r.run_id == run_id
            and r.state
            in {OperationAttemptState.ATTEMPTED, OperationAttemptState.UNKNOWN}
        ]


@dataclass(frozen=True)
class SideEffectSafetyReport:
    safe_to_resume: bool
    uncertain_operation_ids: tuple[str, ...] = ()
    recommended_status: Optional[ExecutionStatus] = None
    reason: str = ""


def inspect_run_side_effect_safety(
    run_id: str,
    intent_sink: OperationIntentSink,
    *,
    policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
) -> SideEffectSafetyReport:
    """Inspect persisted operation intents before resuming a run.

    Any operation stuck in ``attempted`` or ``unknown`` means an external side
    effect may already have occurred without a persisted receipt, so automatic
    resend or fallback to a legacy engine is strictly forbidden.
    """
    uncertain = intent_sink.list_uncertain_for_run(run_id)
    if not uncertain:
        return SideEffectSafetyReport(
            safe_to_resume=True, reason="no_uncertain_intents"
        )
    op_ids = tuple(r.operation_id for r in uncertain)
    return SideEffectSafetyReport(
        safe_to_resume=False,
        uncertain_operation_ids=op_ids,
        recommended_status=policy.target_execution_status,
        reason=(
            f"Run '{run_id}' has {len(op_ids)} uncertain side-effect operation(s): "
            f"{', '.join(op_ids)}; automatic resend and legacy fallback blocked"
        ),
    )


def classify_flow_failure(exc: BaseException) -> ErrorClassification:
    """Classify runtime/PulseFlow exceptions into the 7 canonical categories."""
    return ErrorClassifier().classify(exc)


def _persist_intent_attempted(
    intent_sink: OperationIntentSink,
    *,
    operation_id: str,
    run_id: str,
    node_id: str,
    attempt: int,
    kind: str,
    evidence: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist planned+attempted intent in a single sink call when supported."""
    record_attempted_fn = getattr(intent_sink, "record_attempted", None)
    if callable(record_attempted_fn):
        record_attempted_fn(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            attempt=attempt,
            kind=kind,
            evidence=evidence,
        )
        return
    intent_sink.record_planned(
        operation_id=operation_id,
        run_id=run_id,
        node_id=node_id,
        attempt=attempt,
        kind=kind,
        evidence=evidence,
    )
    intent_sink.mark_attempted(operation_id, evidence=evidence)


def _persist_intent_not_started(
    intent_sink: OperationIntentSink,
    *,
    operation_id: str,
    run_id: str,
    node_id: str,
    attempt: int,
    kind: str,
    evidence: Optional[Dict[str, Any]] = None,
) -> None:
    """Revert an unattempted pre-RPC intent back to NOT_STARTED (with optional evidence)."""
    mark_not_started_fn = getattr(intent_sink, "mark_not_started", None)
    if callable(mark_not_started_fn):
        mark_not_started_fn(operation_id, evidence=evidence)
        return
    intent_sink.record_planned(
        operation_id=operation_id,
        run_id=run_id,
        node_id=node_id,
        attempt=attempt,
        kind=kind,
        evidence=evidence,
    )


def wrap_executor_with_side_effect_guard(
    executor: Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]],
    *,
    run_id: str,
    intent_sink: OperationIntentSink,
    policy: UncertainSideEffectPolicy = UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
    kind: str = "telegram",
    initial_safety: Optional[SideEffectSafetyReport] = None,
) -> Callable[[BaseFlowNode, ScopedFlowContext], Awaitable[StepOutcome]]:
    """Wrap a PulseFlow node executor with durable Intent -> Action -> Receipt tracking."""

    cached_safety: Optional[SideEffectSafetyReport] = initial_safety

    def _mark_run_uncertain(op_id: str, reason: str) -> None:
        nonlocal cached_safety
        prev_ids = (
            list(cached_safety.uncertain_operation_ids)
            if cached_safety is not None
            else []
        )
        if op_id not in prev_ids:
            prev_ids.append(op_id)
        cached_safety = SideEffectSafetyReport(
            safe_to_resume=False,
            uncertain_operation_ids=tuple(prev_ids),
            recommended_status=policy.target_execution_status,
            reason=reason,
        )

    async def _guarded_executor(
        node: BaseFlowNode, ctx: ScopedFlowContext
    ) -> StepOutcome:
        nonlocal cached_safety
        # 仅在 run/guard 首次执行且调用方未预检时读一次库，后续节点复用缓存；
        # 若本 run 执行中产生新的不确定回执，cached_safety 会立即翻转阻断。
        if cached_safety is None:
            cached_safety = await run_durable_io(
                inspect_run_side_effect_safety,
                run_id,
                intent_sink,
                policy=policy,
            )
        if not cached_safety.safe_to_resume:
            raise UncertainSideEffectError(
                cached_safety.reason,
                operation_ids=list(cached_safety.uncertain_operation_ids),
                policy=policy,
            )

        attempt = 1 + sum(r.node_id == node.id for r in ctx.operation_receipts)
        owner_node_id = ctx.checkpoint_owner_node_id or node.id
        # 子图局部节点 ID 可重复。持久记录绑定到顶层提交节点，供恢复时校验。
        op_id = (
            f"{run_id}:{uuid4().hex}"
            if ctx.checkpoint_owner_node_id is not None
            else f"{run_id}:{node.id}:{attempt}"
        )

        # Stage 1 & 2 (merged): 外部 RPC 前单次持久事务写入 ATTEMPTED Intent（off-loop），
        # 避免在事件循环内同步执行 record_planned + mark_attempted 两次写库。
        intent_fields = {
            "operation_id": op_id,
            "run_id": run_id,
            "node_id": owner_node_id,
            "attempt": attempt,
            "kind": kind,
        }
        planned_evidence = {"node_type": type(node).__name__, "action_node_id": node.id}
        await run_durable_io(
            _persist_intent_attempted,
            intent_sink,
            **intent_fields,
            evidence=planned_evidence,
        )
        receipt = ctx.begin_operation(op_id, node.id, attempt, kind)

        def _on_attempted(active_receipt: OperationReceipt) -> None:
            # 仅更新内存回执状态，不再在事件循环线程同步写库；
            # 持久 ATTEMPTED 已在进入 executor 前落库，崩溃时天然保守阻断重发。
            if receipt.state == OperationAttemptState.NOT_STARTED:
                receipt.state = OperationAttemptState.ATTEMPTED
            receipt.evidence.setdefault("receipt_id", active_receipt.operation_id)

        op_token = current_operation.set(receipt)
        hook_token = operation_attempted_hook.set(_on_attempted)
        receipts_before = len(ctx.operation_receipts)
        try:
            # Stage 3: Execute external operation
            outcome = await executor(node, ctx)

            # 既有 TelegramNodeExecutor 会为同一节点再创建一条更细粒度的回执。
            # 这里合并内层回执状态，避免外层 Intent 永远停留在 attempted，
            # 导致正常完成的节点在恢复时被误判为不确定。
            nested_receipts = ctx.operation_receipts[receipts_before:]
            nested_attempted = any(
                r.node_id == node.id
                and r.state
                in {
                    OperationAttemptState.ATTEMPTED,
                    OperationAttemptState.UNKNOWN,
                }
                for r in nested_receipts
            )
            nested_confirmed = any(
                r.node_id == node.id and r.state == OperationAttemptState.CONFIRMED
                for r in nested_receipts
            )

            # Stage 4: Persist terminal receipt (single off-loop write transaction)
            if (
                receipt.state == OperationAttemptState.ATTEMPTED
                or nested_confirmed
                or nested_attempted
            ):
                remote_id = (
                    str(outcome.details.get("message_id"))
                    if isinstance(getattr(outcome, "details", None), dict)
                    and outcome.details.get("message_id") is not None
                    else receipt.remote_id
                )
                if nested_attempted:
                    # 内层存在“已尝试但未确认”的回执：即使同时另有确认回执，
                    # 也不能把整个节点标记成功，保持 UNCERTAIN 阻断重发。
                    receipt.state = OperationAttemptState.UNKNOWN
                    _mark_run_uncertain(
                        op_id,
                        f"Run '{run_id}' has uncertain nested operation '{op_id}'",
                    )
                    await run_durable_io(
                        intent_sink.mark_unknown,
                        op_id,
                        evidence={
                            "reason": "nested_operation_unconfirmed",
                            "status": getattr(
                                outcome.status, "value", str(outcome.status)
                            ),
                        },
                    )
                else:
                    evidence = {
                        "status": getattr(outcome.status, "value", str(outcome.status))
                    }
                    if join_status := outcome.details.get("join_status"):
                        evidence["join_status"] = join_status
                    try:
                        await run_durable_io(
                            intent_sink.mark_confirmed,
                            op_id,
                            remote_id=remote_id,
                            evidence=evidence,
                        )
                    except Exception as persist_err:
                        receipt.state = OperationAttemptState.UNKNOWN
                        err_msg = (
                            f"External operation '{op_id}' succeeded but receipt "
                            f"persistence failed: {persist_err}"
                        )
                        _mark_run_uncertain(op_id, err_msg)
                        raise UncertainSideEffectError(
                            err_msg,
                            operation_ids=[op_id],
                            policy=policy,
                        ) from persist_err
                    ctx.mark_operation_confirmed(
                        op_id, {"node_id": node.id, "remote_id": remote_id, **evidence}
                    )
            else:
                # 节点未触发任何外部 RPC（如纯等待/条件节点、预检失败或 NEEDS_MANUAL）：
                # 将入口预写的 ATTEMPTED 回退为 NOT_STARTED，避免后续恢复误判 UNCERTAIN。
                evidence = dict(planned_evidence)
                if outcome.details.get("join_status") == "NEEDS_MANUAL":
                    evidence["join_status"] = "NEEDS_MANUAL"
                    receipt.evidence.update(evidence)
                await run_durable_io(
                    _persist_intent_not_started,
                    intent_sink,
                    **intent_fields,
                    evidence=evidence,
                )
            return outcome
        except asyncio.CancelledError:
            if receipt.state != OperationAttemptState.NOT_STARTED:
                receipt.state = OperationAttemptState.UNKNOWN
                _mark_run_uncertain(
                    op_id,
                    f"External operation '{op_id}' was cancelled after attempt",
                )
                try:
                    await asyncio.shield(
                        run_durable_io(
                            intent_sink.mark_unknown,
                            op_id,
                            evidence={"reason": "cancelled_after_attempt"},
                        )
                    )
                except BaseException:
                    pass
            else:
                try:
                    await asyncio.shield(
                        run_durable_io(
                            _persist_intent_not_started,
                            intent_sink,
                            **intent_fields,
                            evidence=planned_evidence,
                        )
                    )
                except BaseException:
                    pass
            raise
        except UncertainSideEffectError:
            raise
        except Exception as exc:
            nested_receipts = ctx.operation_receipts[receipts_before:]
            nested_attempted = any(
                r.node_id == node.id
                and r.state
                in {
                    OperationAttemptState.ATTEMPTED,
                    OperationAttemptState.UNKNOWN,
                }
                for r in nested_receipts
            )
            if receipt.state != OperationAttemptState.NOT_STARTED or nested_attempted:
                receipt.state = OperationAttemptState.UNKNOWN
                err_msg = (
                    f"External operation '{op_id}' result is uncertain after attempt: "
                    f"{exc}"
                )
                _mark_run_uncertain(op_id, err_msg)
                try:
                    await run_durable_io(
                        intent_sink.mark_unknown,
                        op_id,
                        evidence={
                            "reason": "exception_after_attempt",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                except Exception:
                    pass
                raise UncertainSideEffectError(
                    err_msg,
                    operation_ids=[op_id],
                    policy=policy,
                ) from exc
            try:
                await run_durable_io(
                    _persist_intent_not_started,
                    intent_sink,
                    **intent_fields,
                    evidence=planned_evidence,
                )
            except Exception:
                pass
            raise
        finally:
            operation_attempted_hook.reset(hook_token)
            current_operation.reset(op_token)

    return _guarded_executor
