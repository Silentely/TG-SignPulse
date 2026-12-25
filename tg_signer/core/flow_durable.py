"""Durable PulseFlow state machine, immutable snapshots, checkpoints, and wait models.

Pure domain module with no FastAPI or SQLAlchemy dependencies so both
``tg_signer`` engine code and ``backend`` persistence layers share a single
source of truth for execution semantics.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence

from tg_signer.core.flow_models import (
    ActionNode,
    BaseFlowNode,
    ConditionNode,
    DelayNode,
    ExecutionGraph,
    ExtractorNode,
    ParallelNode,
    SubflowNode,
    WaitEventNode,
)
from tg_signer.core.operation_receipts import OperationAttemptState


class ExecutionStatus(str, Enum):
    """Persistent execution lifecycle status (distinct from business outcome)."""

    PENDING = "PENDING"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    RETRYING = "RETRYING"
    PAUSED = "PAUSED"
    RECOVERING = "RECOVERING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"
    INTERRUPTED = "INTERRUPTED"
    UNCERTAIN = "UNCERTAIN"


class BusinessResult(str, Enum):
    """Business outcome of a workflow run (distinct from execution status)."""

    PENDING = "pending"
    CONFIRMED = "confirmed"
    ALREADY_DONE = "already_done"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"
    NEEDS_REVIEW = "needs_review"


TERMINAL_EXECUTION_STATUSES: FrozenSet[ExecutionStatus] = frozenset(
    {
        ExecutionStatus.SUCCEEDED,
        ExecutionStatus.FAILED,
        ExecutionStatus.CANCELLED,
        ExecutionStatus.TIMED_OUT,
        ExecutionStatus.UNCERTAIN,
    }
)

ALLOWED_EXECUTION_TRANSITIONS: Mapping[ExecutionStatus, FrozenSet[ExecutionStatus]] = {
    ExecutionStatus.PENDING: frozenset(
        {
            ExecutionStatus.QUEUED,
            ExecutionStatus.RUNNING,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.FAILED,
        }
    ),
    ExecutionStatus.QUEUED: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.FAILED,
        }
    ),
    ExecutionStatus.RUNNING: frozenset(
        {
            ExecutionStatus.WAITING,
            ExecutionStatus.RETRYING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.SUCCEEDED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.INTERRUPTED,
            ExecutionStatus.UNCERTAIN,
        }
    ),
    ExecutionStatus.WAITING: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.RECOVERING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.INTERRUPTED,
            ExecutionStatus.FAILED,
        }
    ),
    ExecutionStatus.RETRYING: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.RECOVERING,
            ExecutionStatus.WAITING,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.INTERRUPTED,
            ExecutionStatus.UNCERTAIN,
        }
    ),
    ExecutionStatus.PAUSED: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.RECOVERING,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.FAILED,
        }
    ),
    ExecutionStatus.INTERRUPTED: frozenset(
        {
            ExecutionStatus.RECOVERING,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.UNCERTAIN,
        }
    ),
    ExecutionStatus.RECOVERING: frozenset(
        {
            ExecutionStatus.RUNNING,
            ExecutionStatus.WAITING,
            ExecutionStatus.PAUSED,
            ExecutionStatus.SUCCEEDED,
            ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED,
            ExecutionStatus.TIMED_OUT,
            ExecutionStatus.UNCERTAIN,
        }
    ),
    ExecutionStatus.SUCCEEDED: frozenset(),
    ExecutionStatus.FAILED: frozenset(),
    ExecutionStatus.CANCELLED: frozenset(),
    ExecutionStatus.TIMED_OUT: frozenset(),
    ExecutionStatus.UNCERTAIN: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an execution status transition violates state machine rules."""


def is_terminal_status(status: ExecutionStatus | str) -> bool:
    coerced = ExecutionStatus(status)
    return coerced in TERMINAL_EXECUTION_STATUSES


def validate_status_transition(
    current: ExecutionStatus | str, target: ExecutionStatus | str
) -> ExecutionStatus:
    """Validate transition ``current -> target`` and return coerced target status."""
    cur = ExecutionStatus(current)
    nxt = ExecutionStatus(target)
    if cur in TERMINAL_EXECUTION_STATUSES:
        raise InvalidStateTransitionError(
            f"Terminal status '{cur.value}' cannot transition to '{nxt.value}'"
        )
    allowed = ALLOWED_EXECUTION_TRANSITIONS.get(cur, frozenset())
    if nxt not in allowed:
        raise InvalidStateTransitionError(
            f"Illegal execution status transition: '{cur.value}' -> '{nxt.value}'"
        )
    return nxt


class WaitKind(str, Enum):
    """Explicit classification of wait/timer nodes for worker-lock release policy."""

    SHORT_INTERACTIVE = "short_interactive"
    LONG_TIMER = "long_timer"
    FLOOD_WAIT = "flood_wait"
    RETRY_BACKOFF = "retry_backoff"
    TELEGRAM_MESSAGE = "telegram_message"


LONG_WAIT_RELEASE_THRESHOLD_SECONDS = 15.0


@dataclass(frozen=True)
class WaitCondition:
    kind: WaitKind
    resume_deadline: float
    chat_id: Optional[int] = None
    message_thread_id: Optional[int] = None
    min_message_id: Optional[int] = None
    since_timestamp: Optional[float] = None
    event_types: tuple[str, ...] = ("new_message", "edited_message")
    wait_seconds: Optional[float] = None

    @property
    def should_release_worker_lock(self) -> bool:
        if self.kind == WaitKind.LONG_TIMER:
            return True
        if self.kind in {WaitKind.FLOOD_WAIT, WaitKind.RETRY_BACKOFF}:
            return (self.wait_seconds or 0.0) >= LONG_WAIT_RELEASE_THRESHOLD_SECONDS
        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind.value,
            "resume_deadline": self.resume_deadline,
            "chat_id": self.chat_id,
            "message_thread_id": self.message_thread_id,
            "min_message_id": self.min_message_id,
            "since_timestamp": self.since_timestamp,
            "event_types": list(self.event_types),
            "wait_seconds": self.wait_seconds,
            "should_release_worker_lock": self.should_release_worker_lock,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WaitCondition":
        return cls(
            kind=WaitKind(data["kind"]),
            resume_deadline=float(data["resume_deadline"]),
            chat_id=data.get("chat_id"),
            message_thread_id=data.get("message_thread_id"),
            min_message_id=data.get("min_message_id"),
            since_timestamp=data.get("since_timestamp"),
            event_types=tuple(
                data.get("event_types") or ("new_message", "edited_message")
            ),
            wait_seconds=data.get("wait_seconds"),
        )


def scrub_snapshot_secrets(value: Any) -> Any:
    """Recursively strip or mask credential-like fields and embedded secrets before snapshot/checkpoint storage."""
    from tg_signer.semantic.security import redact_sensitive_mapping

    return redact_sensitive_mapping(
        value,
        replacement="***REDACTED***",
        preserve_empty=True,
    )


@dataclass(frozen=True)
class ExecutionSnapshot:
    """Immutable workflow definition and policy snapshot fixed at run admission."""

    run_id: str
    account_name: str
    task_name: str
    config_revision: str
    workflow_version: str
    graph_snapshot: Dict[str, Any]
    policy_snapshot: Dict[str, Any]
    snapshot_sha256: str
    created_at: float

    def to_json(self) -> str:
        return json.dumps(
            {
                "run_id": self.run_id,
                "account_name": self.account_name,
                "task_name": self.task_name,
                "config_revision": self.config_revision,
                "workflow_version": self.workflow_version,
                "graph_snapshot": self.graph_snapshot,
                "policy_snapshot": self.policy_snapshot,
                "snapshot_sha256": self.snapshot_sha256,
                "created_at": self.created_at,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> "ExecutionSnapshot":
        data = json.loads(raw)
        return cls(
            run_id=str(data["run_id"]),
            account_name=str(data["account_name"]),
            task_name=str(data["task_name"]),
            config_revision=str(data["config_revision"]),
            workflow_version=str(data["workflow_version"]),
            graph_snapshot=dict(data.get("graph_snapshot") or {}),
            policy_snapshot=dict(data.get("policy_snapshot") or {}),
            snapshot_sha256=str(data["snapshot_sha256"]),
            created_at=float(data["created_at"]),
        )


def build_execution_snapshot(
    *,
    run_id: str,
    account_name: str,
    task_name: str,
    config_revision: str,
    graph_definition: Mapping[str, Any],
    policy: Optional[Mapping[str, Any]] = None,
    workflow_version: str = "pulseflow-v4",
    created_at: Optional[float] = None,
) -> ExecutionSnapshot:
    """Create a deep-copied, redacted, integrity-hashed immutable snapshot."""
    sanitized_graph = scrub_snapshot_secrets(dict(graph_definition))
    sanitized_policy = scrub_snapshot_secrets(dict(policy or {}))
    canonical = json.dumps(
        {
            "config_revision": config_revision,
            "workflow_version": workflow_version,
            "graph_snapshot": sanitized_graph,
            "policy_snapshot": sanitized_policy,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return ExecutionSnapshot(
        run_id=run_id,
        account_name=account_name,
        task_name=task_name,
        config_revision=config_revision,
        workflow_version=workflow_version,
        graph_snapshot=sanitized_graph,
        policy_snapshot=sanitized_policy,
        snapshot_sha256=digest,
        created_at=created_at if created_at is not None else time.time(),
    )


@dataclass(frozen=True)
class NodeRecoverability:
    recoverable: bool
    reason: str = ""


def _has_uncertain_receipt(node_id: str, receipts: Sequence[Mapping[str, Any]]) -> bool:
    uncertain_states = {
        OperationAttemptState.ATTEMPTED.value,
        OperationAttemptState.UNKNOWN.value,
    }
    for receipt in receipts:
        r_node = str(receipt.get("node_id") or "")
        r_state = str(receipt.get("state") or "")
        if (r_node == node_id or r_node.startswith(f"{node_id}:")) and (
            r_state in uncertain_states
        ):
            return True
    return False


def classify_node_recoverability(
    node: BaseFlowNode,
    receipts: Sequence[Mapping[str, Any]] = (),
) -> NodeRecoverability:
    """Explicitly classify whether a node can be safely resumed after crash.

    Never claims unconditional recoverability: external side-effect nodes with
    unconfirmed receipts are explicitly marked non-recoverable.
    """
    if isinstance(node, (ConditionNode, ExtractorNode, DelayNode, WaitEventNode)):
        return NodeRecoverability(recoverable=True, reason="deterministic_or_wait_node")
    if isinstance(node, ActionNode):
        if _has_uncertain_receipt(node.id, receipts):
            return NodeRecoverability(
                recoverable=False, reason="action_side_effect_uncertain"
            )
        return NodeRecoverability(
            recoverable=True, reason="action_no_uncertain_receipt"
        )
    if isinstance(node, ParallelNode):
        if _has_uncertain_receipt(node.id, receipts):
            return NodeRecoverability(
                recoverable=False, reason="parallel_branch_uncertain"
            )
        return NodeRecoverability(recoverable=True, reason="parallel_branches_clean")
    if isinstance(node, SubflowNode):
        if _has_uncertain_receipt(node.id, receipts):
            return NodeRecoverability(
                recoverable=False, reason="subflow_side_effect_uncertain"
            )
        return NodeRecoverability(recoverable=True, reason="subflow_clean")
    return NodeRecoverability(
        recoverable=False, reason=f"unsupported_node_type:{type(node).__name__}"
    )


_GRAPH_RUNTIME_STATE_FIELDS: FrozenSet[str] = frozenset(
    {
        "resume_from_node_id",
        "initial_completed",
        "initial_step_index",
        "initial_node_results",
        "initial_previous_node_id",
    }
)


def _model_to_dict(model: Any) -> Dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump()
    if hasattr(model, "dict"):
        return model.dict()
    return dict(model)


def _canonicalize_graph_value(value: Any) -> Any:
    """将 ExecutionGraph / 节点及其嵌套字段规范化为确定性可序列化结构。

    忽略恢复态/执行态字段，排除易变对象 repr，确保相同流程图始终得到相同摘要。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, ExecutionGraph):
        raw = _model_to_dict(value)
        return {
            str(k): _canonicalize_graph_value(v)
            for k, v in sorted(raw.items(), key=lambda item: str(item[0]))
            if str(k) not in _GRAPH_RUNTIME_STATE_FIELDS
        }
    if hasattr(value, "model_dump") or hasattr(value, "dict"):
        raw = _model_to_dict(value)
        return _canonicalize_graph_value(raw)
    if isinstance(value, Mapping):
        return {
            str(k): _canonicalize_graph_value(v)
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
            if str(k) not in _GRAPH_RUNTIME_STATE_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [_canonicalize_graph_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized_items = [_canonicalize_graph_value(item) for item in value]
        return sorted(
            normalized_items,
            key=lambda item: json.dumps(
                item, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
        )
    if callable(value):
        module = getattr(value, "__module__", "") or ""
        qualname = getattr(value, "__qualname__", None) or getattr(
            value, "__name__", type(value).__qualname__
        )
        return f"<callable:{module}.{qualname}>"
    return f"<object:{type(value).__module__}.{type(value).__qualname__}>"


def graph_hash(graph: ExecutionGraph) -> str:
    """计算编译后 ExecutionGraph 的确定性 SHA-256 摘要。

    忽略 resume_from_node_id 等执行/恢复态字段；节点增删改、边变化或动作重排
    均会产生不同的哈希值。
    """
    canonical = _canonicalize_graph_value(graph)
    payload = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class DurableCheckpoint:
    """Minimal durable recovery state persisted after node transitions."""

    run_id: str
    step_index: int
    current_node_id: str
    next_node_id: Optional[str] = None
    completed_node_ids: List[str] = field(default_factory=list)
    node_results: Dict[str, Any] = field(default_factory=dict)
    variables: Dict[str, Any] = field(default_factory=dict)
    # 上一步输出：恢复时回填到 ScopedFlowContext.last_output，供
    # ``{prev.output}`` / ``{last_message}`` 等模板继续取到已产生的文本。
    last_output: str = ""
    # 增量推导的业务状态：终态检查点恢复时避免一律退化为 not_evaluated，
    # 丢失 WaitEventNode 已确认或 partial 的语义。
    business_status: str = "not_evaluated"
    branch_state: Dict[str, Any] = field(default_factory=dict)
    subflow_stack: List[str] = field(default_factory=list)
    loop_counts: Dict[str, int] = field(default_factory=dict)
    retry_counts: Dict[str, int] = field(default_factory=dict)
    wait_condition: Optional[WaitCondition] = None
    operation_receipts: List[Dict[str, Any]] = field(default_factory=list)
    workflow_version: str = "pulseflow-v4"
    config_revision: str = ""
    graph_hash: str = ""
    recoverable: bool = True
    non_recoverable_reason: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "step_index": self.step_index,
            "current_node_id": self.current_node_id,
            "next_node_id": self.next_node_id,
            "completed_node_ids": list(self.completed_node_ids),
            "node_results": scrub_snapshot_secrets(self.node_results),
            "variables": scrub_snapshot_secrets(self.variables),
            "last_output": self.last_output,
            "business_status": self.business_status,
            "branch_state": scrub_snapshot_secrets(self.branch_state),
            "subflow_stack": list(self.subflow_stack),
            "loop_counts": dict(self.loop_counts),
            "retry_counts": dict(self.retry_counts),
            "wait_condition": (
                self.wait_condition.to_dict()
                if self.wait_condition is not None
                else None
            ),
            "operation_receipts": scrub_snapshot_secrets(self.operation_receipts),
            "workflow_version": self.workflow_version,
            "config_revision": self.config_revision,
            "graph_hash": self.graph_hash,
            "recoverable": self.recoverable,
            "non_recoverable_reason": self.non_recoverable_reason,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DurableCheckpoint":
        raw_wait = data.get("wait_condition")
        return cls(
            run_id=str(data["run_id"]),
            step_index=int(data["step_index"]),
            current_node_id=str(data["current_node_id"]),
            next_node_id=data.get("next_node_id"),
            completed_node_ids=list(data.get("completed_node_ids") or []),
            node_results=dict(data.get("node_results") or {}),
            variables=dict(data.get("variables") or {}),
            last_output=str(data.get("last_output") or ""),
            business_status=str(data.get("business_status") or "not_evaluated"),
            branch_state=dict(data.get("branch_state") or {}),
            subflow_stack=list(data.get("subflow_stack") or []),
            loop_counts={
                str(k): int(v) for k, v in (data.get("loop_counts") or {}).items()
            },
            retry_counts={
                str(k): int(v) for k, v in (data.get("retry_counts") or {}).items()
            },
            wait_condition=(
                WaitCondition.from_dict(raw_wait)
                if isinstance(raw_wait, Mapping)
                else None
            ),
            operation_receipts=list(data.get("operation_receipts") or []),
            workflow_version=str(data.get("workflow_version") or "pulseflow-v4"),
            config_revision=str(data.get("config_revision") or ""),
            graph_hash=str(data.get("graph_hash") or ""),
            recoverable=bool(data.get("recoverable", True)),
            non_recoverable_reason=str(data.get("non_recoverable_reason") or ""),
            created_at=float(data.get("created_at") or time.time()),
        )
