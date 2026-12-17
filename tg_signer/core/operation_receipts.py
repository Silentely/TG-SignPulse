"""Attempt-scoped external operation facts shared across runner adapters."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from tg_signer.context_vars import interactive_debug


class OperationAttemptState(str, Enum):
    NOT_STARTED = "not_started"
    ATTEMPTED = "attempted"
    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"


@dataclass
class OperationReceipt:
    operation_id: str
    node_id: str
    attempt: int
    kind: str
    state: OperationAttemptState = OperationAttemptState.NOT_STARTED
    remote_id: Optional[str] = None
    evidence: dict[str, Any] = field(default_factory=dict)


current_operation: ContextVar[Optional[OperationReceipt]] = ContextVar(
    "pulseflow_current_operation", default=None
)
operation_attempted_hook: ContextVar[Optional[Callable[[OperationReceipt], None]]] = (
    ContextVar("pulseflow_operation_attempted_hook", default=None)
)


def mark_operation_attempted() -> None:
    if replay_mode_active.get():
        raise ReplaySideEffectBlockedError(
            "External Telegram side effects are strictly forbidden during replay mode"
        )
    receipt = current_operation.get()
    if receipt is not None:
        was_not_started = receipt.state == OperationAttemptState.NOT_STARTED
        receipt.state = OperationAttemptState.ATTEMPTED
        if was_not_started or interactive_debug.get():
            hook = operation_attempted_hook.get()
            if hook is not None:
                hook(receipt)


class UnknownOperationResult(RuntimeError):
    non_retryable = True
    failure_code = "operation_unknown"


class ReplaySideEffectBlockedError(RuntimeError):
    """Hard guard error raised if any external side effect is attempted during replay."""

    non_retryable = True
    failure_code = "replay_side_effect_blocked"


replay_mode_active: ContextVar[bool] = ContextVar(
    "pulseflow_replay_mode_active", default=False
)
