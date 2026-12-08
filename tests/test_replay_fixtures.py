import pytest

from tg_signer.core.flow_models import ActionNode, ExecutionGraph, WaitEventNode


@pytest.mark.asyncio
async def test_replay_uses_real_wait_rules_without_sending_telegram():
    from backend.services.replay_fixtures import replay_fixture

    graph = ExecutionGraph(
        entry_node_id="send",
        nodes={
            "send": ActionNode(
                id="send",
                action_type="SEND_TEXT",
                params={"text": "/hello"},
                next_node_id="wait",
            ),
            "wait": WaitEventNode(
                id="wait",
                success_patterns=["confirmed"],
                timeout_seconds=0.1,
                metadata={"chat_id": 123},
            ),
        },
    )
    fixture = {
        "version": 1,
        "events": [{"chat_id": 123, "message_id": 2, "text": "confirmed"}],
    }
    first = await replay_fixture(fixture, graph)
    second = await replay_fixture(fixture, graph)
    assert first["status"] == second["status"] == "success"
    assert first["path"] == ["send", "wait"]
    assert first["side_effect_plan"][0]["action_type"] == "SEND_TEXT"


@pytest.mark.parametrize(
    ("reply_override", "expected_business_status"),
    [
        pytest.param({}, "confirmed", id="edited-reply"),
        pytest.param({"chat_id": 456}, "failed", id="different-chat"),
        pytest.param({"message_thread_id": 8}, "failed", id="different-topic"),
        pytest.param({"message_id": 20}, "failed", id="historical-message"),
        pytest.param({"event_type": "NEW_MESSAGE"}, "failed", id="wrong-update-type"),
        pytest.param({"is_outgoing": True}, "failed", id="own-message"),
    ],
)
@pytest.mark.asyncio
async def test_workflow_replay_verifies_business_confirmation_and_sent_action_count(
    reply_override, expected_business_status
):
    from backend.services.replay_fixtures import replay_fixture

    graph = ExecutionGraph(
        entry_node_id="request_checkin",
        nodes={
            "request_checkin": ActionNode(
                id="request_checkin",
                action_type="SEND_TEXT",
                params={"text": "/checkin"},
                next_node_id="confirm_checkin",
            ),
            "confirm_checkin": WaitEventNode(
                id="confirm_checkin",
                event_type="EDITED_MESSAGE",
                success_patterns=["check-in confirmed"],
                timeout_seconds=0.02,
                metadata={"chat_id": 123, "message_thread_id": 7, "min_message_id": 20},
            ),
        },
    )
    pending = {
        "chat_id": 123,
        "message_thread_id": 7,
        "message_id": 21,
        "event_type": "NEW_MESSAGE",
        "text": "pending",
    }
    reply = {**pending, "event_type": "EDITED_MESSAGE", "text": "check-in confirmed"}
    reply.update(reply_override)
    fixture = {"version": 1, "events": [pending, reply, reply.copy()]}

    reports = [await replay_fixture(fixture, graph) for _ in range(2)]
    for report in reports:
        assert report["simulation"] is True
        assert report["path"] == ["request_checkin", "confirm_checkin"]
        assert report["side_effect_plan"] == [
            {
                "node_id": "request_checkin",
                "action_type": "SEND_TEXT",
                "params": {"text": "/checkin"},
            },
        ]
        assert report["business_status"] == expected_business_status
        if expected_business_status == "confirmed":
            assert report["status"] == "success"
            assert report.target_message == "check-in confirmed"
        else:
            assert report["status"] == "failed"
            assert report["failure_category"] == "reply_timeout"


@pytest.mark.asyncio
async def test_replay_refuses_plugin_code_and_unknown_fixture_operations():
    from backend.services.replay_fixtures import replay_fixture

    graph = ExecutionGraph(
        entry_node_id="a",
        nodes={
            "a": ActionNode(
                id="a", action_type="CUSTOM_PLUGIN", params={"plugin_name": "arbitrary"}
            )
        },
    )
    result = await replay_fixture({"version": 1, "events": []}, graph)
    assert result["status"] == "failed"
    with pytest.raises(ValueError, match="version"):
        await replay_fixture({"version": 99, "events": []}, graph)
