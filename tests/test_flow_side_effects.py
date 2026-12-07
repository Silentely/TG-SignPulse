from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import DbOperationIntentSink
from tg_signer.core.flow_checkpoint_adapter import (
    InMemoryCheckpointSink,
    resume_pulseflow_from_checkpoint,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import DurableCheckpoint, ExecutionStatus
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    ActionNode,
    ExecutionGraph,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import (
    InMemoryOperationIntentSink,
    UncertainSideEffectError,
    UncertainSideEffectPolicy,
    classify_flow_failure,
    inspect_run_side_effect_safety,
    wrap_executor_with_side_effect_guard,
)
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    UnknownOperationResult,
    mark_operation_attempted,
)
from tg_signer.core.telegram_actions import click_inline_button_unified
from tg_signer.runtime.errors import ErrorCategory


@pytest.fixture
def intent_session_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'intents.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.mark.asyncio
async def test_side_effect_five_stage_db_closed_loop(intent_session_factory):
    intent_sink = DbOperationIntentSink(intent_session_factory)
    cp_sink = InMemoryCheckpointSink()
    graph = ExecutionGraph(
        entry_node_id="send_1",
        nodes={
            "send_1": ActionNode(id="send_1", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    sent_calls = 0

    async def send_executor(node, _ctx):
        nonlocal sent_calls
        mark_operation_attempted()
        sent_calls += 1
        return StepOutcome(
            node_id=node.id,
            status=NodeStatus.SUCCESS,
            output_text="sent",
            details={"message_id": 998877},
        )

    res = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        send_executor,
        run_id="run_se_ok",
        sink=cp_sink,
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    assert sent_calls == 1

    records = intent_sink.list_for_run("run_se_ok")
    assert len(records) == 1
    assert records[0].operation_id == "run_se_ok:send_1:1"
    assert records[0].state == OperationAttemptState.CONFIRMED
    assert records[0].remote_id == "998877"
    assert intent_sink.list_uncertain_for_run("run_se_ok") == []
    safety = inspect_run_side_effect_safety("run_se_ok", intent_sink)
    assert safety.safe_to_resume is True


@pytest.mark.asyncio
async def test_click_inline_button_unified_marks_operation_attempted(
    intent_session_factory,
):
    intent_sink = DbOperationIntentSink(intent_session_factory)
    graph = ExecutionGraph(
        entry_node_id="click_1",
        nodes={"click_1": ActionNode(id="click_1", next_node_id=TERMINAL_COMPLETE_ID)},
    )

    class _FakeButton:
        text = "签到"
        callback_data = b"checkin"

    class _FakeMessage:
        def __init__(self) -> None:
            self.clicked: list[object] = []

        async def click(self, target):
            self.clicked.append(target)
            return True

    msg = _FakeMessage()
    btn = _FakeButton()

    async def click_executor(node, _ctx):
        ok = await click_inline_button_unified(msg, btn)
        assert ok is True
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        click_executor,
        run_id="run_click_se",
        sink=InMemoryCheckpointSink(),
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    assert msg.clicked == ["签到"]

    records = intent_sink.list_for_run("run_click_se")
    assert len(records) == 1
    assert records[0].state == OperationAttemptState.CONFIRMED


@pytest.mark.asyncio
async def test_crash_after_send_before_receipt_marks_uncertain_and_blocks_resend(
    intent_session_factory,
):
    intent_sink = DbOperationIntentSink(intent_session_factory)
    cp_sink = InMemoryCheckpointSink()
    # Suppose step_0 already completed before step_1 attempts external action.
    cp_sink.save(
        DurableCheckpoint(
            run_id="run_uncertain_crash",
            step_index=1,
            current_node_id="step_0",
            next_node_id="send_1",
            completed_node_ids=["step_0"],
            recoverable=True,
        )
    )
    graph = ExecutionGraph(
        entry_node_id="send_1",
        nodes={"send_1": ActionNode(id="send_1", next_node_id=TERMINAL_COMPLETE_ID)},
    )
    external_sends = 0

    async def crash_after_send_executor(node, _ctx):
        nonlocal external_sends
        mark_operation_attempted()
        external_sends += 1
        # Simulate transport timeout / crash after Telegram accepted the send
        raise ConnectionError("connection reset after send")

    guarded = wrap_executor_with_side_effect_guard(
        crash_after_send_executor,
        run_id="run_uncertain_crash",
        intent_sink=intent_sink,
        policy=UncertainSideEffectPolicy.PAUSE_FOR_REVIEW,
    )
    with pytest.raises(UncertainSideEffectError) as exc_info:
        await guarded(graph.nodes["send_1"], ScopedFlowContext())

    assert external_sends == 1
    assert exc_info.value.operation_ids == ["run_uncertain_crash:send_1:1"]
    assert exc_info.value.policy == UncertainSideEffectPolicy.PAUSE_FOR_REVIEW

    safety = inspect_run_side_effect_safety(
        "run_uncertain_crash",
        intent_sink,
        policy=UncertainSideEffectPolicy.PAUSE_FOR_REVIEW,
    )
    assert safety.safe_to_resume is False
    assert safety.recommended_status == ExecutionStatus.PAUSED
    assert safety.uncertain_operation_ids == ("run_uncertain_crash:send_1:1",)

    # Attempting to resume MUST NOT resend!
    async def resend_executor(node, _ctx):
        nonlocal external_sends
        external_sends += 1
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    with pytest.raises(UncertainSideEffectError, match="automatic resend"):
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            resend_executor,
            run_id="run_uncertain_crash",
            sink=cp_sink,
            intent_sink=intent_sink,
            uncertain_policy=UncertainSideEffectPolicy.TERMINATE_UNCERTAIN,
        )
    assert external_sends == 1


@pytest.mark.asyncio
async def test_receipt_persistence_failure_yields_uncertain_and_blocks_retry():
    class _FailingConfirmSink(InMemoryOperationIntentSink):
        def mark_confirmed(self, operation_id, *, remote_id=None, evidence=None):
            raise RuntimeError("db disk full during receipt write")

    intent_sink = _FailingConfirmSink()
    node = ActionNode(id="send_2", next_node_id=TERMINAL_COMPLETE_ID)
    external_calls = 0

    async def ok_send(_node, _ctx):
        nonlocal external_calls
        mark_operation_attempted()
        external_calls += 1
        return StepOutcome(node_id=_node.id, status=NodeStatus.SUCCESS)

    guarded = wrap_executor_with_side_effect_guard(
        ok_send,
        run_id="run_receipt_fail",
        intent_sink=intent_sink,
    )
    with pytest.raises(UncertainSideEffectError, match="receipt persistence failed"):
        await guarded(node, ScopedFlowContext())

    # Intent remains in ATTEMPTED in the sink -> still recognized as UNCERTAIN
    assert external_calls == 1
    safety = inspect_run_side_effect_safety("run_receipt_fail", intent_sink)
    assert safety.safe_to_resume is False
    assert safety.recommended_status == ExecutionStatus.UNCERTAIN

    # Re-calling guarded executor must block immediately without executing ok_send again
    with pytest.raises(UncertainSideEffectError):
        await guarded(node, ScopedFlowContext())
    assert external_calls == 1


def test_classify_flow_failure_covers_all_seven_categories():
    class _FloodWait(Exception):
        def __init__(self, value: int):
            super().__init__(f"FLOOD_WAIT_{value}")
            self.value = value

    class _BusinessError(RuntimeError):
        non_retryable = True
        failure_code = "already_signed_today"

    # 1. Transient network
    c1 = classify_flow_failure(ConnectionResetError("connection reset by peer"))
    assert c1.category == ErrorCategory.TRANSIENT_NETWORK
    assert c1.retryable is True

    # 2. FloodWait
    c2 = classify_flow_failure(_FloodWait(42))
    assert c2.category == ErrorCategory.FLOOD_WAIT
    assert c2.retryable is True
    assert c2.retry_after_seconds == 42.0

    # 3. Session invalid
    c3 = classify_flow_failure(RuntimeError("AUTH_KEY_UNREGISTERED"))
    assert c3.category == ErrorCategory.SESSION_INVALID
    assert c3.retryable is False

    # 4. Permission denied
    c4 = classify_flow_failure(PermissionError("CHAT_WRITE_FORBIDDEN"))
    assert c4.category == ErrorCategory.PERMISSION_DENIED
    assert c4.retryable is False

    # 5. Non-retryable business error
    c5 = classify_flow_failure(_BusinessError("already signed"))
    assert c5.category == ErrorCategory.NON_RETRYABLE_BUSINESS
    assert c5.retryable is False
    assert c5.failure_code == "already_signed_today"

    # 6. Uncertain side effect
    c6 = classify_flow_failure(UnknownOperationResult("send result unknown"))
    assert c6.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    assert c6.retryable is False

    c6b = classify_flow_failure(UncertainSideEffectError("stuck in attempted"))
    assert c6b.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    assert c6b.retryable is False

    # 7. User cancelled
    c7 = classify_flow_failure(asyncio.CancelledError("user cancelled"))
    assert c7.category == ErrorCategory.CANCELLED
    assert c7.retryable is False


def test_in_memory_intent_sink_lifecycle_and_idempotency():
    sink = InMemoryOperationIntentSink()
    sink.record_planned(
        operation_id="op_m1",
        run_id="run_m",
        node_id="n1",
        attempt=1,
        kind="telegram",
        evidence={"a": 1},
    )
    # Idempotent update merges evidence
    sink.record_planned(
        operation_id="op_m1",
        run_id="run_m",
        node_id="n1",
        attempt=1,
        kind="telegram",
        evidence={"b": 2},
    )
    sink.mark_attempted("op_m1", evidence={"sent": True})
    sink.mark_attempted("missing_op")
    assert len(sink.list_uncertain_for_run("run_m")) == 1

    sink.mark_confirmed("op_m1", remote_id="msg_1", evidence={"ok": True})
    sink.mark_confirmed("missing_op")
    assert sink.list_uncertain_for_run("run_m") == []
    recs = sink.list_for_run("run_m")
    assert len(recs) == 1
    assert recs[0].remote_id == "msg_1"
    assert recs[0].evidence["a"] == 1
    assert recs[0].evidence["b"] == 2

    sink.mark_unknown("op_m1", evidence={"err": "lost"})
    sink.mark_unknown("missing_op")
    assert len(sink.list_uncertain_for_run("run_m")) == 1
