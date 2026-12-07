from __future__ import annotations

import pytest

from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    ActionNode,
    ConditionNode,
    ExecutionGraph,
    NodeStatus,
    RetryPolicy,
)
from tg_signer.core.flow_replay import (
    PulseFlowReplayEngine,
    ReplayTelegramClientGuard,
    ReplayTranscript,
)
from tg_signer.core.operation_receipts import (
    ReplaySideEffectBlockedError,
    mark_operation_attempted,
    replay_mode_active,
)
from tg_signer.core.telegram_actions import click_inline_button_unified


@pytest.mark.asyncio
async def test_replay_verifies_path_conditions_jev_decisions_and_redaction():
    graph = ExecutionGraph(
        entry_node_id="send_checkin",
        nodes={
            "send_checkin": ActionNode(id="send_checkin", next_node_id="check_points"),
            "check_points": ConditionNode(
                id="check_points",
                cases=[{"condition": "vars.points >= 10", "target_id": "bonus_step"}],
                default_target_id=TERMINAL_COMPLETE_ID,
            ),
            "bonus_step": ActionNode(
                id="bonus_step", next_node_id=TERMINAL_COMPLETE_ID
            ),
        },
    )
    transcript = ReplayTranscript(
        run_id="replay_run_1",
        initial_variables={"api_hash": "secret_hash_123", "session_string": "sess_xyz"},
        recorded_outcomes={
            "send_checkin": {
                "status": NodeStatus.SUCCESS,
                "output_text": "签到成功 +15 积分",
                "set_vars": {"points": 15},
            },
            "bonus_step": {
                "status": NodeStatus.SUCCESS,
                "output_text": "领取奖励成功",
            },
        },
        semantic_decisions={
            "send_checkin": {
                "selected": "success",
                "confidence": 0.96,
                "api_key": "sk-secret",
            }
        },
    )
    sanitized = transcript.sanitized()
    assert sanitized.initial_variables["api_hash"] == "***REDACTED***"
    assert sanitized.initial_variables["session_string"] == "***REDACTED***"
    assert sanitized.semantic_decisions["send_checkin"]["api_key"] == "***REDACTED***"

    report = await PulseFlowReplayEngine().replay(
        graph,
        transcript,
        expected_path=["send_checkin", "check_points", "bonus_step"],
    )
    assert report.status == "success"
    assert report.matched_expected_path is True
    assert report.jev_decisions_used["send_checkin"]["selected"] == "success"
    assert set(report.node_results.keys()) == {
        "send_checkin",
        "check_points",
        "bonus_step",
    }


@pytest.mark.asyncio
async def test_replay_verifies_retry_failure_classification_and_crash_resume():
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(
                id="step_1",
                next_node_id="step_2",
                retry_policy=RetryPolicy(
                    max_attempts=2,
                    backoff_seconds=0.0,
                    retry_on_exceptions=["ConnectionResetError"],
                ),
            ),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    transcript = ReplayTranscript(
        run_id="replay_retry_resume",
        recorded_outcomes={
            "step_1:1": {"raise_error": ConnectionResetError("connection reset")},
            "step_1:2": {"status": NodeStatus.SUCCESS, "output_text": "recovered"},
            "step_2": {"status": NodeStatus.SUCCESS, "output_text": "done"},
        },
    )

    report = await PulseFlowReplayEngine().replay(
        graph,
        transcript,
        expected_path=["step_1", "step_2"],
        crash_after_node_id="step_1",
    )
    assert report.status == "success"
    assert report.matched_expected_path is True
    assert report.resumed_from_step == 1
    assert len(report.failure_classifications) == 1
    assert report.failure_classifications[0]["category"] == "transient_network"
    assert report.failure_classifications[0]["retryable"] is True
    assert "step_1" in report.node_results
    assert "step_2" in report.node_results


@pytest.mark.asyncio
async def test_replay_hard_blocks_real_telegram_connection_send_click_and_forward():
    guard = ReplayTelegramClientGuard()
    for method_name in (
        "connect",
        "start",
        "send_message",
        "forward_messages",
        "click",
        "invoke",
    ):
        with pytest.raises(ReplaySideEffectBlockedError):
            await getattr(guard, method_name)("arg")

    assert guard.blocked_attempts == [
        "connect",
        "start",
        "send_message",
        "forward_messages",
        "click",
        "invoke",
    ]

    # Also verify runtime-level hard guard blocks mark_operation_attempted and click_inline_button_unified
    clicked = False

    class _RealLikeButton:
        text = "签到"
        callback_data = b"checkin"

    class _RealLikeMessage:
        async def click(self, _target):
            nonlocal clicked
            clicked = True
            return True

    token = replay_mode_active.set(True)
    try:
        with pytest.raises(ReplaySideEffectBlockedError):
            mark_operation_attempted()

        with pytest.raises(ReplaySideEffectBlockedError):
            await click_inline_button_unified(_RealLikeMessage(), _RealLikeButton())
        assert clicked is False
    finally:
        replay_mode_active.reset(token)
