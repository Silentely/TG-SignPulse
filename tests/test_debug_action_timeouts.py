import pytest

from backend.services.debug_actions import compile_card, copied_actions, export_actions
from tg_signer.config import SignChatV3
from tg_signer.core.flow_models import ExecutionGraph


@pytest.mark.parametrize(("action_timeout", "ai_timeout"), [(30, 60), (25, 25)])
def test_timeout_survives_debug_compilation_and_native_task_export(
    monkeypatch, action_timeout, ai_timeout
):
    monkeypatch.setenv("SIGN_TASK_ACTION_TIMEOUT", str(action_timeout))
    monkeypatch.setenv("SIGN_TASK_AI_ACTION_TIMEOUT", str(ai_timeout))
    actions = copied_actions(
        {
            "steps": [
                {
                    "step_id": "step_0",
                    "node_type": "action",
                    "action_type": "CLICK_KEYBOARD_BY_TEXT",
                    "params": {"text": "签到", "match_mode": "exact"},
                    "timeout_seconds": 120,
                    "next_step_id": "step_1",
                },
                {
                    "step_id": "step_1",
                    "node_type": "action",
                    "action_type": "SEND_TEXT",
                    "params": {"text": "/status"},
                    "next_step_id": "step_2",
                },
                {
                    "step_id": "step_2",
                    "node_type": "action",
                    "action_type": "REPLY_BY_IMAGE_RECOGNITION",
                    "next_step_id": "COMPLETE",
                },
            ]
        }
    )
    debug_nodes = [
        compile_card(123, action, index)[1] for index, action in enumerate(actions)
    ]
    assert [node.timeout_seconds for node in debug_nodes] == [
        120,
        action_timeout,
        ai_timeout,
    ]
    assert all("timeout" not in action for action in actions[1:])
    actions.extend(
        [
            {"action": 1, "text": "/explicit", "timeout": 25},
            {"action": 6, "timeout": 35},
        ]
    )
    debug_nodes = [compile_card(123, action, i)[1] for i, action in enumerate(actions)]

    exported = export_actions(123, actions)
    graph = ExecutionGraph.compile(SignChatV3(chat_id=123, **exported))
    assert [graph.nodes[node.id].timeout_seconds for node in debug_nodes] == [
        node.timeout_seconds for node in debug_nodes
    ]
    recompiled = ExecutionGraph.compile(graph)
    assert [recompiled.nodes[node.id].timeout_seconds for node in debug_nodes] == [
        120,
        action_timeout,
        ai_timeout,
        25,
        35,
    ]
    copied = copied_actions(exported)
    assert copied[0]["match_mode"] == "exact"
    assert [action["timeout"] for action in copied] == [
        node.timeout_seconds for node in debug_nodes
    ]
