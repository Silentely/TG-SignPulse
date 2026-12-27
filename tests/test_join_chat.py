import asyncio
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pyrogram import errors, types
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import DbCheckpointSink, DbOperationIntentSink
from tg_signer.config import JoinChatAction, SignChatV3, normalize_join_chat_target
from tg_signer.core.flow_adapter import TelegramNodeExecutor
from tg_signer.core.flow_checkpoint_adapter import (
    retry_pulseflow_from_failed_node,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_models import ExecutionGraph
from tg_signer.core.operation_receipts import OperationAttemptState
from tg_signer.core.signer_actions import SignerActionsMixin

FRONTEND_FLOW_FIXTURES = (
    Path(__file__).resolve().parents[1] / "frontend/src/test/fixtures"
)
REPLY_TEXT_CASES = {
    case["text"]: case
    for case in json.loads(
        (FRONTEND_FLOW_FIXTURES / "reply-text-links.json").read_text(encoding="utf-8")
    )
}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("@group_name", "@group_name"),
        (-1001234567, -1001234567),
        ("  -1001234567  ", -1001234567),
        ("t.me/group_name", "@group_name"),
        ("https://t.me/group_name", "@group_name"),
        ("t.me/+invite-token", "https://t.me/+invite-token"),
        ("t.me/joinchat/invite-token", "https://t.me/joinchat/invite-token"),
        ("{{target}}", "{{target}}"),
    ],
)
def test_join_chat_target(value, expected):
    assert JoinChatAction(chat=value).chat == expected


@pytest.mark.parametrize(
    "value",
    [
        True,
        10,
        -(2**63) - 1,
        "t.me/+",
        "t.me/group/10",
        "fake.test/+abc",
        {"chat": "@group_name"},
    ],
)
def test_join_chat_rejects_invalid_target(value):
    with pytest.raises(ValueError, match="加群目标"):
        JoinChatAction(chat=value)


class Runner(SignerActionsMixin):
    def __init__(self, path, response):
        self._account = "test"
        self.workdir = path
        self.app = SimpleNamespace(join_chat=AsyncMock(side_effect=[response]))
        self.context = SimpleNamespace()
        self.log = lambda *args, **kwargs: None


def make_flow(**params):
    chat = SignChatV3(
        chat_id=123,
        flow_graph={
            "entry_node_id": "join",
            "nodes": {
                "join": {
                    "action_type": "JOIN_CHAT",
                    "params": {"chat": "t.me/+invite-token", **params},
                    "next_node_id": "COMPLETE",
                    "on_failure_node_id": "COMPLETE",
                }
            },
        },
    )
    return chat, ExecutionGraph.compile(chat)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "status"),
    [
        (types.ChatJoinResultSuccess(chat=None), "JOINED"),
        (errors.UserAlreadyParticipant(), "JOINED"),
        (types.ChatJoinResultRequestSent(), "PENDING_APPROVAL"),
        (errors.InviteRequestSent(), "PENDING_APPROVAL"),
        (
            types.ChatJoinResultGuardBotApprovalRequired(
                bot=None, url="https://t.me/+invite-token", query_id=None
            ),
            "NEEDS_MANUAL",
        ),
        (errors.SessionPasswordNeeded(), "NEEDS_MANUAL"),
        (errors.BadRequest("CAPTCHA_REQUIRED"), "NEEDS_MANUAL"),
        (errors.UserBotRequired(), "NEEDS_MANUAL"),
        (errors.BadRequest("CHAT_JOIN_PASSWORD_REQUIRED"), "PENDING_APPROVAL"),
        (errors.InviteHashExpired(), "FAILED"),
    ],
)
async def test_join_chat_receipt_and_reporting(tmp_path, response, status):
    db = create_engine(f"sqlite:///{tmp_path / 'intents.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    intents = DbOperationIntentSink(factory)
    runner = Runner(tmp_path, response)
    chat, graph = make_flow(continue_on_error=True)
    ctx = ScopedFlowContext()
    checkpoints = DbCheckpointSink(factory)
    result = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ctx,
        TelegramNodeExecutor(runner, chat, graph),
        run_id="run",
        sink=checkpoints,
        intent_sink=intents,
    )
    assert result["status"] == ("success" if status == "JOINED" else "failed")
    assert ctx.step_outcomes["join"].details["join_status"] == status
    assert "invite-token" not in str(result)
    assert intents.list_for_run("run")[0].state == OperationAttemptState.CONFIRMED
    assert checkpoints.load_latest("run").node_results["join"]["join_status"] == status
    if status != "JOINED":
        recovered = await retry_pulseflow_from_failed_node(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            TelegramNodeExecutor(runner, chat, graph),
            run_id="run",
            sink=checkpoints,
            intent_sink=intents,
        )
        assert recovered["status"] == "failed"
        assert recovered["failure_code"] == f"join_chat_{status.lower()}"
    runner.app.join_chat.assert_awaited_once_with("https://t.me/+invite-token")


@pytest.mark.asyncio
async def test_join_chat_quota_is_atomic_and_isolated_by_account(tmp_path, monkeypatch):
    from tg_signer.core import join_chat as joins

    monkeypatch.setattr(joins, "MIN_JOIN_INTERVAL_SECONDS", 0)
    path = tmp_path / "quota.db"
    results = await asyncio.gather(
        *(asyncio.to_thread(joins._reserve_join, path, "user:1") for _ in range(8))
    )
    assert results.count(None) == joins.DAILY_JOIN_LIMIT
    assert all("每日" in result.message for result in results if result)
    assert joins._reserve_join(path, "user:2") is None

    runner = Runner(tmp_path, errors.UserAlreadyParticipant())
    for _ in range(joins.DAILY_JOIN_LIMIT):
        assert (
            joins._reserve_join(tmp_path / "join_chat_quota.db", "account:test") is None
        )
    chat, graph = make_flow()
    ctx = ScopedFlowContext()
    result = await PulseFlowEngine().run(graph, ctx, TelegramNodeExecutor(runner, chat))
    assert result["status"] == "failed"
    assert "每日" in result["error"]
    assert all(
        r.state == OperationAttemptState.NOT_STARTED for r in ctx.operation_receipts
    )
    runner.app.join_chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("unbound", [False, True])
async def test_join_chat_gateway_serializes_with_other_writes(
    tmp_path, monkeypatch, unbound
):
    from tg_signer.core.gateway import runtime as gateway
    from tg_signer.core.kurigram_compat import managed_rpc_active

    runner = Runner(tmp_path, None)

    class ConnectedClient:
        is_connected = True

    runner.app = ConnectedClient()
    runner._gateway_spec = gateway.AccountClientSpec(
        account_name=runner._account, workdir=tmp_path, in_memory=True
    )
    monkeypatch.setattr(gateway, "is_bindable_client", lambda client: True)
    runtime = gateway.get_gateway_runtime()
    binding = await runtime.ensure_binding(runner.app, runner._gateway_spec)
    if unbound:
        monkeypatch.setattr(runtime, "ensure_binding", AsyncMock(return_value=None))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def join(target):
        assert managed_rpc_active()
        assert runtime.rate_limiter.write_lock(runner._account).locked()
        entered.set()
        await release.wait()
        return types.ChatJoinResultSuccess(chat=None)

    runner.app.join_chat = AsyncMock(side_effect=join)
    chat, graph = make_flow()
    task = asyncio.create_task(
        PulseFlowEngine().run(
            graph, ScopedFlowContext(), TelegramNodeExecutor(runner, chat)
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 2)
        write = AsyncMock()
        write_task = asyncio.create_task(binding.execute_write(write))
        await asyncio.sleep(0)
        write.assert_not_called()
    finally:
        release.set()
        result = await task
    await write_task
    write.assert_awaited_once()
    assert result["status"] == "success"


@pytest.mark.asyncio
async def test_join_chat_flood_wait_isolates_accounts_and_limits_retries(
    tmp_path, monkeypatch
):
    from tg_signer.core import join_chat as joins
    from tg_signer.core.gateway.runtime import GatewayRuntime

    monotonic = 0
    sleeps = []

    async def sleep(seconds):
        nonlocal monotonic
        sleeps.append(seconds)
        monotonic += seconds

    from tg_signer.core.gateway.rate_limit import RateLimitManager

    limiter = RateLimitManager(clock=lambda: monotonic, sleep_fn=sleep)
    runtime = GatewayRuntime(rate_limiter=limiter)
    monkeypatch.setattr(joins, "get_gateway_runtime", lambda: runtime)
    monkeypatch.setattr(joins, "time", lambda: 200_000 + monotonic)
    monkeypatch.setattr(joins, "MIN_JOIN_INTERVAL_SECONDS", 0)
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "2")
    runner = Runner(tmp_path, None)
    runner.app.join_chat.side_effect = [errors.FloodWait(2), errors.FloodWait(90)]
    chat, graph = make_flow()

    async def run(current):
        return await PulseFlowEngine().run(
            graph, ScopedFlowContext(), TelegramNodeExecutor(current, chat, graph)
        )

    first = await run(runner)
    assert first["status"] == "failed"
    assert "90" in first["error"]
    assert sleeps == [2]
    assert limiter.remaining_cooldown(runner._account) == 90
    assert runner.app.join_chat.await_count == 2

    same = await run(runner)
    other = Runner(tmp_path, errors.UserAlreadyParticipant())
    other._account = "other"
    assert (await run(other))["status"] == "success"
    assert same["status"] == "failed"
    assert runner.app.join_chat.await_count == 2
    assert sleeps == [2]

    # 重建进程内限流器后，SQLite 冷却仍拦截此账号的下一次请求。
    runtime = GatewayRuntime()
    restarted = await run(runner)
    assert "90" in restarted["error"]
    assert runner.app.join_chat.await_count == 2


@pytest.mark.asyncio
async def test_join_chat_slowmode_wait_uses_shared_flood_backoff(tmp_path, monkeypatch):
    from tg_signer.core import join_chat as joins
    from tg_signer.core.gateway.rate_limit import RateLimitManager
    from tg_signer.core.gateway.runtime import GatewayRuntime

    monotonic = 0
    sleeps = []

    async def sleep(seconds):
        nonlocal monotonic
        sleeps.append(seconds)
        monotonic += seconds

    monkeypatch.setattr(joins, "MIN_JOIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(joins, "time", lambda: 300_000 + monotonic)
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "2")
    runtime = GatewayRuntime(
        rate_limiter=RateLimitManager(clock=lambda: monotonic, sleep_fn=sleep)
    )
    monkeypatch.setattr(joins, "get_gateway_runtime", lambda: runtime)
    runner = Runner(tmp_path, None)
    runner.app.join_chat.side_effect = [
        errors.SlowmodeWait(2),
        types.ChatJoinResultSuccess(chat=None),
    ]
    chat, graph = make_flow()

    result = await PulseFlowEngine().run(
        graph, ScopedFlowContext(), TelegramNodeExecutor(runner, chat, graph)
    )

    assert result["status"] == "success"
    assert sleeps == [2]
    assert runner.app.join_chat.await_count == 2


@pytest.mark.asyncio
async def test_join_chat_attempted_intent_prevents_resend(tmp_path, monkeypatch):
    from tg_signer.core.flow_checkpoint_adapter import assess_run_start_safety
    from tg_signer.core.flow_side_effects import UncertainSideEffectError

    db = create_engine(f"sqlite:///{tmp_path / 'intents.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    intents = DbOperationIntentSink(factory)
    checkpoints = DbCheckpointSink(factory)
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "4")
    runner = Runner(tmp_path, None)

    async def disconnected_after_send(_target):
        assert intents.list_for_run("crash")[0].state == OperationAttemptState.ATTEMPTED
        raise ConnectionError("t.me/+invite-token")

    runner.app.join_chat.side_effect = disconnected_after_send
    chat, graph = make_flow()
    result = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        TelegramNodeExecutor(runner, chat, graph),
        run_id="crash",
        sink=checkpoints,
        intent_sink=intents,
    )

    assert result["business_status"] == "unknown"
    assert "invite-token" not in str(result)
    assert intents.list_for_run("crash")[0].state == OperationAttemptState.UNKNOWN
    with pytest.raises(UncertainSideEffectError):
        assess_run_start_safety(
            "crash", intent_sink=intents, checkpoint_sink=checkpoints
        )
    runner.app.join_chat.assert_awaited_once()


@pytest.mark.asyncio
async def test_join_chat_kurigram_write_is_attempted_before_single_send(tmp_path):
    from pyrogram import Client, raw

    from tg_signer.core.operation_receipts import current_operation

    client = Client("join_test", api_id=1, api_hash="test", in_memory=True)
    client.is_connected = True

    async def send(**kwargs):
        assert current_operation.get().state == OperationAttemptState.ATTEMPTED
        assert isinstance(kwargs["query"], raw.functions.messages.ImportChatInvite)
        assert kwargs["retries"] == 1
        assert kwargs["sleep_threshold"] == 0
        raise errors.InviteRequestSent()

    client.session = SimpleNamespace(invoke=AsyncMock(side_effect=send))
    runner = Runner(tmp_path, None)
    runner.app = client
    chat, graph = make_flow()
    ctx = ScopedFlowContext()
    await PulseFlowEngine().run(graph, ctx, TelegramNodeExecutor(runner, chat, graph))
    assert ctx.step_outcomes["join"].details["join_status"] == "PENDING_APPROVAL"
    client.session.invoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow",
    [
        {"actions": [{"action": 10, "chat": "@group_name"}]},
        {
            "initial_step_id": "join",
            "steps": [
                {
                    "step_id": "join",
                    "action_type": "JOIN_CHAT",
                    "config": {"chat": "@group_name"},
                }
            ],
        },
    ],
)
async def test_join_chat_runner_reports_pending_without_retry(
    tmp_path, monkeypatch, workflow
):
    from tg_signer.core.signer_config import SignerConfigMixin
    from tg_signer.core.signer_matchers import SignerMatchersMixin
    from tg_signer.core.signer_runner import SignerRunnerMixin

    class TaskRunner(Runner, SignerRunnerMixin, SignerConfigMixin, SignerMatchersMixin):
        pass

    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "3")

    runner = TaskRunner(tmp_path, errors.InviteRequestSent())
    runner.context = runner.ensure_ctx()
    runner._resolve_chat_peer = AsyncMock(
        side_effect=AssertionError("premature peer resolution")
    )
    task = SimpleNamespace(chats=[SignChatV3(chat_id=-1001234567, **workflow)])

    targets = await runner._run_config_chats(task)

    assert runner.context.aggregate_status == "failed"
    assert targets[0]["failure_category"] == "join_chat_pending_approval"
    assert targets[0]["retry_safe"] is False
    runner._resolve_chat_peer.assert_not_called()
    runner.app.join_chat.assert_awaited_once_with("@group_name")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow",
    [
        {"actions": [{"action": 10, "chat": "@group_name"}]},
        {
            "initial_step_id": "join",
            "steps": [
                {
                    "step_id": "join",
                    "action_type": "JOIN_CHAT",
                    "config": {"chat": "@group_name"},
                }
            ],
        },
    ],
)
async def test_join_chat_rejects_classic_engine_override(tmp_path, workflow):
    from tg_signer.core.join_chat import JoinChatError
    from tg_signer.core.signer_config import SignerConfigMixin
    from tg_signer.core.signer_matchers import SignerMatchersMixin
    from tg_signer.core.signer_runner import SignerRunnerMixin

    class TaskRunner(Runner, SignerRunnerMixin, SignerConfigMixin, SignerMatchersMixin):
        pass

    runner = TaskRunner(tmp_path, None)
    runner.context = runner.ensure_ctx()
    chat = SignChatV3(chat_id=-1001234567, **workflow)

    with pytest.raises(JoinChatError) as caught:
        await runner._run_classic_chat(chat)

    assert caught.value.failure_code == "join_chat_failed"
    assert "PulseFlow" in str(caught.value)
    runner.app.join_chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_join_chat_node_timeout_after_attempt_never_retries(
    tmp_path, monkeypatch, durable
):
    from tg_signer.core.operation_receipts import current_operation

    monkeypatch.setattr("tg_signer.core.join_chat.MIN_JOIN_INTERVAL_SECONDS", 0)
    runner = Runner(tmp_path, None)

    async def no_response(_target):
        assert current_operation.get().state == OperationAttemptState.ATTEMPTED
        await asyncio.Event().wait()

    runner.app.join_chat.side_effect = no_response
    chat, graph = make_flow()
    node = graph.nodes["join"]
    node.timeout_seconds = 0.5
    node.retry_policy.max_attempts = 3
    node.retry_policy.backoff_seconds = 0
    ctx = ScopedFlowContext()
    executor = AsyncMock(wraps=TelegramNodeExecutor(runner, chat, graph).__call__)
    engine = PulseFlowEngine()
    if durable:
        db = create_engine(f"sqlite:///{tmp_path / 'timeout.db'}")
        Base.metadata.create_all(db)
        factory = sessionmaker(bind=db)
        intent_sink = DbOperationIntentSink(factory)
        result = await run_pulseflow_with_checkpoints(
            engine,
            graph,
            ctx,
            executor,
            run_id="timeout",
            sink=DbCheckpointSink(factory),
            intent_sink=intent_sink,
        )
        assert (
            intent_sink.list_for_run("timeout")[0].state
            == OperationAttemptState.UNKNOWN
        )
    else:
        result = await engine.run(graph, ctx, executor)

    executor.assert_awaited_once()
    runner.app.join_chat.assert_awaited_once()
    assert ctx.step_outcomes["join"].status.value == "timeout"
    assert result["status"] == "failed"
    assert result["business_status"] == "unknown"
    assert result["failure_code"] == "operation_unknown"
    assert result["non_retryable"] is True


@pytest.mark.asyncio
async def test_kurigram_session_debug_hides_join_requests(caplog, monkeypatch):
    import logging

    from pyrogram import raw
    from pyrogram.raw.core import Message
    from pyrogram.session import Session

    from tg_signer.core.kurigram_compat import install_all_kurigram_patches

    install_all_kurigram_patches()
    install_all_kurigram_patches()
    caplog.set_level(logging.DEBUG, logger=Session.__module__)
    loop = asyncio.get_running_loop()
    session = SimpleNamespace(
        msg_factory=SimpleNamespace(
            create=AsyncMock(side_effect=lambda body: Message(body, 1, 0, 0))
        ),
        client=SimpleNamespace(loop=loop),
        connection=SimpleNamespace(
            protocol=SimpleNamespace(crypto_executor=None), send=AsyncMock()
        ),
        salt=0,
        session_id=b"",
        auth_key=b"",
        auth_key_id=b"",
    )
    monkeypatch.setattr("pyrogram.session.session.mtproto.pack", lambda *_: b"packet")
    invite = raw.functions.messages.ImportChatInvite(hash="private-invite-test-secret")
    channel = raw.functions.channels.JoinChannel(
        channel=raw.types.InputChannel(channel_id=123, access_hash=987654321)
    )
    queries = [
        invite,
        raw.functions.InvokeWithoutUpdates(query=invite),
        raw.functions.InvokeWithTakeout(takeout_id=1, query=channel),
        raw.functions.updates.GetState(),
    ]
    for query in queries:
        await Session.send(session, query, wait_response=False)

    assert session.connection.send.await_count == len(queries)
    assert "private-invite-test-secret" not in caplog.text
    assert "987654321" not in caplog.text
    assert "ImportChatInvite" not in caplog.text
    assert "JoinChannel" not in caplog.text
    assert "updates.GetState" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["subflow", "parallel"])
@pytest.mark.parametrize(
    "state", [OperationAttemptState.ATTEMPTED, OperationAttemptState.UNKNOWN]
)
async def test_composite_join_unconfirmed_receipt_stops_parent(kind, state):
    from tg_signer.core.flow_models import NodeStatus, StepOutcome

    child = {
        "entry_node_id": "join",
        "nodes": {
            "join": {"action_type": "JOIN_CHAT", "params": {"chat": "@group_name"}}
        },
    }
    parent = (
        {"node_type": "subflow", "subflow_graph": child}
        if kind == "subflow"
        else {"node_type": "parallel", "mode": "all", "branches": [child]}
    )
    graph = ExecutionGraph.compile(
        {
            "entry_node_id": "parent",
            "nodes": {
                "parent": {
                    **parent,
                    "next_node_id": "COMPLETE",
                    "on_failure_node_id": "COMPLETE",
                },
            },
        }
    )
    ctx = ScopedFlowContext()

    async def executor(node, scope):
        receipt = scope.begin_operation("join:1", node.id, 1, "telegram")
        receipt.state = state
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    result = await PulseFlowEngine().run(graph, ctx, executor)
    assert result["status"] == "failed"
    assert result["business_status"] == "unknown"
    assert result["non_retryable"] is True
    assert ctx.step_outcomes["parent"].status == NodeStatus.FAILED
    assert len(result["operation_receipts"]) == 1
    assert result["operation_receipts"][0]["operation_id"].startswith("parent.")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "response", "expected_status"),
    [
        ("parallel", ConnectionError("RPC result lost"), "unknown"),
        ("parallel", errors.InviteRequestSent(), "PENDING_APPROVAL"),
        ("subflow", errors.InviteRequestSent(), "PENDING_APPROVAL"),
    ],
)
async def test_composite_join_durable_preserves_unknown_or_pending(
    tmp_path, monkeypatch, kind, response, expected_status
):
    from backend.infrastructure.persistence import UnitOfWork
    from backend.infrastructure.queue import ClaimedJob, TriggerSource
    from backend.services.durable_execution import DurableExecutionController
    from tg_signer.core.flow_durable import BusinessResult, ExecutionStatus
    from tg_signer.core.flow_durable_binding import (
        reset_durable_binding,
        set_durable_binding,
    )
    from tg_signer.core.signer_config import SignerConfigMixin
    from tg_signer.core.signer_matchers import SignerMatchersMixin
    from tg_signer.core.signer_runner import SignerRunnerMixin

    class TaskRunner(Runner, SignerRunnerMixin, SignerConfigMixin, SignerMatchersMixin):
        task_name = "daily"
        _skip_peer_warmup = True

    db = create_engine(f"sqlite:///{tmp_path / 'composite.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    job = ClaimedJob(
        job_id="job",
        run_id="composite",
        account_name="test",
        task_name="daily",
        trigger_source=TriggerSource.SCHEDULED,
        fencing_token=1,
        attempt=1,
        max_attempts=3,
        payload={},
    )
    ctrl = DurableExecutionController(job, session_factory=factory)
    assert ctrl.prepare() == "run"
    binding = ctrl.binding()
    runner = TaskRunner(tmp_path, response)
    runner.context = runner.ensure_ctx()
    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)
    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "3")
    child = {
        "entry_node_id": "join",
        "nodes": {
            "join": {"action_type": "JOIN_CHAT", "params": {"chat": "@group_name"}}
        },
    }
    other = {
        "entry_node_id": "join",
        "nodes": {"join": {"node_type": "delay", "delay_seconds": 0}},
    }
    parent = (
        {"node_type": "subflow", "subflow_graph": child}
        if kind == "subflow"
        else {"node_type": "parallel", "mode": "all", "branches": [child, other]}
    )
    chat = SignChatV3(
        chat_id=-1001234567,
        flow_graph={
            "entry_node_id": "parent",
            "nodes": {
                "parent": {
                    **parent,
                    "next_node_id": "COMPLETE",
                    "on_failure_node_id": "COMPLETE",
                },
            },
        },
    )

    token = set_durable_binding(binding)
    try:
        task = SimpleNamespace(chats=[chat])
        targets = await runner._run_config_chats(task)
        if expected_status == "PENDING_APPROVAL":
            recovered = await runner._run_config_chats(task)
            assert recovered[0]["failure_category"] == "join_chat_pending_approval"
    finally:
        reset_durable_binding(token)

    runner.app.join_chat.assert_awaited_once()
    scope = binding.scope_run_id(chat.chat_id, chat.message_thread_id)
    checkpoint = binding.checkpoint_sink.load_latest(scope)
    assert checkpoint.completed_node_ids == ["parent"]
    parent_result = checkpoint.node_results["parent"]
    assert parent_result["status"] == "failed"
    assert targets[0]["retry_safe"] is False
    if expected_status == "unknown":
        assert parent_result["business_status"] == "unknown"
        assert checkpoint.business_status == "unknown"
        assert targets[0]["business_status"] == "unknown"
        assert binding.intent_sink.list_uncertain_for_run(scope)[0].node_id == "parent"
        assert (
            ctrl.conclude({"success": False, "targets": targets})
            == BusinessResult.NEEDS_REVIEW
        )
        expected_execution = ExecutionStatus.UNCERTAIN
    else:
        assert parent_result["join_status"] == expected_status
        assert targets[0]["failure_category"] == "join_chat_pending_approval"
        assert (
            ctrl.conclude({"success": False, "targets": targets})
            == BusinessResult.FAILED
        )
        expected_execution = ExecutionStatus.FAILED

    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(job.run_id)
        assert row.execution_status == expected_execution.value
        assert row.failure_code == (
            "uncertain_side_effect"
            if expected_status == "unknown"
            else "join_chat_pending_approval"
        )


@pytest.mark.parametrize(
    "rpc_id", ["CHAT_JOIN_REQUEST_PENDING", "CHAT_JOIN_PASSWORD_REQUIRED"]
)
def test_join_chat_recognizes_kurigram_wrapped_approval_error(
    tmp_path, monkeypatch, rpc_id
):
    from pyrogram import raw

    from tg_signer.core.join_chat import JoinChatStatus, _classify_join_error

    # Kurigram writes unknown RPC codes into a diagnostics file in the CWD.
    monkeypatch.chdir(tmp_path)
    with pytest.raises(errors.BadRequest) as caught:
        errors.RPCError.raise_it(
            raw.types.RpcError(error_code=400, error_message=rpc_id),
            raw.functions.messages.ImportChatInvite,
        )

    assert caught.value.value == f"[400 {rpc_id}]"
    assert _classify_join_error(caught.value).status == JoinChatStatus.PENDING_APPROVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize(
    ("response", "status"),
    [
        (errors.InviteRequestSent(), "PENDING_APPROVAL"),
        (errors.UserBotRequired(), "NEEDS_MANUAL"),
    ],
)
async def test_parallel_join_blocked_result_survives_parent_timeout(
    tmp_path, monkeypatch, durable, response, status
):
    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node
    from tg_signer.core.flow_models import (
        ActionNode,
        NodeStatus,
        ParallelNode,
        StepOutcome,
    )

    monkeypatch.setattr("tg_signer.core.join_chat.MIN_JOIN_INTERVAL_SECONDS", 0)
    runner = Runner(tmp_path, None)
    runner.app.join_chat.side_effect = [response, response, response]
    chat, branch = make_flow()
    slow = ExecutionGraph(entry_node_id="slow", nodes={"slow": ActionNode(id="slow")})
    parent = ParallelNode(id="parent", branches=[branch, slow], timeout_seconds=0.5)
    parent.retry_policy.max_attempts = 3
    parent.retry_policy.backoff_seconds = 0
    graph = ExecutionGraph(entry_node_id=parent.id, nodes={parent.id: parent})
    ctx = ScopedFlowContext()
    engine = PulseFlowEngine()
    telegram = TelegramNodeExecutor(runner, chat, graph)
    ready = asyncio.Event()

    async def execute(node, scope):
        if node.id != "slow":
            return await telegram(node, scope)
        await ready.wait()
        await asyncio.Event().wait()
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    async def on_finish(node, *_args):
        if node.id == "join":
            ready.set()

    if durable:
        db = create_engine(f"sqlite:///{tmp_path / 'parallel-timeout.db'}")
        Base.metadata.create_all(db)
        factory = sessionmaker(bind=db)
        intents = DbOperationIntentSink(factory)
        checkpoints = DbCheckpointSink(factory)
        result = await run_pulseflow_with_checkpoints(
            engine,
            graph,
            ctx,
            execute,
            run_id="timeout",
            sink=checkpoints,
            intent_sink=intents,
            on_step_finish=on_finish,
        )
        confirmed = [
            intent
            for intent in intents.list_for_run("timeout")
            if intent.state == OperationAttemptState.CONFIRMED
        ]
        assert [intent.evidence.get("join_status") for intent in confirmed] == [status]
        checkpoint = checkpoints.load_latest("timeout")
        assert checkpoint.node_results["parent"]["join_status"] == status
        recovered = await retry_pulseflow_from_failed_node(
            engine,
            graph,
            ScopedFlowContext(),
            execute,
            run_id="timeout",
            sink=checkpoints,
            intent_sink=intents,
        )
        assert recovered["failure_code"] == f"join_chat_{status.lower()}"
    else:
        result = await engine.run(graph, ctx, execute, on_step_finish=on_finish)

    runner.app.join_chat.assert_awaited_once()
    assert result["status"] == "failed"
    assert result["failure_code"] == f"join_chat_{status.lower()}"
    assert result["non_retryable"] is True
    assert ctx.step_outcomes["parent"].status == NodeStatus.TIMEOUT


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_delay", [None, 0, 1])
async def test_private_invite_at_subflow_entry_precedes_chat_peer_resolution(
    tmp_path, monkeypatch, entry_delay
):
    from tg_signer.core.signer_config import SignerConfigMixin
    from tg_signer.core.signer_matchers import SignerMatchersMixin
    from tg_signer.core.signer_runner import SignerRunnerMixin

    class TaskRunner(Runner, SignerRunnerMixin, SignerConfigMixin, SignerMatchersMixin):
        pass

    monkeypatch.delenv("PULSEFLOW_ENGINE_OVERRIDE", raising=False)
    runner = TaskRunner(tmp_path, errors.InviteRequestSent())
    runner.context = runner.ensure_ctx()
    runner._resolve_chat_peer = AsyncMock(side_effect=errors.PeerIdInvalid())
    child, _ = make_flow()
    if entry_delay is not None:
        child.flow_graph["entry_node_id"] = "delay"
        child.flow_graph["nodes"]["delay"] = {
            "node_type": "delay",
            "seconds": entry_delay,
            "next_node_id": "join",
        }
    chat = SignChatV3(
        chat_id=-1001234567,
        flow_graph={
            "entry_node_id": "parent",
            "nodes": {
                "parent": {"node_type": "subflow", "subflow_graph": child.flow_graph}
            },
        },
    )
    await runner.preheat_chats([chat])
    targets = await runner._run_config_chats(SimpleNamespace(chats=[chat]))

    runner._resolve_chat_peer.assert_not_awaited()
    runner.app.join_chat.assert_awaited_once_with("https://t.me/+invite-token")
    assert targets[0]["failure_category"] == "join_chat_pending_approval"


@pytest.mark.asyncio
async def test_durable_approval_receipt_recovers_before_parent_checkpoint(tmp_path):
    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node

    db = create_engine(f"sqlite:///{tmp_path / 'approval-recovery.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    intents = DbOperationIntentSink(factory)
    checkpoints = DbCheckpointSink(factory)
    intents.record_planned(
        operation_id="op", run_id="run", node_id="parent", attempt=1, kind="telegram"
    )
    intents.mark_attempted("op")
    intents.mark_confirmed("op", evidence={"join_status": "PENDING_APPROVAL"})
    executor = AsyncMock()
    _, graph = make_flow()
    result = await retry_pulseflow_from_failed_node(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        executor,
        run_id="run",
        sink=checkpoints,
        intent_sink=intents,
    )
    assert result["failure_code"] == "join_chat_pending_approval"
    assert result["non_retryable"] is True
    assert (
        result["operation_receipts"][-1]["evidence"]["join_status"]
        == "PENDING_APPROVAL"
    )
    executor.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_numeric_join_without_resolvable_peer_needs_manual(tmp_path):
    from pyrogram import Client

    runner = Runner(tmp_path, None)
    client = Client("private_join", api_id=1, api_hash="test", in_memory=True)
    client.resolve_peer = AsyncMock(side_effect=errors.PeerIdInvalid())
    client.invoke = AsyncMock()
    runner.app = client
    chat, graph = make_flow(chat=-1001234567)
    ctx = ScopedFlowContext()

    result = await PulseFlowEngine().run(
        graph, ctx, TelegramNodeExecutor(runner, chat, graph)
    )

    client.resolve_peer.assert_awaited_once_with(-1001234567)
    client.invoke.assert_not_awaited()
    assert result["failure_code"] == "join_chat_needs_manual"
    assert all(
        r.state == OperationAttemptState.NOT_STARTED for r in ctx.operation_receipts
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_parallel_confirmed_join_is_not_replayed_after_parent_timeout(
    tmp_path, monkeypatch, durable
):
    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node
    from tg_signer.core.flow_models import ActionNode, NodeStatus, ParallelNode

    monkeypatch.setattr("tg_signer.core.join_chat.MIN_JOIN_INTERVAL_SECONDS", 0)
    runner = Runner(tmp_path, None)
    runner.app.join_chat.side_effect = [types.ChatJoinResultSuccess(chat=None)] * 3
    chat, branch = make_flow()
    slow = ExecutionGraph(entry_node_id="slow", nodes={"slow": ActionNode(id="slow")})
    parent = ParallelNode(
        id="parent",
        branches=[branch, slow],
        timeout_seconds=0.5,
        on_failure_node_id="COMPLETE",
    )
    parent.retry_policy.max_attempts = 3
    parent.retry_policy.backoff_seconds = 0
    graph = ExecutionGraph(entry_node_id=parent.id, nodes={parent.id: parent})
    ctx = ScopedFlowContext()
    telegram = TelegramNodeExecutor(runner, chat, graph)

    async def execute(node, scope):
        if node.id == "slow":
            await asyncio.Event().wait()
        return await telegram(node, scope)

    engine = PulseFlowEngine()
    if durable:
        db = create_engine(f"sqlite:///{tmp_path / 'joined-timeout.db'}")
        Base.metadata.create_all(db)
        factory = sessionmaker(bind=db)
        intents = DbOperationIntentSink(factory)
        checkpoints = DbCheckpointSink(factory)
        result = await run_pulseflow_with_checkpoints(
            engine,
            graph,
            ctx,
            execute,
            run_id="joined-timeout",
            sink=checkpoints,
            intent_sink=intents,
        )
        recovered = await retry_pulseflow_from_failed_node(
            engine,
            graph,
            ScopedFlowContext(),
            execute,
            run_id="joined-timeout",
            sink=checkpoints,
            intent_sink=intents,
        )
        assert recovered["failure_code"] == "join_chat_failed"
        assert recovered["non_retryable"] is True
    else:
        result = await engine.run(graph, ctx, execute)

    runner.app.join_chat.assert_awaited_once()
    assert result["status"] == "failed"
    assert result["non_retryable"] is True
    assert ctx.step_outcomes["parent"].status == NodeStatus.TIMEOUT
    assert any(
        receipt.state == OperationAttemptState.CONFIRMED
        and receipt.evidence.get("join_status") == "JOINED"
        for receipt in ctx.operation_receipts
    )


@pytest.mark.parametrize(
    ("rpc_id", "expected"),
    [
        ("CHAT_JOIN_REQUEST_PENDING", "PENDING_APPROVAL"),
        ("CHAT_JOIN_PASSWORD_REQUIRED", "PENDING_APPROVAL"),
        ("CAPTCHA_REQUIRED", "NEEDS_MANUAL"),
    ],
)
def test_join_rpc_classification_survives_unwritable_kurigram_diagnostics(
    tmp_path, monkeypatch, rpc_id, expected
):
    from pyrogram import raw

    from tg_signer.core.join_chat import _classify_join_error

    monkeypatch.chdir(tmp_path)
    (tmp_path / "unknown_errors.txt").mkdir()
    with pytest.raises(errors.RPCError) as caught:
        errors.RPCError.raise_it(
            raw.types.RpcError(error_code=400, error_message=rpc_id),
            raw.functions.messages.ImportChatInvite,
        )
    assert _classify_join_error(caught.value).status.value == expected


@pytest.mark.asyncio
async def test_manual_join_before_rpc_is_durable_and_recovers_without_checkpoint(
    tmp_path,
):
    from pyrogram import Client

    from tg_signer.core.flow_checkpoint_adapter import retry_pulseflow_from_failed_node

    db = create_engine(f"sqlite:///{tmp_path / 'manual-before-rpc.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    intents = DbOperationIntentSink(factory)
    runner = Runner(tmp_path, None)
    client = Client("private_join_durable", api_id=1, api_hash="test", in_memory=True)
    client.resolve_peer = AsyncMock(side_effect=errors.PeerIdInvalid())
    client.invoke = AsyncMock()
    runner.app = client
    chat, graph = make_flow(chat=-1001234567)
    executor = TelegramNodeExecutor(runner, chat, graph)
    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        executor,
        run_id="manual",
        sink=DbCheckpointSink(factory),
        intent_sink=intents,
    )

    (record,) = intents.list_for_run("manual")
    assert record.state == OperationAttemptState.NOT_STARTED
    assert record.evidence["join_status"] == "NEEDS_MANUAL"
    assert intents.list_uncertain_for_run("manual") == []
    # An independent empty checkpoint sink models a stop after saving the Intent evidence.
    from tg_signer.core.flow_checkpoint_adapter import InMemoryCheckpointSink

    result = await retry_pulseflow_from_failed_node(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        executor,
        run_id="manual",
        sink=InMemoryCheckpointSink(),
        intent_sink=intents,
    )
    assert result["failure_code"] == "join_chat_needs_manual"
    client.resolve_peer.assert_awaited_once()
    client.invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_join_peer_timeout_does_not_spend_quota_before_rpc(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from pyrogram import Client, raw

    monkeypatch.setenv("SIGN_TASK_FLOW_RETRY_ATTEMPTS", "3")
    monkeypatch.setattr("tg_signer.core.join_chat.MIN_JOIN_INTERVAL_SECONDS", 30)
    runner = Runner(tmp_path, None)
    client = Client("join_peer_retry", api_id=1, api_hash="test", in_memory=True)
    client.is_connected = True
    client.resolve_peer = AsyncMock(
        side_effect=[
            TimeoutError(),
            raw.types.InputPeerChannel(channel_id=123, access_hash=456),
        ]
    )
    client.session = SimpleNamespace(
        invoke=AsyncMock(side_effect=errors.UserAlreadyParticipant())
    )
    runner.app = client
    chat, graph = make_flow(chat="@group_name")
    ctx = ScopedFlowContext()

    result = await PulseFlowEngine().run(
        graph, ctx, TelegramNodeExecutor(runner, chat, graph)
    )

    assert result["status"] == "success"
    assert client.resolve_peer.await_count == 2
    client.session.invoke.assert_awaited_once()
    with closing(sqlite3.connect(tmp_path / "join_chat_quota.db")) as db:
        assert db.execute("SELECT attempts FROM join_quota").fetchone() == (1,)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_flow", [False, True])
async def test_reply_restart_does_not_send_confirmed_join_again(
    tmp_path, monkeypatch, restart_flow
):
    import time

    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
    from tg_signer.core.flow_models import (
        ActionNode,
        NodeStatus,
        StepOutcome,
        WaitEventNode,
    )

    monkeypatch.setattr("tg_signer.core.join_chat.MIN_JOIN_INTERVAL_SECONDS", 0)
    runner = Runner(tmp_path, errors.UserAlreadyParticipant())
    runner.app.join_chat.side_effect = [errors.UserAlreadyParticipant()] * 2
    chat, graph = make_flow()
    graph.nodes["join"].next_node_id = "send"
    graph.nodes["send"] = ActionNode(id="send", next_node_id="wait")
    graph.nodes["wait"] = WaitEventNode(
        id="wait",
        timeout_seconds=1,
        retry_interval=0.001,
        max_retries=1,
        retry_keywords=["繁忙"],
        action_node_id="send" if restart_flow else "join",
        metadata={
            "chat_id": chat.chat_id,
            **({"retry_entry_node_id": "join"} if restart_flow else {}),
        },
    )
    telegram = TelegramNodeExecutor(runner, chat, graph)
    bus = TelegramEventBus()
    send_count = 0

    async def execute(node, ctx):
        nonlocal send_count
        if node.id == "join":
            return await telegram(node, ctx)
        send_count += 1
        ctx.system["last_sent_message_id"] = send_count * 10

        async def publish_reply(index):
            await asyncio.sleep(0.01)
            await bus.publish(
                TelegramMessageEvent(
                    event_id=str(index),
                    chat_id=chat.chat_id,
                    message_thread_id=None,
                    message_id=index * 10 + 1,
                    sender_id=1,
                    event_type="NEW_MESSAGE",
                    text="繁忙" if index == 1 else "签到成功",
                    occurred_at=time.time(),
                )
            )

        asyncio.create_task(publish_reply(send_count))
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    result = await PulseFlowEngine(event_bus=bus).run(
        graph, ScopedFlowContext(), execute
    )

    runner.app.join_chat.assert_awaited_once()
    assert result["status"] == "failed"
    assert result["non_retryable"] is True
    assert send_count == 1


@pytest.mark.parametrize(
    "params",
    [
        {"daily_limit": 0},
        {"daily_limit": 6},
        {"daily_limit": 2.5},
        {"min_interval_seconds": 0},
        {"min_interval_seconds": 61},
        {"min_interval_seconds": True},
    ],
)
def test_join_chat_guardrails_cannot_relax_account_limits(params):
    with pytest.raises(ValueError):
        JoinChatAction(chat="@group_name", **params)


@pytest.mark.asyncio
async def test_join_chat_applies_configured_guardrails(tmp_path, monkeypatch):
    runner = Runner(tmp_path, None)
    runner.app.join_chat.side_effect = [errors.UserAlreadyParticipant()] * 3
    monkeypatch.setattr("tg_signer.core.join_chat.time", lambda: 100_000)
    chat, graph = make_flow(daily_limit=2, min_interval_seconds=10)

    async def run():
        return await PulseFlowEngine().run(
            graph, ScopedFlowContext(), TelegramNodeExecutor(runner, chat, graph)
        )

    assert (await run())["status"] == "success"
    monkeypatch.setattr("tg_signer.core.join_chat.time", lambda: 100_005)
    assert "过于频繁" in (await run())["error"]
    monkeypatch.setattr("tg_signer.core.join_chat.time", lambda: 100_010)
    assert (await run())["status"] == "success"
    monkeypatch.setattr("tg_signer.core.join_chat.time", lambda: 100_020)
    assert "每日 2 次" in (await run())["error"]
    assert runner.app.join_chat.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "source_field", "target", "resume", "expected"),
    [
        (
            "text",
            "prev.links",
            "https://t.me/+reply-invite",
            False,
            "https://t.me/+reply-invite",
        ),
        ("text", "prev.output", "t.me/public_group", False, "@public_group"),
        *[
            (
                "prose",
                "prev.links",
                text,
                False,
                normalize_join_chat_target(case["target"]) if case["target"] else None,
            )
            for text, case in REPLY_TEXT_CASES.items()
        ],
        (
            "button",
            "prev.links",
            "https://t.me/joinchat/button-invite",
            True,
            "https://t.me/joinchat/button-invite",
        ),
        (
            "button",
            "prev.buttons.1.url",
            "https://t.me/public_group",
            False,
            "@public_group",
        ),
        (
            "entity",
            "prev.links",
            "https://t.me/+hidden-invite",
            False,
            "https://t.me/+hidden-invite",
        ),
        ("button", None, "https://example.test/https://t.me/+fake", False, None),
        ("button", None, "https://t.me/+bad?extra=1", False, None),
        (
            "button",
            None,
            "https://t.me/+direct-invite",
            False,
            "https://t.me/+direct-invite",
        ),
        ("button", "prev.links", "https://t.me.evil.test/+fake", False, None),
        (
            "button",
            "prev.buttons.1.url",
            "https://example.test/https://t.me/+fake",
            False,
            None,
        ),
        ("button", "prev.buttons.9.url", "https://t.me/public_group", False, None),
        ("button", None, "{dict:join_target}", False, None),
        ("button", None, "{{ vars.fallback }}", False, None),
    ],
)
async def test_join_chat_uses_reply_links(
    tmp_path, caplog, monkeypatch, source, source_field, target, resume, expected
):
    from tg_signer.config import SendTextAction
    from tg_signer.core.flow_checkpoint_adapter import resume_pulseflow_from_checkpoint
    from tg_signer.core.flow_event_bus import TelegramEventBus
    from tg_signer.core.gateway.update_dispatcher import update_event_from_message
    from tg_signer.core.signer_runner import SignerRunnerMixin

    caplog.set_level("INFO")
    target_template = (
        "{{ vars.join_target }}" if source_field else "{{ prev.buttons[1].url }}"
    )
    nodes = {
        "send": {
            "action_type": "SEND_TEXT",
            "params": {"text": "/join"},
            "next_node_id": "reply",
        },
        "reply": {
            "node_type": "wait_event",
            "metadata": {"sender_id": 456},
            "success_patterns": [] if source == "prose" else ["请加入"],
            "next_node_id": "extract" if source_field else "join",
        },
        "join": {"action_type": "JOIN_CHAT", "params": {"chat": target_template}},
    }
    if source_field:
        nodes["extract"] = {
            "node_type": "extractor",
            "source_field": source_field,
            "regex": r"(?<!\S)((?:https?://)?t\.me/(?:\+[\w-]+|joinchat/[\w-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)(?!\S)"
            if source_field == "prev.output"
            else r"(?i)((?:https?://)?t\.me/(?:\+[\w-]+|joinchat/[\w-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)",
            "export_vars": {"1": "join_target"},
            "metadata": {"required": True},
            "next_node_id": "join",
        }
    chat = SignChatV3(
        chat_id=123,
        action_interval=0,
        flow_graph={"entry_node_id": "send", "nodes": nodes},
    )
    graph = ExecutionGraph.compile(chat)
    runner = Runner(tmp_path, types.ChatJoinResultSuccess(chat=None))
    runner.log = lambda msg, **kwargs: logging.getLogger(__name__).info(msg)
    bus = TelegramEventBus()
    runner._event_bus = bus
    runner.context.sign_chats = {123: [chat]}
    runner.context.chat_messages = {}
    resolver = Mock(return_value="@unexpected")
    monkeypatch.setattr("tg_signer.core.template._DATA_DICT_RESOLVER", resolver)

    async def send_text(chat_id, text, *_args, **_kwargs):
        assert (chat_id, text) == (123, "/join")
        markup = None
        if source == "button":
            markup = SimpleNamespace(
                inline_keyboard=[
                    [SimpleNamespace(text="上一步", callback_data="private-callback")],
                    [
                        SimpleNamespace(text="加入", url=target),
                        SimpleNamespace(text="网站", url="https://example.test/help"),
                    ],
                ]
            )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=123),
            from_user=SimpleNamespace(id=456),
            id=2,
            text=f"请加入 {target}" if source == "text" else "请加入",
            reply_markup=markup,
        )
        if source == "prose":
            message.text = target
        if source == "entity":
            message.text = None
            message.caption = "请加入"
            message.caption_entities = [SimpleNamespace(url=target)]
            await SignerRunnerMixin._on_message(runner, None, message)
            await SignerRunnerMixin._drain_event_publish_tasks(runner)
        else:
            await bus.publish(
                update_event_from_message("test", message).to_telegram_message_event()
            )
        return SimpleNamespace(id=1)

    async def wait_for(chat, action, **kwargs):
        if isinstance(action, SendTextAction):
            return await runner.app.send_message(chat.chat_id, action.text)
        return await SignerActionsMixin.wait_for(runner, chat, action, **kwargs)

    runner.app.send_message = AsyncMock(side_effect=send_text)
    runner.app.request_callback_answer = AsyncMock()
    runner.wait_for = wait_for
    db = create_engine(f"sqlite:///{tmp_path / 'reply.db'}")
    Base.metadata.create_all(db)
    factory = sessionmaker(bind=db)
    ctx = ScopedFlowContext(system={"chat_id": 123, "log": runner.log})
    ctx.set_var("fallback", "@unexpected")
    checkpoints = DbCheckpointSink(factory)
    intents = DbOperationIntentSink(factory)
    engine = PulseFlowEngine()

    async def on_step_finish(node, outcome, scope):
        if node.id == "reply" and resume:
            raise asyncio.CancelledError

    options = {"run_id": "reply-join", "sink": checkpoints, "intent_sink": intents}
    run = run_pulseflow_with_checkpoints(
        engine,
        graph,
        ctx,
        TelegramNodeExecutor(runner, chat, graph),
        event_bus=bus,
        on_step_finish=on_step_finish,
        **options,
    )
    if resume:
        with pytest.raises(asyncio.CancelledError):
            await run
        resumed_ctx = ScopedFlowContext(system={"chat_id": 123})
        result = await resume_pulseflow_from_checkpoint(
            engine,
            graph,
            resumed_ctx,
            TelegramNodeExecutor(runner, chat, graph),
            **options,
        )
        assert resumed_ctx.render("{{ steps.reply.buttons[1].url }}") == target
    else:
        result = await run

    runner.app.send_message.assert_awaited_once()
    runner.app.request_callback_answer.assert_not_called()
    resolver.assert_not_called()
    assert "private-callback" not in str(ctx.to_dict())
    if source == "prose":
        assert ctx.get("steps.reply.links") == REPLY_TEXT_CASES[target]["links"]
    if source == "button":
        assert ctx.get("steps.reply.buttons.1.url") == target
        assert ctx.get("steps.reply.buttons.1.text") == "加入"
        if not target.startswith("{dict:"):
            assert ctx.render("{{ steps.reply.buttons[1].url }}") == target
        reply_trace = next(row for row in result["trace"] if row["node_id"] == "reply")
        assert target not in str(reply_trace)
    if "invite" in target:
        assert target not in caplog.text
        assert target not in str(result["trace"])
    if expected is None:
        assert result["status"] == "failed"
        runner.app.join_chat.assert_not_called()
        if source_field is None:
            assert result["failure_code"] == "join_chat_failed"
    else:
        assert result["status"] == "success", result
        runner.app.join_chat.assert_awaited_once_with(expected)
        assert (
            checkpoints.load_latest("reply-join").node_results["join"]["join_status"]
            == "JOINED"
        )
    db.dispose()


@pytest.mark.asyncio
async def test_clicking_url_button_does_not_join_chat(tmp_path):
    runner = Runner(tmp_path, types.ChatJoinResultSuccess(chat=None))
    runner.request_callback_answer = AsyncMock()
    url = "https://t.me/+invite-only"
    message = SimpleNamespace(click=AsyncMock(return_value=url))

    await runner._click_inline_button(message, SimpleNamespace(text="加入", url=url))

    message.click.assert_awaited_once_with("加入")
    runner.request_callback_answer.assert_not_called()
    runner.app.join_chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "stopped_node", "stopped_status"),
    [
        ("success", "step_0", "success"),
        ("sibling_skip", "step_1", "skipped"),
        ("skip", "step_0_join_send", "skipped"),
        ("send_failure", "step_0_join_send", "failed"),
        ("wait_timeout", "step_0_join_reply", "timeout"),
        ("extract_failure", "step_0_join_extract", "failed"),
    ],
)
async def test_form_generated_join_graph_executes_followup_actions(
    tmp_path, monkeypatch, scenario, stopped_node, stopped_status
):
    from backend.services.sign_task_config_inspect import validate_chats_regex_safety
    from backend.services.sign_task_crud import _validate_chats_workflow
    from tg_signer.config import ACTION_MODEL_MAP, SendTextAction, SupportAction
    from tg_signer.core.context import chat_scope_key
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
    from tg_signer.core.signer_config import SignerConfigMixin

    fixture = FRONTEND_FLOW_FIXTURES / "automatic-join-flow.json"
    chat_data = {
        "chat_id": 123,
        "action_interval": 0,
        "flow_graph": json.loads(fixture.read_text(encoding="utf-8")),
    }
    if scenario == "extract_failure":
        # Pick a reply with no URL button, so the required extractor fails.
        nodes = chat_data["flow_graph"]["nodes"]
        nodes["step_0_join_reply"].pop("success_patterns")
        nodes["step_0_join_extract"]["source_field"] = "prev.buttons.0.url"
    validate_chats_regex_safety([chat_data])
    _validate_chats_workflow([chat_data])
    chat = SignChatV3(**chat_data)
    graph = ExecutionGraph.compile(chat)
    if scenario == "wait_timeout":
        graph.nodes["step_0_join_reply"].timeout_seconds = 0.01

    runner = Runner(tmp_path, types.ChatJoinResultSuccess(chat=None))
    runner.context.chat_messages = {}
    runner.send_dice = AsyncMock(return_value=True)
    runner._chat_state_snapshot = AsyncMock(return_value={})
    runner._maybe_stop_after_send = AsyncMock()
    runner._message_matches_chat_thread = Mock(return_value=True)
    runner._message_is_actionable_target = Mock(return_value=True)
    runner._message_has_terminal_success_text = Mock(return_value=False)
    runner._raise_if_daily_terminal_failure = Mock()
    runner._log_received_target_message = Mock()
    runner._resolve_action_delay = SignerConfigMixin._resolve_action_delay
    sample = Mock(return_value=2.25)
    monkeypatch.setattr("tg_signer.core.signer_config.random.uniform", sample)
    sleep = AsyncMock()
    monkeypatch.setattr("tg_signer.core.flow_adapter.asyncio.sleep", sleep)
    ai_handlers = {
        SupportAction.CHOOSE_OPTION_BY_IMAGE: "_choose_option_by_image",
        SupportAction.REPLY_BY_CALCULATION_PROBLEM: "_reply_by_calculation_problem",
        SupportAction.REPLY_BY_IMAGE_RECOGNITION: "_reply_by_image_recognition",
        SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM: "_click_button_by_calculation_problem",
    }
    for name in ai_handlers.values():
        setattr(runner, name, AsyncMock(return_value=True))
    bus = TelegramEventBus()
    sent = AsyncMock()

    async def wait_for(chat, action, **kwargs):
        if isinstance(action, SendTextAction):
            await sent(action.text)
            if scenario == "send_failure":
                return False
            if scenario != "wait_timeout":
                await bus.publish(
                    TelegramMessageEvent(
                        event_id="reply",
                        chat_id=chat.chat_id,
                        message_thread_id=None,
                        message_id=2,
                        sender_id=456,
                        event_type="NEW_MESSAGE",
                        text="点击 t.me/example_group；请先验证"
                        + (" DONE 42" if scenario == "sibling_skip" else ""),
                        occurred_at=time.time(),
                    )
                )
            return SimpleNamespace(id=1)
        if action.action in ai_handlers:
            message = SimpleNamespace(id=10 + action.action.value)
            runner.context.chat_messages[chat_scope_key(chat.chat_id)] = {
                message.id: message
            }
        return await SignerActionsMixin.wait_for(runner, chat, action, **kwargs)

    runner.wait_for = wait_for
    ctx = ScopedFlowContext()
    ctx.set_var("prompt", "读取测试消息")
    if scenario == "skip":
        ctx.last_output = "Bot says ALREADY JOINED"
    result = await PulseFlowEngine(event_bus=bus).run(
        graph, ctx, TelegramNodeExecutor(runner, chat, graph)
    )

    assert result["status"] == "success", result
    assert ctx.step_outcomes[stopped_node].status.value == stopped_status
    assert result["path"][-5:] == [f"step_{index}" for index in range(1, 6)]
    if scenario == "skip":
        assert "step_0_join_reply" not in result["path"]
        sent.assert_not_awaited()
        sample.assert_not_called()
    else:
        sent.assert_awaited_once_with("/join")
        sample.assert_called_once_with(1.0, 3.0)
        assert sleep.await_args_list[0].args == (2.25,)
    if scenario in {"success", "sibling_skip"}:
        runner.app.join_chat.assert_awaited_once_with("@example_group")
    else:
        runner.app.join_chat.assert_not_called()
    if scenario == "sibling_skip":
        runner.send_dice.assert_not_awaited()
        assert ctx.step_outcomes["step_2"].status.value == "skipped"
    else:
        runner.send_dice.assert_awaited_once_with(123, "🎲", None)
    for kind, name in ai_handlers.items():
        handler = getattr(runner, name)
        if scenario == "sibling_skip" and kind == SupportAction.CHOOSE_OPTION_BY_IMAGE:
            handler.assert_not_awaited()
            continue
        handler.assert_awaited_once()
        action = handler.await_args.args[0]
        assert isinstance(action, ACTION_MODEL_MAP[kind])
        assert action.ai_prompt == "读取测试消息"
