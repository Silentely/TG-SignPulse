"""Zero-side-effect deterministic replay engine for Durable PulseFlow (Phase 3b).

Replays sanitized historical messages, JEV semantic decisions, and recorded
receipts/outcomes directly through the real ``PulseFlowEngine`` while enforcing
a hard runtime guard that blocks any real Telegram connection, message send,
button click, or forward attempt.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from tg_signer.core.flow_checkpoint_adapter import (
    InMemoryCheckpointSink,
    resume_pulseflow_from_checkpoint,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import DurableCheckpoint, scrub_snapshot_secrets
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
from tg_signer.core.flow_models import (
    BaseFlowNode,
    ExecutionGraph,
    FlowSignal,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import classify_flow_failure
from tg_signer.core.operation_receipts import (
    ReplaySideEffectBlockedError,
    replay_mode_active,
)


class ReplayTelegramClientGuard:
    """Drop-in guard proxy that blocks every real Telegram network/side-effect call."""

    BLOCKED_METHODS = frozenset(
        {
            "connect",
            "start",
            "send_message",
            "send_photo",
            "send_document",
            "forward_messages",
            "click",
            "request_callback_answer",
            "invoke",
            "get_messages",
            "get_chat_history",
            "join_chat",
        }
    )

    def __init__(self) -> None:
        self.blocked_attempts: List[str] = []

    def __getattr__(self, name: str) -> Any:
        if name in self.BLOCKED_METHODS or name.startswith("send_"):

            async def _blocked(*_args: Any, **_kwargs: Any) -> Any:
                self.blocked_attempts.append(name)
                raise ReplaySideEffectBlockedError(
                    f"Telegram client method '{name}' is strictly blocked in replay mode"
                )

            return _blocked
        raise AttributeError(f"ReplayTelegramClientGuard has no attribute '{name}'")


@dataclass
class ReplayTranscript:
    """Sanitized historical inputs used to drive deterministic PulseFlow replay."""

    run_id: str
    messages: List[TelegramMessageEvent] = field(default_factory=list)
    semantic_decisions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    recorded_outcomes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    recorded_receipts: List[Dict[str, Any]] = field(default_factory=list)
    initial_variables: Dict[str, Any] = field(default_factory=dict)

    def sanitized(self) -> "ReplayTranscript":
        """Return a credential-redacted copy safe for storage and replay."""
        return ReplayTranscript(
            run_id=self.run_id,
            messages=list(self.messages),
            semantic_decisions=scrub_snapshot_secrets(self.semantic_decisions),
            recorded_outcomes=scrub_snapshot_secrets(self.recorded_outcomes),
            recorded_receipts=scrub_snapshot_secrets(self.recorded_receipts),
            initial_variables=scrub_snapshot_secrets(self.initial_variables),
        )


@dataclass
class ReplayReport:
    run_id: str
    status: str
    executed_path: List[str]
    node_results: Dict[str, Any]
    checkpoints: List[DurableCheckpoint]
    failure_classifications: List[Dict[str, Any]] = field(default_factory=list)
    jev_decisions_used: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    blocked_side_effect_attempts: List[str] = field(default_factory=list)
    resumed_from_step: Optional[int] = None
    matched_expected_path: Optional[bool] = None


class PulseFlowReplayEngine:
    """Drives the real PulseFlowEngine with sanitized replay transcripts and zero I/O."""

    def __init__(self, engine: Optional[PulseFlowEngine] = None) -> None:
        self._engine = engine or PulseFlowEngine()

    async def replay(
        self,
        graph: ExecutionGraph,
        transcript: ReplayTranscript,
        *,
        expected_path: Optional[Sequence[str]] = None,
        crash_after_node_id: Optional[str] = None,
    ) -> ReplayReport:
        safe_transcript = transcript.sanitized()
        cp_sink = InMemoryCheckpointSink()
        event_bus = TelegramEventBus(buffer_size=max(50, len(safe_transcript.messages)))
        client_guard = ReplayTelegramClientGuard()

        # Pre-populate sanitized messages with current timestamps so TTL never evicts them
        now = time.time()
        for idx, msg in enumerate(safe_transcript.messages):
            fresh_ev = TelegramMessageEvent(
                event_id="",
                chat_id=msg.chat_id,
                message_thread_id=msg.message_thread_id,
                message_id=msg.message_id,
                sender_id=msg.sender_id,
                event_type=msg.event_type,
                text=msg.text,
                occurred_at=now + idx * 0.001,
                is_outgoing=msg.is_outgoing,
                button_snapshot=msg.button_snapshot,
                text_links=msg.text_links,
            )
            await event_bus.publish(fresh_ev)

        ctx = ScopedFlowContext()
        for k, v in safe_transcript.initial_variables.items():
            ctx.set_var(k, v)
        ctx.system["replay_mode"] = True
        ctx.system["replay_client_guard"] = client_guard

        failure_classifications: List[Dict[str, Any]] = []
        jev_used: Dict[str, Dict[str, Any]] = {}
        attempt_counts: Dict[str, int] = {}
        crashed_once = False

        async def _replay_executor(
            node: BaseFlowNode, context: ScopedFlowContext
        ) -> StepOutcome:
            nonlocal crashed_once
            attempt = attempt_counts.get(node.id, 0) + 1
            attempt_counts[node.id] = attempt

            spec = safe_transcript.recorded_outcomes.get(
                f"{node.id}:{attempt}"
            ) or safe_transcript.recorded_outcomes.get(node.id, {})

            if "raise_error" in spec:
                exc_obj = spec["raise_error"]
                err = (
                    exc_obj
                    if isinstance(exc_obj, BaseException)
                    else RuntimeError(str(exc_obj))
                )
                cls_info = classify_flow_failure(err)
                failure_classifications.append(
                    {
                        "node_id": node.id,
                        "attempt": attempt,
                        "category": cls_info.category.value,
                        "failure_code": cls_info.failure_code,
                        "retryable": cls_info.retryable,
                        "retry_after_seconds": cls_info.retry_after_seconds,
                    }
                )
                raise err

            details: Dict[str, Any] = dict(spec.get("details") or {})
            if node.id in safe_transcript.semantic_decisions:
                decision = dict(safe_transcript.semantic_decisions[node.id])
                jev_used[node.id] = decision
                details["jev_decision"] = decision
                if decision.get("disposition") in {"review", "stop"}:
                    details["semantic_disposition"] = decision["disposition"]

            for k, v in (spec.get("set_vars") or {}).items():
                context.set_var(k, v)

            status_raw = spec.get("status", NodeStatus.SUCCESS)
            status = (
                status_raw
                if isinstance(status_raw, NodeStatus)
                else NodeStatus(str(status_raw))
            )
            signal_raw = spec.get("signal", FlowSignal.PROCEED)
            signal = (
                signal_raw
                if isinstance(signal_raw, FlowSignal)
                else FlowSignal(str(signal_raw))
            )
            return StepOutcome(
                node_id=node.id,
                status=status,
                output_text=spec.get("output_text", f"replayed:{node.id}"),
                signal=signal,
                target_node_id=spec.get("target_node_id"),
                matched_terminal=bool(spec.get("matched_terminal", False)),
                details=details,
            )

        async def _after_step_hook(
            node: BaseFlowNode, _outcome: StepOutcome, _context: ScopedFlowContext
        ) -> None:
            nonlocal crashed_once
            if (
                crash_after_node_id
                and node.id == crash_after_node_id
                and not crashed_once
            ):
                crashed_once = True
                raise asyncio.CancelledError(f"simulated replay crash after {node.id}")

        token = replay_mode_active.set(True)
        resumed_from_step: Optional[int] = None
        full_path: List[str] = []
        try:
            try:
                res = await run_pulseflow_with_checkpoints(
                    self._engine,
                    graph,
                    ctx,
                    _replay_executor,
                    run_id=safe_transcript.run_id,
                    sink=cp_sink,
                    event_bus=event_bus,
                    on_step_finish=_after_step_hook if crash_after_node_id else None,
                )
                full_path.extend(res.get("path") or [])
            except asyncio.CancelledError:
                if not crashed_once:
                    raise
                latest_before_resume = cp_sink.load_latest(safe_transcript.run_id)
                assert latest_before_resume is not None
                resumed_from_step = latest_before_resume.step_index
                full_path.extend(latest_before_resume.completed_node_ids)

                resumed_ctx = ScopedFlowContext()
                resumed_ctx.system["replay_mode"] = True
                resumed_ctx.system["replay_client_guard"] = client_guard
                res = await resume_pulseflow_from_checkpoint(
                    self._engine,
                    graph,
                    resumed_ctx,
                    _replay_executor,
                    run_id=safe_transcript.run_id,
                    sink=cp_sink,
                    event_bus=event_bus,
                )
                full_path.extend(res.get("path") or [])
        finally:
            replay_mode_active.reset(token)

        checkpoints = cp_sink.list_for_run(safe_transcript.run_id)
        latest = checkpoints[-1] if checkpoints else None
        matched_expected = (
            list(full_path) == list(expected_path)
            if expected_path is not None
            else None
        )
        return ReplayReport(
            run_id=safe_transcript.run_id,
            status=str(res.get("status", "failed")),
            executed_path=full_path,
            node_results=dict(latest.node_results) if latest else {},
            checkpoints=checkpoints,
            failure_classifications=failure_classifications,
            jev_decisions_used=jev_used,
            blocked_side_effect_attempts=list(client_guard.blocked_attempts),
            resumed_from_step=resumed_from_step,
            matched_expected_path=matched_expected,
        )
