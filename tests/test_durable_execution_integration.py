"""Durable PulseFlow 接入持久执行队列 Worker 的集成测试。

以真实 SQLite（``Base.metadata.create_all``）+ PulseFlowEngine 为准，覆盖：

1. 持久运行生命周期：worker 消费 → flow_runs 落 SMECCED + 检查点 + 回执确认。
2. 开关与回退：
   - ``durable_execution_enabled=false`` 回退直接执行；
   - durable 初始化失败（prepare 抛错）自动回退直接执行。
3. UNCERTAIN 熔断：存在不确定回执时标记 UNCERTAIN，禁止调用执行器/禁止重发。
4. 崩溃安全：节点完成后崩溃 → 恢复跳过已完成节点、不重复外部副作用。
5. 回执合并：既有 TelegramNodeExecutor 双层回执时，DB Intent 正确收敛为 confirmed。

隔离纪律：全程使用临时目录与内存/真实本地 SQLite，不连接任何真实 Telegram。
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    DbCheckpointSink,
    DbOperationIntentSink,
    UnitOfWork,
)
from backend.infrastructure.queue import (
    ClaimedJob,
    ExecutionQueue,
    ExecutionWorker,
    TriggerRequest,
    TriggerSource,
)
from backend.services import execution_queue_runtime
from backend.services.durable_execution import (
    DurableExecutionController,
    DurableUnavailable,
)
from tg_signer.core.flow_checkpoint_adapter import (
    InMemoryCheckpointSink,
    NonRecoverableCheckpointError,
    resume_pulseflow_from_checkpoint,
    retry_pulseflow_from_failed_node,
    run_pulseflow_with_checkpoints,
)
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_durable import (
    BusinessResult,
    DurableCheckpoint,
    ExecutionStatus,
    build_execution_snapshot,
)
from tg_signer.core.flow_durable_binding import (
    DurableRunBinding,
    reset_durable_binding,
    set_durable_binding,
)
from tg_signer.core.flow_engine import PulseFlowEngine
from tg_signer.core.flow_models import (
    TERMINAL_COMPLETE_ID,
    TERMINAL_FAIL_ID,
    ActionNode,
    ExecutionGraph,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.flow_side_effects import InMemoryOperationIntentSink
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    mark_operation_attempted,
)


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'durable_integration.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    f = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    yield f
    engine.dispose()


def _job(run_id, *, force=False, account="acc1", task="daily", payload=None):
    merged_payload = {"force": force}
    if payload:
        merged_payload.update(payload)
    return ClaimedJob(
        job_id="job_x",
        run_id=run_id,
        account_name=account,
        task_name=task,
        trigger_source=TriggerSource.SCHEDULED,
        fencing_token=1,
        attempt=1,
        max_attempts=3,
        payload=merged_payload,
    )


def _fake_service(result=None):
    svc = MagicMock()
    svc.get_task.return_value = {"enabled": True}
    svc.run_task_with_logs = AsyncMock(return_value=result or {"success": True})
    return svc


def _patch_session_factory(monkeypatch, factory):
    monkeypatch.setattr(
        "backend.services.durable_execution.get_session_local", lambda: factory
    )
    monkeypatch.setattr(
        "backend.services.execution_queue_runtime.get_session_local", lambda: factory
    )


# ---------- 持久运行生命周期 ----------


@pytest.mark.asyncio
async def test_handle_claimed_job_durable_records_run_and_concludes(
    factory, monkeypatch
):
    """worker 消费默认走 durable：运行落 SUCCEEDED 并返回 CONFIRMED。"""
    _patch_session_factory(monkeypatch, factory)
    service = _fake_service({"success": True})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_lifecycle"))

    assert result == BusinessResult.CONFIRMED
    service.run_task_with_logs.assert_awaited_once()

    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id("run_lifecycle")
        assert row is not None
        assert row.execution_status == ExecutionStatus.SUCCEEDED.value
        assert row.business_status == BusinessResult.CONFIRMED.value


# ---------- 开关与回退 ----------


@pytest.mark.asyncio
async def test_handle_claimed_job_durable_disabled_falls_back(factory, monkeypatch):
    """durable 开关关闭时走旧直接执行，且不新建持久运行。"""
    _patch_session_factory(monkeypatch, factory)
    service = _fake_service({"success": True})
    monkeypatch.setattr(
        execution_queue_runtime, "get_durable_execution_enabled", lambda: False
    )
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_off"))

    assert result == BusinessResult.CONFIRMED
    service.run_task_with_logs.assert_awaited_once()
    with UnitOfWork(factory) as uow:
        assert uow.executions.get_by_run_id("run_off") is None


@pytest.mark.asyncio
async def test_handle_claimed_job_durable_init_failure_falls_back(factory, monkeypatch):
    """durable 初始化失败（prepare 抛 DurableUnavailable）时回退直接执行。"""
    _patch_session_factory(monkeypatch, factory)
    service = _fake_service({"success": True})
    monkeypatch.setattr(
        DurableExecutionController,
        "prepare",
        lambda self: (_ for _ in ()).throw(DurableUnavailable("no db")),
    )
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_fallback"))

    assert result == BusinessResult.CONFIRMED
    service.run_task_with_logs.assert_awaited_once()


# ---------- UNCERTAIN 熔断 ----------


@pytest.mark.asyncio
async def test_handle_claimed_job_uncertain_blocks_and_no_resend(factory, monkeypatch):
    """存在不确定回执时标记 UNCERTAIN，禁止调用执行器（禁止盲目重发）。"""
    _patch_session_factory(monkeypatch, factory)
    run_id = "run_unc"
    scope = f"{run_id}:chat:1"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.operation_intents.record_planned(
            operation_id=f"{scope}:n1:1",
            run_id=scope,
            node_id="n1",
            attempt=1,
            kind="telegram",
        )
        uow.operation_intents.mark_attempted(f"{scope}:n1:1")
        uow.commit()

    service = _fake_service({"success": True})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job(run_id))

    assert result == BusinessResult.NEEDS_REVIEW
    service.run_task_with_logs.assert_not_awaited()

    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row is not None
        assert row.execution_status == ExecutionStatus.UNCERTAIN.value
        assert row.business_status == BusinessResult.NEEDS_REVIEW.value


# ---------- 崩溃安全 / 恢复 ----------


def _three_node_graph():
    return ExecutionGraph(
        entry_node_id="n1",
        nodes={
            "n1": ActionNode(id="n1", next_node_id="n2"),
            "n2": ActionNode(id="n2", next_node_id="n3"),
            "n3": ActionNode(id="n3", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )


@pytest.mark.asyncio
async def test_checkpoint_resume_skips_completed_and_reuses_ops(factory):
    """节点 n1/n2 依次提交后、n2 提交钩子崩溃 → 恢复只继续 n3，已完成节点不重跑。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_resume:chat:1"
    executed_first: list[str] = []

    async def crashing_exec(node, ctx):
        executed_first.append(node.id)
        mark_operation_attempted()
        if node.id == "n1":
            ctx.set_var("marker", "ok")
        if node.id == "n2":
            ctx.last_output = "bot reply"
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    async def crash_after_commit(node, _outcome, _ctx):
        # n2 执行并提交检查点后、返回前崩溃（模拟外部操作已确认但节点未交接）。
        if node.id == "n2":
            raise asyncio.CancelledError("simulated crash after node commit")

    with pytest.raises(asyncio.CancelledError):
        await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            _three_node_graph(),
            ScopedFlowContext(),
            crashing_exec,
            run_id=scope,
            sink=sink,
            intent_sink=intent_sink,
            on_step_finish=crash_after_commit,
        )

    assert executed_first == ["n1", "n2"]
    with UnitOfWork(factory) as uow:
        cps = [c.current_node_id for c in uow.checkpoints.list_for_run(scope)]
        assert cps == ["n1", "n2"]
        intents = uow.operation_intents.list_for_run(scope)
        assert all(i.state == OperationAttemptState.CONFIRMED.value for i in intents)

    # n1/n2 已提交检查点：手工从检查点恢复时只能继续 n3，已完成节点不重跑。
    executed_second: list[str] = []
    recovered_vars: list[object] = []
    recovered_last: list[str] = []

    async def healthy_exec(node, ctx):
        executed_second.append(node.id)
        if node.id == "n3":
            recovered_vars.append(ctx.get_var("marker"))
            recovered_last.append(str(getattr(ctx, "last_output", "") or ""))
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await resume_pulseflow_from_checkpoint(
        PulseFlowEngine(),
        _three_node_graph(),
        ScopedFlowContext(),
        healthy_exec,
        run_id=scope,
        sink=sink,
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    # 人工恢复路径：已完成 n1/n2 不重复执行，只跑 n3。
    assert executed_second == ["n3"]
    assert recovered_vars == ["ok"]
    # 上一步输出随检查点恢复，模板 {prev.output}/{last_message} 不会拿到空值。
    assert recovered_last == ["bot reply"]

    with UnitOfWork(factory) as uow:
        cps = uow.checkpoints.list_for_run(scope)
        assert [c.current_node_id for c in cps] == ["n1", "n2", "n3"]
        assert cps[-1].completed_node_ids == ["n1", "n2", "n3"]


@pytest.mark.asyncio
async def test_resume_blocks_confirmed_operation_without_checkpoint(factory):
    """已确认外部操作但无检查点 → 恢复禁止，杜绝重复副作用。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_conf:chat:1"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.operation_intents.record_planned(
            operation_id=f"{scope}:n3:1",
            run_id=scope,
            node_id="n3",
            attempt=1,
            kind="telegram",
        )
        uow.operation_intents.mark_confirmed(f"{scope}:n3:1")
        uow.commit()

    async def never(node, ctx):
        raise AssertionError("must not re-run confirmed operation without checkpoint")

    with pytest.raises(Exception) as exc_info:
        await resume_pulseflow_from_checkpoint(
            PulseFlowEngine(),
            _three_node_graph(),
            ScopedFlowContext(),
            never,
            run_id=scope,
            sink=sink,
            intent_sink=intent_sink,
        )
    assert getattr(exc_info.value, "failure_code", "") in {
        "uncertain_side_effect",
        "operation_unknown",
    }


# ---------- 双层回执合并 ----------


@pytest.mark.asyncio
async def test_guard_reconciles_nested_receipts(factory):
    """兼容现有 executor 的自建回执：DB Intent 应汇聚为 confirmed 而非滞留 attempted。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_nested:chat:1"

    graph = ExecutionGraph(
        entry_node_id="s1",
        nodes={"s1": ActionNode(id="s1", next_node_id=TERMINAL_COMPLETE_ID)},
    )

    async def exec_with_nested_receipt(node, ctx):
        # 兼容旧 TelegramNodeExecutor 的双层回执：内层在 current_operation 内自建回执。
        inner = ctx.begin_operation("inner:1", node.id, 1, "telegram")
        mark_operation_attempted()  # 命中外层 intent（operation_attempted_hook）
        inner.state = OperationAttemptState.CONFIRMED
        ctx.mark_operation_confirmed("inner:1", {"node_id": node.id})
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        exec_with_nested_receipt,
        run_id=scope,
        sink=sink,
        intent_sink=intent_sink,
    )

    records = intent_sink.list_for_run(scope)
    assert records, "应至少在 DB 中记录外层 intent"
    wrapper_op = f"{scope}:s1:1"
    by_id = {r.operation_id: r for r in records}
    assert wrapper_op in by_id
    assert by_id[wrapper_op].state == OperationAttemptState.CONFIRMED
    # 且该节点检查点应为可恢复（无不确定回执）
    latest = sink.load_latest(scope)
    assert latest is not None and latest.recoverable is True


@pytest.mark.asyncio
async def test_inner_receipt_attempt_persists_outer_intent_before_crash(factory):
    """生产 executor 自建内层回执时，外层 Intent 仍须先落 ATTEMPTED。

    否则进程崩在发送途中（无异常回调）时 DB 看不到“已尝试”，恢复会重发。
    """
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_inner:chat:1"
    graph = ExecutionGraph(
        entry_node_id="s1",
        nodes={"s1": ActionNode(id="s1", next_node_id=TERMINAL_COMPLETE_ID)},
    )
    outer_op = f"{scope}:s1:1"
    observed_states: list[tuple[str, OperationAttemptState]] = []

    async def exec_with_inner_receipt(node, ctx):
        from tg_signer.core.operation_receipts import current_operation

        inner = ctx.begin_operation(f"{node.id}:1", node.id, 1, "telegram")
        token = current_operation.set(inner)
        try:
            mark_operation_attempted()
            observed_states.extend(
                (r.operation_id, r.state) for r in intent_sink.list_for_run(scope)
            )
            # 模拟发送途中进程被杀：没有机会走异常/取消收尾。
            raise asyncio.CancelledError("simulated hard crash while sending")
        finally:
            current_operation.reset(token)

    with pytest.raises(asyncio.CancelledError):
        await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            exec_with_inner_receipt,
            run_id=scope,
            sink=sink,
            intent_sink=intent_sink,
        )

    assert (outer_op, OperationAttemptState.ATTEMPTED) in observed_states
    with UnitOfWork(factory) as uow:
        rows = {
            r.operation_id: r.state for r in uow.operation_intents.list_for_run(scope)
        }
        # 取消收尾把已尝试的外层回执保留为不确定，恢复必须阻断重发。
        assert rows[outer_op] == OperationAttemptState.UNKNOWN.value


# ---------- worker + durable 端到端 ----------


async def _durable_worker_handler(job, factory) -> BusinessResult:
    ctrl = DurableExecutionController(job, session_factory=factory)
    decision = ctrl.prepare()
    assert decision == "run"
    binding = ctrl.binding()
    assert binding is not None
    token = set_durable_binding(binding)
    try:
        scope = binding.scope_run_id(1, None)
        graph = ExecutionGraph(
            entry_node_id="a",
            nodes={
                "a": ActionNode(id="a", next_node_id="b"),
                "b": ActionNode(id="b", next_node_id=TERMINAL_COMPLETE_ID),
            },
        )

        async def executor(node, ctx):
            mark_operation_attempted()
            return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

        res = await run_pulseflow_with_checkpoints(
            PulseFlowEngine(),
            graph,
            ScopedFlowContext(),
            executor,
            run_id=scope,
            sink=DbCheckpointSink(factory),
            intent_sink=DbOperationIntentSink(factory),
        )
        return ctrl.conclude({"success": res["status"] == "success"})
    finally:
        reset_durable_binding(token)


@pytest.mark.asyncio
async def test_worker_durable_end_to_end(factory):
    """真实 ExecutionWorker 消费一条带快照作业，落检查点与回执并 SUCCEEDED。"""
    run_id = "run_worker"
    snapshot = build_execution_snapshot(
        run_id=run_id,
        account_name="acc1",
        task_name="daily",
        config_revision="rev1",
        graph_definition={"entry": "sign_task", "task_name": "daily"},
    )
    queue = ExecutionQueue(factory, lease_ttl_seconds=30.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc1:daily:2026-12-09:default:rev1",
            snapshot=snapshot,
        )
    )
    assert admitted.run_id == run_id

    async def handler(job):
        return await _durable_worker_handler(job, factory)

    worker = ExecutionWorker(queue, handler, worker_id="w_dur")
    await worker.run_once()

    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row is not None
        assert row.execution_status == ExecutionStatus.SUCCEEDED.value
        scope = f"{run_id}:chat:1"
        cps = uow.checkpoints.list_for_run(scope)
        assert len(cps) >= 2
        intents = uow.operation_intents.list_for_run(scope)
        assert len(intents) >= 2
        assert all(i.state == OperationAttemptState.CONFIRMED.value for i in intents)


@pytest.mark.asyncio
async def test_worker_requeues_durable_job_when_service_draining(factory, monkeypatch):
    """durable 路径遇到停机竞态必须放回队列，不能标记永久失败。

    停机排水窗口内 Worker 仍可能领到作业；``run_task_with_logs`` 以 RuntimeError
    拒绝时，durable 路径必须和 legacy 一样抛 ``JobDeferredError``，让 Worker 以
    retryable 失败重新排队，运行状态停在 RETRYING，下次启动按检查点续跑。
    """
    _patch_session_factory(monkeypatch, factory)
    run_id = "run_drain"
    snapshot = build_execution_snapshot(
        run_id=run_id,
        account_name="acc1",
        task_name="daily",
        config_revision="rev1",
        graph_definition={"entry": "sign_task", "task_name": "daily"},
    )
    queue = ExecutionQueue(factory, lease_ttl_seconds=30.0)
    admitted = queue.admit(
        TriggerRequest(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="sched:acc1:daily:2026-12-10:default:rev1",
            snapshot=snapshot,
        )
    )
    service = _fake_service()
    service.run_task_with_logs = AsyncMock(
        side_effect=RuntimeError("签到任务服务正在停机，暂不接受新任务")
    )
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        worker = ExecutionWorker(
            queue,
            execution_queue_runtime.handle_claimed_job,
            worker_id="w_drain",
        )
        assert await worker.run_once() is True

    with UnitOfWork(factory) as uow:
        row = uow.queue.get_by_job_id(admitted.job_id)
        assert row is not None
        assert row.status == "queued"
        assert row.attempt == 1
        run_row = uow.executions.get_by_run_id(run_id)
        assert run_row is not None
        assert run_row.execution_status == ExecutionStatus.RETRYING.value


# ---------- runtime settings ----------


def test_durable_execution_setting_default_and_env(monkeypatch):
    from backend.services import runtime_settings

    monkeypatch.delenv("APP_DURABLE_EXECUTION_ENABLED", raising=False)
    assert runtime_settings.get_durable_execution_enabled() is True
    monkeypatch.setenv("APP_DURABLE_EXECUTION_ENABLED", "0")
    assert runtime_settings.get_durable_execution_enabled() is False
    monkeypatch.setenv("APP_DURABLE_EXECUTION_ENABLED", "true")
    assert runtime_settings.get_durable_execution_enabled() is True


# ---------- 生命周期状态分支与绑定工具 ----------


def test_scope_run_id_hashing_and_uncertain_dedup():
    """超长作用域键稳定哈希、note_uncertain 去重。"""
    b = DurableRunBinding(
        run_id="run_" + "x" * 40,
        account_name="a",
        task_name="t",
        checkpoint_sink=InMemoryCheckpointSink(),
        intent_sink=InMemoryOperationIntentSink(),
    )
    long_scope = b.scope_run_id(1234567890, 9988776655)
    assert len(long_scope) <= 64
    assert long_scope == b.scope_run_id(1234567890, 9988776655)
    short_scope = b.scope_run_id(5, None)
    assert short_scope.startswith("run_" + "x" * 40)
    assert short_scope.endswith(":chat:5")

    b.note_uncertain(["op1", "op1", "op2"])
    assert b.uncertain_operation_ids == ["op1", "op2"]


@pytest.mark.asyncio
async def test_handle_claimed_job_terminal_skips_execution(factory, monkeypatch):
    """已终态运行的作业被重领时直接返回，绝不重放。"""
    _patch_session_factory(monkeypatch, factory)
    run_id = "run_done"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=run_id,
                account_name="acc1",
                task_name="daily",
                config_revision="r1",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.SUCCEEDED,
            business_status=BusinessResult.CONFIRMED,
        )
        uow.commit()

    service = _fake_service()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job(run_id))
    assert result == BusinessResult.ALREADY_DONE
    service.run_task_with_logs.assert_not_awaited()


@pytest.mark.asyncio
async def test_conclude_status_branches(factory, monkeypatch):
    """skipped / plain-failed / timed_out 的正确落库分支。"""
    _patch_session_factory(monkeypatch, factory)

    # skipped -> SUCCEEDED / already_done
    service = _fake_service({"success": True, "skipped": True})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_skip"))
    assert result == BusinessResult.ALREADY_DONE
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id("run_skip")
        assert row.execution_status == ExecutionStatus.SUCCEEDED.value
        assert row.business_status == BusinessResult.ALREADY_DONE.value

    # 普通失败 -> FAILED
    service = _fake_service({"success": False, "error": "boom"})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_fail"))
    assert result == BusinessResult.FAILED
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id("run_fail")
        assert row.execution_status == ExecutionStatus.FAILED.value

    # 超时 -> TIMED_OUT
    service = _fake_service({"success": False, "timed_out": True, "error": "timeout"})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job("run_tmo"))
    assert result == BusinessResult.FAILED
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id("run_tmo")
        assert row.execution_status == ExecutionStatus.TIMED_OUT.value


@pytest.mark.asyncio
async def test_handle_claimed_job_recovers_running_lease(factory, monkeypatch):
    """崩溃重领：已 RUNNING 的行先经 RECOVERING 再回 RUNNING，不重复外部副作用。"""
    _patch_session_factory(monkeypatch, factory)
    run_id = "run_reclaim"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=run_id,
                account_name="acc1",
                task_name="daily",
                config_revision="r1",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.RUNNING,
        )
        uow.commit()

    service = _fake_service({"success": True})
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job(run_id))
    assert result == BusinessResult.CONFIRMED
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row.execution_status == ExecutionStatus.SUCCEEDED.value
        # RUNNING 行重领时原样续跑（不重复推进状态机），随后 RUNNING -> SUCCEEDED。
        assert row.state_version >= 2


@pytest.mark.asyncio
async def test_missing_task_cancels_durable_run(factory, monkeypatch):
    """任务不存在/停用：标记持久运行为 CANCELLED 并返回 ALREADY_DONE。"""
    _patch_session_factory(monkeypatch, factory)
    run_id = "run_absent"
    # 调度入队都带快照，运行行已在入队时建立；任务在消费前被停用/删除。
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=run_id,
                account_name="acc1",
                task_name="daily",
                config_revision="r1",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.QUEUED,
        )
        uow.commit()

    service = MagicMock()
    service.get_task.return_value = None
    service.run_task_with_logs = AsyncMock()
    with patch(
        "backend.services.sign_tasks.get_sign_task_service", return_value=service
    ):
        result = await execution_queue_runtime.handle_claimed_job(_job(run_id))
    assert result == BusinessResult.ALREADY_DONE
    service.run_task_with_logs.assert_not_awaited()
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row is not None
        assert row.execution_status == ExecutionStatus.CANCELLED.value


def test_prepare_requires_run_id_and_conclude_on_exception(factory):
    """无 run_id 抛 DurableUnavailable；异常且不确定时收尾为 NEEDS_REVIEW。"""
    no_run = _job(run_id="")
    with pytest.raises(DurableUnavailable):
        DurableExecutionController(no_run, session_factory=factory).prepare()

    run_id = "run_cex"
    controller = DurableExecutionController(
        _job(run_id=run_id), session_factory=factory
    )
    controller.prepare()
    assert controller.conclude_on_exception(RuntimeError("boom")) is None

    # 注入一个不确定回执后，异常收尾必须锁定 UNCERTAIN，禁止重发。
    controller2 = DurableExecutionController(
        _job(run_id="run_cex2"), session_factory=factory
    )
    controller2.prepare()
    scope = f"{controller2.run_id}:chat:1"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.operation_intents.record_planned(
            operation_id=f"{scope}:n:1", run_id=scope, node_id="n", attempt=1
        )
        uow.operation_intents.mark_attempted(f"{scope}:n:1")
        uow.commit()
    assert controller2.conclude_on_exception(RuntimeError("after uncertain")) == (
        BusinessResult.NEEDS_REVIEW
    )


# ---------- 状态机中间态与终端收尾补充 ----------


def test_transition_uses_recovering_intermediary(factory):
    """非 RUNNING 终态（PAUSED->SUCCEEDED）先落 RECOVERING 中间态。"""
    run_id = "run_paused"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=run_id,
                account_name="acc1",
                task_name="daily",
                config_revision="r1",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.PAUSED,
        )
        uow.commit()

    ctrl = DurableExecutionController(_job(run_id), session_factory=factory)
    assert ctrl._transition(ExecutionStatus.SUCCEEDED) is True
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row.execution_status == ExecutionStatus.SUCCEEDED.value
        assert row.state_version >= 3  # PAUSED -> RECOVERING -> SUCCEEDED


def test_prepare_terminal_uncertain_is_review(factory):
    """已处于 UNCERTAIN 终态的运运行重领时判定为人工复核，不重放。"""
    run_id = "run_terminal_uncertain"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=run_id,
                account_name="acc1",
                task_name="daily",
                config_revision="r1",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.UNCERTAIN,
            business_status=BusinessResult.NEEDS_REVIEW,
        )
        uow.commit()
    ctrl = DurableExecutionController(_job(run_id), session_factory=factory)
    assert ctrl.prepare() == "terminal"
    assert ctrl.is_uncertain() is True


def test_conclude_uses_binding_uncertain_list(factory):
    """binding 已记录不确定回执时，conclude 落 UNCERTAIN 并返回 NEEDS_REVIEW。"""
    run_id = "run_binding_uncertain"
    ctrl = DurableExecutionController(_job(run_id), session_factory=factory)
    assert ctrl.prepare() == "run"
    ctrl.binding().note_uncertain(["op_x"])
    assert ctrl.conclude({"success": True}) == BusinessResult.NEEDS_REVIEW
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row.execution_status == ExecutionStatus.UNCERTAIN.value
        assert row.business_status == BusinessResult.NEEDS_REVIEW.value


def test_conclude_on_cancelled_releases_binding(factory):
    ctrl = DurableExecutionController(_job("run_cancel_bind"), session_factory=factory)
    ctrl.prepare()
    assert ctrl.binding() is not None
    ctrl.conclude_on_cancelled()
    assert ctrl.binding() is None


# ---------- signer_runner 持久钩子 ----------


class _FakeChat:
    def __init__(self, chat_id: int, thread_id=None) -> None:
        self.chat_id = chat_id
        self.message_thread_id = thread_id


def _binding(factory, run_id="run_hook"):
    return DurableRunBinding(
        run_id=run_id,
        account_name="acc1",
        task_name="daily",
        checkpoint_sink=DbCheckpointSink(factory),
        intent_sink=DbOperationIntentSink(factory),
    )


@pytest.mark.asyncio
async def test_signer_durable_hook_resumes_only_remaining_nodes(factory):
    """signer 持久钩子：崩溃后重跑同一聊天，只执行剩余节点，不重复外部副作用。"""
    from tg_signer.core.signer_runner import SignerRunnerMixin

    binding = _binding(factory, "run_hook")
    graph = _three_node_graph()
    chat = _FakeChat(101)
    external_calls: list[str] = []

    async def executor(node, ctx):
        external_calls.append(node.id)
        mark_operation_attempted()
        if node.id == "n1":
            ctx.set_var("marker", "kept")
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)

    # 第一次运行：n2 提交检查点后崩溃。
    async def crash_hook(node, _outcome, _ctx):
        if node.id == "n2":
            raise asyncio.CancelledError("crash after commit")

    original = run_pulseflow_with_checkpoints

    async def run_with_crash(*args, **kwargs):
        kwargs["on_step_finish"] = crash_hook
        return await original(*args, **kwargs)

    with patch(
        "tg_signer.core.flow_checkpoint_adapter.run_pulseflow_with_checkpoints",
        side_effect=run_with_crash,
    ):
        # signer 钩子内部按需 import，打桩模块级符号即可生效。
        with pytest.raises(asyncio.CancelledError):
            await _call_hook(signer, binding, graph, chat, executor, factory)
    assert external_calls == ["n1", "n2"]
    scope = binding.scope_run_id(101, None)
    with UnitOfWork(factory) as uow:
        intents = uow.operation_intents.list_for_run(scope)
        assert all(i.state == OperationAttemptState.CONFIRMED.value for i in intents)

    external_calls.clear()
    res = await _call_hook(signer, binding, graph, chat, executor, factory)
    assert res["status"] == "success"
    assert external_calls == ["n3"]  # 已完成 n1/n2 不重跑
    assert binding.uncertain_operation_ids == []


async def _call_hook(signer, binding, graph, chat, executor, factory):
    """以真实 PulseFlowEngine 调用 signer 的持久执行钩子。"""
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine

    return await signer._run_durable_pulseflow(
        binding,
        PulseFlowEngine(),
        chat,
        graph,
        ScopedFlowContext(),
        executor,
        None,
    )


@pytest.mark.asyncio
async def test_signer_durable_hook_blocks_on_uncertain_receipt(factory):
    """已尝试但未确认回执：钩子抛 UNCERTAIN，禁止重发并记录到 binding。"""
    from tg_signer.core.flow_side_effects import UncertainSideEffectError
    from tg_signer.core.signer_runner import SignerRunnerMixin

    binding = _binding(factory, "run_hook_unc")
    scope = binding.scope_run_id(7, None)
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.operation_intents.record_planned(
            operation_id=f"{scope}:n1:1", run_id=scope, node_id="n1", attempt=1
        )
        uow.operation_intents.mark_attempted(f"{scope}:n1:1")
        uow.commit()

    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)
    executed: list[str] = []

    async def executor(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    with pytest.raises(UncertainSideEffectError):
        await _call_hook(
            signer, binding, _three_node_graph(), _FakeChat(7), executor, factory
        )
    assert executed == []
    assert binding.uncertain_operation_ids == [f"{scope}:n1:1"]


@pytest.mark.asyncio
async def test_signer_durable_hook_terminal_checkpoint_is_success(factory):
    """终态检查点（已完成全部节点）在身份一致时直接成功，不重放任何节点。"""
    from tg_signer.core.flow_durable import DurableCheckpoint, graph_hash
    from tg_signer.core.signer_runner import SignerRunnerMixin

    binding = _binding(factory, "run_hook_done")
    scope = binding.scope_run_id(9, None)
    graph = _three_node_graph()
    binding.checkpoint_sink.save(
        DurableCheckpoint(
            run_id=scope,
            step_index=3,
            current_node_id="n3",
            next_node_id=TERMINAL_COMPLETE_ID,
            completed_node_ids=["n1", "n2", "n3"],
            graph_hash=graph_hash(graph),
            recoverable=True,
            business_status="confirmed",
            last_output="done",
        )
    )
    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)
    executed: list[str] = []

    async def executor(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await _call_hook(signer, binding, graph, _FakeChat(9), executor, factory)
    assert res["status"] == "success"
    # 业务状态沿用检查点中已确认的等待节点结果，而不是一律 not_evaluated。
    assert res["business_status"] == "confirmed"
    assert executed == []


# ---------- 流级重试：失败节点定点重跑 ----------


@pytest.mark.asyncio
async def test_retry_failed_node_keeps_flow_retry_semantics(factory):
    """无外部副作用的失败节点可定点重跑，已完成节点不重放。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_retry:chat:1"
    executed_first: list[str] = []

    async def failing_exec(node, ctx):
        executed_first.append(node.id)
        if node.id == "n1":
            mark_operation_attempted()
            return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)
        if node.id == "n2":
            return StepOutcome(
                node_id=node.id, status=NodeStatus.FAILED, output_text="boom"
            )
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    first = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        _three_node_graph(),
        ScopedFlowContext(),
        failing_exec,
        run_id=scope,
        sink=sink,
        intent_sink=intent_sink,
    )
    assert first["status"] == "failed"
    latest = sink.load_latest(scope)
    assert latest is not None
    assert latest.current_node_id == "n2"
    assert latest.next_node_id == TERMINAL_FAIL_ID
    assert latest.recoverable is True

    executed_retry: list[str] = []

    async def healthy_exec(node, ctx):
        executed_retry.append(node.id)
        if node.id == "n2":
            mark_operation_attempted()
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    second = await retry_pulseflow_from_failed_node(
        PulseFlowEngine(),
        _three_node_graph(),
        ScopedFlowContext(),
        healthy_exec,
        run_id=scope,
        sink=sink,
        intent_sink=intent_sink,
    )
    assert second["status"] == "success"
    assert executed_retry == ["n2", "n3"]  # n1 已提交，不重放
    final = sink.load_latest(scope)
    assert final is not None
    assert final.next_node_id == TERMINAL_COMPLETE_ID
    assert final.completed_node_ids == ["n1", "n2", "n3"]


@pytest.mark.asyncio
async def test_retry_failed_node_blocks_when_side_effect_attempted(factory):
    """失败节点已尝试外部操作时禁止定点重跑，交由 UNCERTAIN 人工处理。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)
    scope = "run_retry_block:chat:1"

    async def failing_exec(node, ctx):
        if node.id == "n1":
            return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)
        if node.id == "n2":
            mark_operation_attempted()
            return StepOutcome(
                node_id=node.id, status=NodeStatus.FAILED, output_text="boom"
            )
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        _three_node_graph(),
        ScopedFlowContext(),
        failing_exec,
        run_id=scope,
        sink=sink,
        intent_sink=intent_sink,
    )

    executed_retry: list[str] = []

    async def never(node, ctx):
        executed_retry.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    with pytest.raises(Exception) as exc_info:
        await retry_pulseflow_from_failed_node(
            PulseFlowEngine(),
            _three_node_graph(),
            ScopedFlowContext(),
            never,
            run_id=scope,
            sink=sink,
            intent_sink=intent_sink,
        )
    assert getattr(exc_info.value, "failure_code", "") in {
        "uncertain_side_effect",
        "operation_unknown",
    }
    assert executed_retry == []


@pytest.mark.asyncio
async def test_signer_durable_hook_retries_failed_node(factory):
    """signer 持久钩子遇到无副作用失败检查点且身份一致时会定点重试失败节点。"""
    from tg_signer.core.flow_durable import DurableCheckpoint, graph_hash
    from tg_signer.core.signer_runner import SignerRunnerMixin

    binding = _binding(factory, "run_hook_retry")
    scope = binding.scope_run_id(11, None)
    graph = _three_node_graph()
    binding.checkpoint_sink.save(
        DurableCheckpoint(
            run_id=scope,
            step_index=2,
            current_node_id="n2",
            next_node_id=TERMINAL_FAIL_ID,
            completed_node_ids=["n1"],
            node_results={
                "n1": {"status": "success"},
                "n2": {"status": "failed", "error": "button not found"},
            },
            graph_hash=graph_hash(graph),
            recoverable=True,
        )
    )
    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)
    executed: list[str] = []

    async def executor(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await _call_hook(signer, binding, graph, _FakeChat(11), executor, factory)
    assert res["status"] == "success"
    assert executed == ["n2", "n3"]


@pytest.mark.asyncio
async def test_retry_helper_edges(factory):
    """重试辅助的边界：无检查点、不可恢复、非失败终态走普通恢复。"""
    sink = DbCheckpointSink(factory)
    intent_sink = DbOperationIntentSink(factory)

    async def never(node, ctx):
        raise AssertionError("must not execute")

    with pytest.raises(NonRecoverableCheckpointError, match="No checkpoint found"):
        await retry_pulseflow_from_failed_node(
            PulseFlowEngine(),
            _three_node_graph(),
            ScopedFlowContext(),
            never,
            run_id="run_retry_missing:chat:1",
            sink=sink,
            intent_sink=intent_sink,
        )

    nonrec = "run_retry_nonrec:chat:1"
    sink.save(
        DurableCheckpoint(
            run_id=nonrec,
            step_index=1,
            current_node_id="n1",
            next_node_id=TERMINAL_FAIL_ID,
            recoverable=False,
            non_recoverable_reason="action_side_effect_uncertain",
        )
    )
    with pytest.raises(NonRecoverableCheckpointError, match="non-recoverable"):
        await retry_pulseflow_from_failed_node(
            PulseFlowEngine(),
            _three_node_graph(),
            ScopedFlowContext(),
            never,
            run_id=nonrec,
            sink=sink,
            intent_sink=intent_sink,
        )

    # 非失败终态（next_node_id=n2）走普通恢复：从 n2 继续，不重放 n1。
    normal = "run_retry_normal:chat:1"
    sink.save(
        DurableCheckpoint(
            run_id=normal,
            step_index=1,
            current_node_id="n1",
            next_node_id="n2",
            completed_node_ids=["n1"],
            recoverable=True,
        )
    )
    executed: list[str] = []

    async def ok_exec(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    res = await retry_pulseflow_from_failed_node(
        PulseFlowEngine(),
        _three_node_graph(),
        ScopedFlowContext(),
        ok_exec,
        run_id=normal,
        sink=sink,
        intent_sink=intent_sink,
    )
    assert res["status"] == "success"
    assert executed == ["n2", "n3"]


@pytest.mark.asyncio
async def test_parallel_child_intents_share_top_checkpoint_without_id_collision(
    factory,
):
    from tg_signer.core.flow_models import ParallelNode

    child = ExecutionGraph(
        entry_node_id="action", nodes={"action": ActionNode(id="action")}
    )
    graph = ExecutionGraph(
        entry_node_id="parent",
        nodes={
            "parent": ParallelNode(id="parent", branches=[child, child]),
        },
    )
    ctrl = DurableExecutionController(_job("parallel_unique"), session_factory=factory)
    assert ctrl.prepare() == "run"
    binding = ctrl.binding()
    scope_id = binding.scope_run_id(7, None)

    async def executor(node, ctx):
        mark_operation_attempted()
        await asyncio.sleep(0)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    result = await run_pulseflow_with_checkpoints(
        PulseFlowEngine(),
        graph,
        ScopedFlowContext(),
        executor,
        run_id=scope_id,
        sink=binding.checkpoint_sink,
        intent_sink=binding.intent_sink,
    )

    assert result["status"] == "success"
    intents = binding.intent_sink.list_for_run(scope_id)
    assert len({intent.operation_id for intent in intents}) == 2
    assert all(
        intent.node_id == "parent" and intent.state == OperationAttemptState.CONFIRMED
        for intent in intents
    )
    checkpoint = binding.checkpoint_sink.load_latest(scope_id)
    assert checkpoint.step_index == 1
    assert checkpoint.completed_node_ids == ["parent"]
    assert ctrl.conclude({"success": True}) == BusinessResult.CONFIRMED


# ---------- PERS-1 / Q-1: 检查点流程修订与图哈希校验 ----------


def test_enqueue_and_controller_propagate_real_config_revision_without_fake_v0(factory):
    """入队与控制器打通真实 config_revision；缺失或历史 v0 归一化为空串。"""
    with (
        patch.object(
            execution_queue_runtime, "get_session_local", return_value=factory
        ),
        patch.object(execution_queue_runtime, "_queue", None),
    ):
        admitted = execution_queue_runtime.enqueue_task_run(
            account_name="acc1",
            task_name="daily",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="rev-prop-1",
            config_revision="sha256_real_rev_1",
        )
        admitted_empty = execution_queue_runtime.enqueue_task_run(
            account_name="acc2",
            task_name="daily_empty",
            trigger_source=TriggerSource.SCHEDULED,
            idempotency_key="rev-prop-2",
            config_revision="",
        )

        queue = execution_queue_runtime.get_execution_queue()
        claimed_jobs = [
            queue.claim_next(worker_id="w1"),
            queue.claim_next(worker_id="w1"),
        ]
        claimed_by_task = {j.task_name: j for j in claimed_jobs if j is not None}
        claimed = claimed_by_task["daily"]
        assert claimed.payload.get("config_revision") == "sha256_real_rev_1"
        assert "config_revision" not in claimed_by_task["daily_empty"].payload
        ctrl = DurableExecutionController(claimed, session_factory=factory)
        assert ctrl.prepare() == "run"
        assert ctrl.binding() is not None
        assert ctrl.binding().config_revision == "sha256_real_rev_1"

        with UnitOfWork(factory) as uow:
            row_real = uow.executions.get_by_run_id(admitted.run_id)
            row_empty = uow.executions.get_by_run_id(admitted_empty.run_id)
            assert (
                row_real is not None and row_real.config_revision == "sha256_real_rev_1"
            )
            assert row_empty is not None and row_empty.config_revision == ""

    # 历史库残留的 'v0' 也不得冒充真实 SHA
    legacy_run = "run_legacy_v0"
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.executions.create_run(
            build_execution_snapshot(
                run_id=legacy_run,
                account_name="acc1",
                task_name="daily",
                config_revision="v0",
                graph_definition={"entry": "sign_task"},
            ),
            initial_status=ExecutionStatus.QUEUED,
        )
        uow.commit()
    ctrl_legacy = DurableExecutionController(
        _job(legacy_run, payload={"config_revision": "v0"}),
        session_factory=factory,
    )
    assert ctrl_legacy.prepare() == "run"
    assert ctrl_legacy.binding() is not None
    assert ctrl_legacy.binding().config_revision == ""


@pytest.mark.asyncio
async def test_fault_injection_config_change_after_checkpoint_blocks_resume_and_marks_uncertain(
    factory,
):
    """故障注入：写检查点后崩溃 -> 修改配置增删动作 -> 重领拒绝位置恢复并落 UNCERTAIN/NEEDS_REVIEW。"""
    from tg_signer.core.flow_checkpoint_adapter import CheckpointRevisionMismatchError
    from tg_signer.core.flow_durable import graph_hash
    from tg_signer.core.signer_runner import SignerRunnerMixin

    run_id = "run_fi_rev_mismatch"
    job = _job(run_id, payload={"config_revision": "rev_v1"})
    graph_v1 = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0", params={"text": "/sign"}, next_node_id="step_1"
            ),
            "step_1": ActionNode(
                id="step_1",
                params={"text": "/claim"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    # 崩溃后配置新增一个动作，导致位置节点含义变化
    graph_v2 = ExecutionGraph(
        entry_node_id="step_0",
        nodes={
            "step_0": ActionNode(
                id="step_0", params={"text": "/prep"}, next_node_id="step_1"
            ),
            "step_1": ActionNode(
                id="step_1", params={"text": "/sign"}, next_node_id="step_2"
            ),
            "step_2": ActionNode(
                id="step_2",
                params={"text": "/claim"},
                next_node_id=TERMINAL_COMPLETE_ID,
            ),
        },
    )
    chat = _FakeChat(501)
    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)

    # 第一次执行：step_0 落检查点后崩溃
    ctrl1 = DurableExecutionController(job, session_factory=factory)
    assert ctrl1.prepare() == "run"
    binding1 = ctrl1.binding()
    assert binding1 is not None
    executed_v1: list[str] = []

    async def exec_v1(node, ctx):
        executed_v1.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    async def crash_after_step0(node, _outcome, _ctx):
        if node.id == "step_0":
            raise asyncio.CancelledError("simulated crash after step_0")

    original = run_pulseflow_with_checkpoints

    async def run_with_crash(*args, **kwargs):
        kwargs["on_step_finish"] = crash_after_step0
        return await original(*args, **kwargs)

    ctx1 = ScopedFlowContext()
    ctx1.system["config_revision"] = "rev_v1"
    with patch(
        "tg_signer.core.flow_checkpoint_adapter.run_pulseflow_with_checkpoints",
        side_effect=run_with_crash,
    ):
        with pytest.raises(asyncio.CancelledError):
            await signer._run_durable_pulseflow(
                binding1, PulseFlowEngine(), chat, graph_v1, ctx1, exec_v1, None
            )
    assert executed_v1 == ["step_0"]
    scope = binding1.scope_run_id(501, None)
    saved_cp = binding1.checkpoint_sink.load_latest(scope)
    assert saved_cp is not None
    assert saved_cp.config_revision == "rev_v1"
    assert saved_cp.graph_hash == graph_hash(graph_v1)

    # 第二次重领（模拟队列 Worker 重领同一 job，但磁盘配置已改为 rev_v2 / graph_v2）
    executed_v2: list[str] = []

    async def exec_v2(node, ctx):
        executed_v2.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    async def fake_run_task_with_logs(*args, **kwargs):
        from tg_signer.core.flow_durable_binding import get_durable_binding

        active_binding = get_durable_binding()
        assert active_binding is not None
        ctx2 = ScopedFlowContext()
        ctx2.system["config_revision"] = "rev_v2"
        # 模拟 execute_sign_task 内部抛异常后上抛或返回失败字典两种场景：先验证直接抛异常路径
        await signer._run_durable_pulseflow(
            active_binding, PulseFlowEngine(), chat, graph_v2, ctx2, exec_v2, None
        )
        return {"success": True}

    svc = _fake_service(result={"success": True})
    svc.run_task_with_logs = AsyncMock(side_effect=fake_run_task_with_logs)

    with (
        patch.object(
            execution_queue_runtime, "get_session_local", return_value=factory
        ),
        patch.object(
            execution_queue_runtime, "get_durable_execution_enabled", return_value=True
        ),
        patch("backend.services.sign_tasks.get_sign_task_service", return_value=svc),
    ):
        biz = await execution_queue_runtime.handle_claimed_job(job)

    assert biz == BusinessResult.NEEDS_REVIEW
    assert executed_v2 == []  # 绝不执行任何节点
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row is not None
        assert row.execution_status == ExecutionStatus.UNCERTAIN.value
        assert row.business_status == BusinessResult.NEEDS_REVIEW.value
        assert row.failure_code == CheckpointRevisionMismatchError.failure_code
        assert "does not match" in (row.error_message or "")

    # 后续再次重领同一 job：run 已是 UNCERTAIN 终态，直接返回 NEEDS_REVIEW，不重跑
    ctrl_after = DurableExecutionController(job, session_factory=factory)
    assert ctrl_after.prepare() == "terminal"
    assert ctrl_after.is_uncertain() is True


@pytest.mark.asyncio
async def test_fault_injection_revision_mismatch_via_conclude_dict_path(factory):
    """当 execute_sign_task 捕获异常返回 success=False 时，conclude 仍按 binding 标记 UNCERTAIN。"""
    from tg_signer.core.flow_checkpoint_adapter import CheckpointRevisionMismatchError
    from tg_signer.core.flow_durable import DurableCheckpoint, graph_hash
    from tg_signer.core.signer_runner import SignerRunnerMixin

    run_id = "run_fi_conclude_dict"
    job = _job(run_id, payload={"config_revision": "rev_old"})
    graph_old = _three_node_graph()
    graph_new = ExecutionGraph(
        entry_node_id="n1",
        nodes={
            "n1": ActionNode(
                id="n1", params={"text": "edited"}, next_node_id=TERMINAL_COMPLETE_ID
            ),
        },
    )
    chat = _FakeChat(601)
    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)

    ctrl = DurableExecutionController(job, session_factory=factory)
    assert ctrl.prepare() == "run"
    binding = ctrl.binding()
    assert binding is not None
    scope = binding.scope_run_id(601, None)
    binding.checkpoint_sink.save(
        DurableCheckpoint(
            run_id=scope,
            step_index=1,
            current_node_id="n1",
            next_node_id="n2",
            completed_node_ids=["n1"],
            config_revision="rev_old",
            graph_hash=graph_hash(graph_old),
            recoverable=True,
        )
    )

    executed: list[str] = []

    async def exec_never(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    ctx = ScopedFlowContext()
    ctx.system["config_revision"] = "rev_new"
    with pytest.raises(CheckpointRevisionMismatchError):
        await signer._run_durable_pulseflow(
            binding, PulseFlowEngine(), chat, graph_new, ctx, exec_never, None
        )
    assert executed == []
    # 模拟 execute_sign_task 吞掉异常并返回 {"success": False} 后交由 controller.conclude 收尾
    biz = ctrl.conclude({"success": False, "error": "caught"})
    assert biz == BusinessResult.NEEDS_REVIEW
    with UnitOfWork(factory) as uow:
        row = uow.executions.get_by_run_id(run_id)
        assert row is not None
        assert row.execution_status == ExecutionStatus.UNCERTAIN.value
        assert row.business_status == BusinessResult.NEEDS_REVIEW.value
        assert row.failure_code == "checkpoint_revision_mismatch"


@pytest.mark.asyncio
async def test_signer_durable_hook_rejects_terminal_mismatch_and_legacy_identity(
    factory,
):
    """终态检查点修订不一致不得报 success；旧无身份检查点走生产钩子被安全拒绝。"""
    from tg_signer.core.flow_checkpoint_adapter import CheckpointRevisionMismatchError
    from tg_signer.core.flow_durable import DurableCheckpoint, graph_hash
    from tg_signer.core.signer_runner import SignerRunnerMixin

    signer = SignerRunnerMixin.__new__(SignerRunnerMixin)
    graph = _three_node_graph()
    executed: list[str] = []

    async def exec_never(node, ctx):
        executed.append(node.id)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS)

    # 1) 终态检查点 revision 不一致 -> 拒绝，不得报 success
    binding1 = _binding(factory, "run_term_mismatch")
    scope1 = binding1.scope_run_id(21, None)
    binding1.checkpoint_sink.save(
        DurableCheckpoint(
            run_id=scope1,
            step_index=3,
            current_node_id="n3",
            next_node_id=TERMINAL_COMPLETE_ID,
            completed_node_ids=["n1", "n2", "n3"],
            config_revision="rev_1",
            graph_hash=graph_hash(graph),
            recoverable=True,
            business_status="confirmed",
        )
    )
    ctx1 = ScopedFlowContext()
    ctx1.system["config_revision"] = "rev_2"
    with pytest.raises(CheckpointRevisionMismatchError):
        await signer._run_durable_pulseflow(
            binding1, PulseFlowEngine(), _FakeChat(21), graph, ctx1, exec_never, None
        )
    assert executed == []
    assert binding1.revision_mismatch_reason != ""

    # 2) 旧无身份检查点（config_revision='', graph_hash=''）走生产钩子 -> 拒绝
    binding2 = _binding(factory, "run_legacy_hook")
    scope2 = binding2.scope_run_id(22, None)
    binding2.checkpoint_sink.save(
        DurableCheckpoint(
            run_id=scope2,
            step_index=1,
            current_node_id="n1",
            next_node_id="n2",
            completed_node_ids=["n1"],
            recoverable=True,
        )
    )
    with pytest.raises(CheckpointRevisionMismatchError):
        await _call_hook(signer, binding2, graph, _FakeChat(22), exec_never, factory)
    assert executed == []
    assert binding2.revision_mismatch_reason != ""
