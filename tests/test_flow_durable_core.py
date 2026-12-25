import time

import pytest

from tg_signer.core.flow_durable import (
    TERMINAL_EXECUTION_STATUSES,
    BusinessResult,
    DurableCheckpoint,
    ExecutionSnapshot,
    ExecutionStatus,
    InvalidStateTransitionError,
    WaitCondition,
    WaitKind,
    build_execution_snapshot,
    classify_node_recoverability,
    is_terminal_status,
    validate_status_transition,
)
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    ActionNode,
    ConditionNode,
    DelayNode,
    ExtractorNode,
    ParallelNode,
    SubflowNode,
    WaitEventNode,
)


def test_execution_state_machine_transitions_and_terminal_protection():
    assert validate_status_transition(
        ExecutionStatus.PENDING, ExecutionStatus.QUEUED
    ) == (ExecutionStatus.QUEUED)
    assert validate_status_transition(
        ExecutionStatus.QUEUED, ExecutionStatus.RUNNING
    ) == (ExecutionStatus.RUNNING)
    assert validate_status_transition(
        ExecutionStatus.RUNNING, ExecutionStatus.WAITING
    ) == (ExecutionStatus.WAITING)
    assert (
        validate_status_transition(ExecutionStatus.WAITING, ExecutionStatus.RECOVERING)
        == ExecutionStatus.RECOVERING
    )
    assert (
        validate_status_transition(
            ExecutionStatus.RECOVERING, ExecutionStatus.SUCCEEDED
        )
        == ExecutionStatus.SUCCEEDED
    )

    # Interrupted can recover or transition to UNCERTAIN
    assert (
        validate_status_transition(
            ExecutionStatus.INTERRUPTED, ExecutionStatus.RECOVERING
        )
        == ExecutionStatus.RECOVERING
    )

    # Terminal statuses cannot transition anywhere
    for terminal in TERMINAL_EXECUTION_STATUSES:
        assert is_terminal_status(terminal) is True
        with pytest.raises(InvalidStateTransitionError):
            validate_status_transition(terminal, ExecutionStatus.RUNNING)

    # Illegal skip PENDING -> SUCCEEDED rejected
    with pytest.raises(InvalidStateTransitionError):
        validate_status_transition(ExecutionStatus.PENDING, ExecutionStatus.SUCCEEDED)

    # BusinessResult is distinct from ExecutionStatus
    assert BusinessResult.CONFIRMED.value == "confirmed"
    assert BusinessResult.NEEDS_REVIEW.value == "needs_review"


def test_immutable_execution_snapshot_redacts_secrets_and_isolates_mutations():
    source_graph = {
        "entry": "n1",
        "nodes": [{"id": "n1", "text": "/sign"}],
        "api_key": "sk-secret-123",
        "nested": {"session_string": "1BVtsSecret", "safe": "ok"},
    }
    snap = build_execution_snapshot(
        run_id="run_001",
        account_name="acc1",
        task_name="daily",
        config_revision="rev_abc",
        graph_definition=source_graph,
        policy={"timeout": 60, "bot_token": "123:XYZ"},
    )

    # Mutating original dict after snapshot creation does not affect snapshot
    source_graph["nodes"].append({"id": "n2"})
    assert len(snap.graph_snapshot["nodes"]) == 1

    raw_json = snap.to_json()
    assert "sk-secret-123" not in raw_json
    assert "1BVtsSecret" not in raw_json
    assert "123:XYZ" not in raw_json
    assert snap.graph_snapshot["nested"]["safe"] == "ok"

    restored = ExecutionSnapshot.from_json(raw_json)
    assert restored.snapshot_sha256 == snap.snapshot_sha256
    assert restored.config_revision == "rev_abc"


def test_wait_condition_worker_lock_release_policy():
    now = time.time()
    short_wait = WaitCondition(kind=WaitKind.SHORT_INTERACTIVE, resume_deadline=now + 5)
    assert short_wait.should_release_worker_lock is False

    long_timer = WaitCondition(
        kind=WaitKind.LONG_TIMER, resume_deadline=now + 300, wait_seconds=300
    )
    assert long_timer.should_release_worker_lock is True

    short_flood = WaitCondition(
        kind=WaitKind.FLOOD_WAIT, resume_deadline=now + 5, wait_seconds=5
    )
    assert short_flood.should_release_worker_lock is False

    long_flood = WaitCondition(
        kind=WaitKind.FLOOD_WAIT, resume_deadline=now + 60, wait_seconds=60
    )
    assert long_flood.should_release_worker_lock is True

    msg_wait = WaitCondition(
        kind=WaitKind.TELEGRAM_MESSAGE,
        resume_deadline=now + 30,
        chat_id=1001,
        message_thread_id=7,
        min_message_id=500,
        since_timestamp=now,
    )
    roundtrip = WaitCondition.from_dict(msg_wait.to_dict())
    assert roundtrip.chat_id == 1001
    assert roundtrip.message_thread_id == 7
    assert roundtrip.min_message_id == 500


def test_node_recoverability_and_checkpoint_roundtrip():
    action = ActionNode(id="act1", next_node_id=TERMINAL_COMPLETE_ID)
    assert classify_node_recoverability(action, []).recoverable is True
    assert (
        classify_node_recoverability(
            action, [{"node_id": "act1", "state": "confirmed"}]
        ).recoverable
        is True
    )
    uncertain = classify_node_recoverability(
        action, [{"node_id": "act1", "state": "attempted"}]
    )
    assert uncertain.recoverable is False
    assert uncertain.reason == "action_side_effect_uncertain"

    cond = ConditionNode(
        id="c1",
        expression="x == 1",
        true_node_id=TERMINAL_COMPLETE_ID,
        false_node_id=TERMINAL_COMPLETE_ID,
    )
    assert classify_node_recoverability(cond).recoverable is True
    assert (
        classify_node_recoverability(
            ExtractorNode(id="e1", pattern=".*", next_node_id=TERMINAL_COMPLETE_ID)
        ).recoverable
        is True
    )
    assert (
        classify_node_recoverability(
            DelayNode(
                id="d1", min_seconds=1, max_seconds=2, next_node_id=TERMINAL_COMPLETE_ID
            )
        ).recoverable
        is True
    )
    assert (
        classify_node_recoverability(
            WaitEventNode(id="w1", next_node_id=TERMINAL_COMPLETE_ID)
        ).recoverable
        is True
    )

    par = ParallelNode(
        id="p1",
        branch_entry_ids=["b1"],
        next_node_id=TERMINAL_COMPLETE_ID,
    )
    assert (
        classify_node_recoverability(
            par, [{"node_id": "p1:b1", "state": "unknown"}]
        ).recoverable
        is False
    )
    assert classify_node_recoverability(par, []).recoverable is True

    sub = SubflowNode(
        id="s1",
        subflow_entry_id="sub_entry",
        next_node_id=TERMINAL_COMPLETE_ID,
    )
    assert (
        classify_node_recoverability(
            sub, [{"node_id": "s1:step1", "state": "attempted"}]
        ).recoverable
        is False
    )
    assert classify_node_recoverability(sub, []).recoverable is True

    cp = DurableCheckpoint(
        run_id="run_99",
        step_index=2,
        current_node_id="w1",
        next_node_id="act2",
        completed_node_ids=["act1"],
        variables={"score": 10, "api_key": "must-redact"},
        loop_counts={"loop1": 1},
        retry_counts={"act1": 1},
        wait_condition=WaitCondition(
            kind=WaitKind.TELEGRAM_MESSAGE,
            resume_deadline=time.time() + 20,
            chat_id=123,
            min_message_id=45,
        ),
        recoverable=True,
    )
    as_dict = cp.to_dict()
    assert as_dict["variables"]["api_key"] == "***REDACTED***"
    restored = DurableCheckpoint.from_dict(as_dict)
    assert restored.run_id == "run_99"
    assert restored.completed_node_ids == ["act1"]
    assert restored.wait_condition is not None
    assert restored.wait_condition.min_message_id == 45


def test_checkpoint_identity_roundtrip_and_legacy_json_compat():
    cp = DurableCheckpoint(
        run_id="run_id_v2",
        step_index=1,
        current_node_id="step_0",
        next_node_id="step_1",
        config_revision="abc123revision",
        graph_hash="deadbeef" * 8,
    )
    serialized = cp.to_dict()
    assert serialized["config_revision"] == "abc123revision"
    assert serialized["graph_hash"] == "deadbeef" * 8

    restored = DurableCheckpoint.from_dict(serialized)
    assert restored.config_revision == "abc123revision"
    assert restored.graph_hash == "deadbeef" * 8

    legacy_payload = dict(serialized)
    legacy_payload.pop("config_revision")
    legacy_payload.pop("graph_hash")
    legacy_restored = DurableCheckpoint.from_dict(legacy_payload)
    assert legacy_restored.config_revision == ""
    assert legacy_restored.graph_hash == ""


def test_graph_hash_deterministic_and_sensitive_to_flow_changes():
    import copy

    from tg_signer.core.flow_durable import graph_hash
    from tg_signer.core.flow_models import ExecutionGraph

    g1 = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0",
                action_type="SEND_TEXT",
                params={"text": "/sign"},
                next_node_id="step_1",
            ),
            "step_1": ActionNode(
                id="step_1",
                action_type="SEND_TEXT",
                params={"text": "/claim"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    h1 = graph_hash(g1)
    assert len(h1) == 64
    assert graph_hash(copy.deepcopy(g1)) == h1

    # 恢复态字段变化不得影响图哈希
    resumed = copy.deepcopy(g1)
    resumed.resume_from_node_id = "step_1"
    assert graph_hash(resumed) == h1

    # 嵌套子流程 / 并行分支的 resume_from_node_id 也不得影响图哈希
    nested = ExecutionGraph(
        entry_node_id="p1",
        nodes={
            "p1": ParallelNode(
                id="p1",
                branches=[copy.deepcopy(g1)],
                next_node_id=TERMINAL_COMPLETE_ID,
            )
        },
    )
    nested_resumed = copy.deepcopy(nested)
    nested_resumed.nodes["p1"].branches[0].resume_from_node_id = "step_1"
    assert graph_hash(nested) == graph_hash(nested_resumed)

    # 修改动作参数 -> 哈希变化
    modified = copy.deepcopy(g1)
    modified.nodes["step_1"].params["text"] = "/claim_v2"
    assert graph_hash(modified) != h1

    # 新增动作 -> 哈希变化
    added = copy.deepcopy(g1)
    added.nodes["step_1"].next_node_id = "step_2"
    added.nodes["step_2"] = ActionNode(
        id="step_2",
        action_type="SEND_TEXT",
        params={"text": "/bonus"},
        next_node_id=TERMINAL_COMPLETE_ID,
    )
    assert graph_hash(added) != h1

    # 删除动作 -> 哈希变化
    deleted = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0",
                action_type="SEND_TEXT",
                params={"text": "/sign"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    assert graph_hash(deleted) != h1

    # 重排动作顺序 -> 哈希变化
    reordered = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0",
                action_type="SEND_TEXT",
                params={"text": "/claim"},
                next_node_id="step_1",
            ),
            "step_1": ActionNode(
                id="step_1",
                action_type="SEND_TEXT",
                params={"text": "/sign"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    assert graph_hash(reordered) != h1
