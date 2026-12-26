"""Signer 当前 config_revision 真实接入与 durable 检查点修订比对测试（Batch C5 / C1 遗留）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.services.sign_task_runner import _runner_instantiate_signer
from tg_signer.core.flow_checkpoint_adapter import (
    CheckpointRevisionMismatchError,
    InMemoryCheckpointSink,
    graph_hash,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import DurableCheckpoint
from tg_signer.core.flow_durable_binding import DurableRunBinding
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_event_bus import TelegramEventBus
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    ActionNode,
    ExecutionGraph,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import InMemoryOperationIntentSink
from tg_signer.core.signer_runner import (
    SignerRunnerMixin,
    resolve_current_config_revision,
)
from tg_signer.semantic.models import CONFIG_REVISION_UNKNOWN, config_revision


class _DummySigner(SignerRunnerMixin):
    def __init__(self, *, raw_task_config=None, task_config=None) -> None:
        self.raw_task_config = raw_task_config
        self.task_config = task_config


@pytest.mark.asyncio
async def test_runner_instantiate_signer_attaches_raw_and_normalized_task_config(
    tmp_path, monkeypatch
):
    captured_signers = []

    class _FakeBackendUserSigner:
        def __init__(self, **kwargs):
            self.init_kwargs = kwargs
            captured_signers.append(self)

    monkeypatch.setattr(
        "backend.utils.tg_session.get_account_storage_id",
        lambda account: f"storage_{account}",
    )

    raw_cfg = {
        "sign_at": "08:30",
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
        "notify_on_failure": True,
    }
    task_cfg = {
        **raw_cfg,
        "name": "daily",
        "revision": config_revision(raw_cfg),
    }
    state = {
        "svc": SimpleNamespace(workdir=tmp_path),
        "BackendUserSigner": _FakeBackendUserSigner,
        "task_name": "daily",
        "session_dir": tmp_path,
        "account_name": "acc1",
        "proxy_dict": None,
        "session_string": None,
        "use_in_memory": False,
        "api_id": 12345,
        "api_hash": "hash",
        "signer_no_updates": True,
        "task_notify_on_failure": True,
        "task_cfg": task_cfg,
        "raw_task_cfg": raw_cfg,
    }

    await _runner_instantiate_signer(state)

    signer = state["signer"]
    assert signer is captured_signers[0]
    assert signer.raw_task_config == raw_cfg
    assert signer.task_config == task_cfg
    assert resolve_current_config_revision(signer) == config_revision(raw_cfg)


def test_resolve_current_config_revision_supports_dict_objects_and_empty():
    raw_cfg = {"sign_at": "08:30", "enabled": True}
    expected = config_revision(raw_cfg)

    class _WithToDict:
        def to_dict(self):
            return dict(raw_cfg)

    class _WithDict:
        def dict(self):
            return dict(raw_cfg)

    assert resolve_current_config_revision(raw_cfg) == expected
    assert resolve_current_config_revision(_WithToDict()) == expected
    assert resolve_current_config_revision(_WithDict()) == expected

    # signer 优先使用 raw_task_config，回退 task_config
    other_cfg = {"sign_at": "09:00", "enabled": True}
    signer_both = _DummySigner(raw_task_config=raw_cfg, task_config=other_cfg)
    assert resolve_current_config_revision(signer_both) == expected

    signer_fallback = _DummySigner(raw_task_config=None, task_config=_WithToDict())
    assert resolve_current_config_revision(signer_fallback) == expected

    # 无配置返回空（CONFIG_REVISION_UNKNOWN）
    assert resolve_current_config_revision(None) == CONFIG_REVISION_UNKNOWN
    assert resolve_current_config_revision({}) == CONFIG_REVISION_UNKNOWN
    assert resolve_current_config_revision(_DummySigner()) == CONFIG_REVISION_UNKNOWN


@pytest.mark.asyncio
async def test_durable_pulseflow_detects_non_graph_config_revision_drift_and_allows_unchanged():
    graph = ExecutionGraph(
        entry_node_id="step_1",
        nodes={
            "step_1": ActionNode(id="step_1", next_node_id="step_2"),
            "step_2": ActionNode(id="step_2", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )
    g_hash = graph_hash(graph)

    raw_v1 = {
        "sign_at": "08:30",
        "notify_on_success": False,
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
    }
    raw_v2 = {
        **raw_v1,
        "notify_on_success": True,  # 非图配置变化：graph_hash 不变，仅 config_revision 变化
    }
    rev_v1 = config_revision(raw_v1)
    rev_v2 = config_revision(raw_v2)
    assert rev_v1 != rev_v2

    chat = SimpleNamespace(chat_id=1001, message_thread_id=None, name="daily")
    cp_sink = InMemoryCheckpointSink()
    intent_sink = InMemoryOperationIntentSink()
    binding = DurableRunBinding(
        run_id="run_c5_rev_check",
        account_name="acc1",
        task_name="daily",
        checkpoint_sink=cp_sink,
        intent_sink=intent_sink,
        config_revision=rev_v1,
    )
    scope_run_id = binding.scope_run_id(chat.chat_id, chat.message_thread_id)
    cp_sink.save(
        DurableCheckpoint(
            run_id=scope_run_id,
            step_index=1,
            current_node_id="step_1",
            next_node_id="step_2",
            completed_node_ids=["step_1"],
            node_results={"step_1": {"status": "success"}},
            config_revision=rev_v1,
            graph_hash=g_hash,
            recoverable=True,
        )
    )

    executed: list[str] = []

    async def _executor(node, ctx):
        executed.append(node.id)
        return StepOutcome(
            node_id=node.id, status=NodeStatus.SUCCESS, output_text=f"{node.id} ok"
        )

    # 1) ctx.system 为空，但 signer.raw_task_config 已变为 R2（图未变） -> 必须触发修订不匹配
    signer_drifted = _DummySigner(raw_task_config=raw_v2)
    with pytest.raises(CheckpointRevisionMismatchError):
        await signer_drifted._run_durable_pulseflow(
            binding=binding,
            chat=chat,
            engine=PulseFlowEngine(),
            graph=graph,
            ctx=ScopedFlowContext(),
            executor=_executor,
            bus=TelegramEventBus(),
        )
    assert executed == []
    assert binding.revision_mismatch_reason

    # 2) signer.raw_task_config 仍为 R1（配置未变） -> 恢复通过并仅执行剩余节点 step_2
    binding_ok = DurableRunBinding(
        run_id="run_c5_rev_check",
        account_name="acc1",
        task_name="daily",
        checkpoint_sink=cp_sink,
        intent_sink=intent_sink,
        config_revision=rev_v1,
    )
    signer_same = _DummySigner(raw_task_config=raw_v1)
    res = await signer_same._run_durable_pulseflow(
        binding=binding_ok,
        chat=chat,
        engine=PulseFlowEngine(),
        graph=graph,
        ctx=ScopedFlowContext(),
        executor=_executor,
        bus=TelegramEventBus(),
    )
    assert res["status"] == "success"
    assert executed == ["step_2"]
