import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.core.auth import get_current_user


@pytest.mark.asyncio
@pytest.mark.parametrize("traced", [True, False])
async def test_pulseflow_records_node_retry_diagnostics_only_with_trace(
    traced, monkeypatch, caplog
):
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_models import (
        TERMINAL_COMPLETE_ID,
        ActionNode,
        ExecutionGraph,
        FlowSignal,
        NodeStatus,
        RetryPolicy,
        StepOutcome,
    )
    from tg_signer.runtime import RuntimeContext
    from tg_signer.runtime.diagnostics import RunTrace, run_trace

    runtime = RuntimeContext()
    get_runtime = Mock(return_value=runtime)
    monkeypatch.setattr("tg_signer.core.flow_engine.get_runtime_context", get_runtime)
    node = ActionNode(
        id="retry_step",
        next_node_id=TERMINAL_COMPLETE_ID,
        retry_policy=RetryPolicy(max_attempts=2, backoff_seconds=0.0),
    )
    graph = ExecutionGraph(entry_node_id=node.id, nodes={node.id: node})
    outcomes = iter(
        [
            StepOutcome(
                node_id=node.id, status=NodeStatus.PENDING, signal=FlowSignal.RETRY_NODE
            ),
            StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS, duration_ms=12.5),
        ]
    )

    async def execute(node, context):
        return next(outcomes)

    trace = RunTrace.for_task(None, "sample-account", "sample-task")
    token = run_trace.set(trace if traced else None)
    try:
        with caplog.at_level(logging.DEBUG, logger="tg_signer.runtime.diagnostics"):
            result = await PulseFlowEngine().run(graph, ScopedFlowContext(), execute)
    finally:
        run_trace.reset(token)

    assert result["status"] == "success"
    snapshot = runtime.telemetry.snapshot()
    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "tg_signer.runtime.diagnostics"
    ]
    if traced:
        get_runtime.assert_called_once_with()
        assert snapshot["latency"]["node"]["count"] == 1
        assert snapshot["latency"]["node"]["last_ms"] == 12.5
        assert snapshot["counters"]["node_retries"] == 1
        assert len(records) == 1
        assert records[0]["event"] == "node_finished"
        assert records[0]["trace_id"] == trace.trace_id
        assert records[0]["attempt"] == 2
        assert records[0]["status"] == "success"
    else:
        get_runtime.assert_not_called()
        assert snapshot["latency"]["node"]["count"] == 0
        assert snapshot["counters"]["node_retries"] == 0
        assert records == []


def test_diagnostics_endpoint_requires_auth_and_redacts_components(client, monkeypatch):
    from backend.main import app
    from tg_signer.runtime import RuntimeContext

    assert client.get("/api/ops/runtime-diagnostics").status_code == 401
    runtime = RuntimeContext()
    runtime.lifecycle.set_component_health("scheduler_sync", "failed", detail="SECRET")
    monkeypatch.setattr(app.state, "runtime", runtime)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = client.get("/api/ops/runtime-diagnostics")
    assert response.status_code == 200
    data = response.json()
    assert data["lifecycle"]["components"] == {"scheduler_sync": "failed"}
    assert data["queue"]["worker_active"] is False
    assert data["events"]["dropped_events"] >= 0
    assert data["process"]["rss_bytes"] > 0
    assert "SECRET" not in response.text


def test_runtime_diagnostics_uses_fixed_size_summaries_and_safe_run_trace(caplog):
    from backend.services.sign_task_failure import FailureCategory
    from tg_signer.runtime.diagnostics import (
        Latency,
        RunOutcome,
        RuntimeDiagnostics,
        RunTrace,
        log_runtime_event,
        run_trace,
    )

    meter = RuntimeDiagnostics()
    assert meter.snapshot()["latency"]["node"]["avg_ms"] is None
    for duration in range(1000):
        meter.observe(Latency.NODE, duration)
    meter.record_run(RunOutcome.SUCCEEDED)
    meter.record_run(RunOutcome.FAILED, FailureCategory.TIMEOUT)
    meter.record_run(RunOutcome.SKIPPED)
    snapshot = meter.snapshot()
    assert snapshot["latency"]["node"] == {
        "count": 1000,
        "last_ms": 999,
        "max_ms": 999,
        "avg_ms": 499.5,
    }
    assert snapshot["runs"]["success_rate"] == 0.5
    assert snapshot["runs"]["failures_by_code"] == {"timeout": 1}
    with caplog.at_level(logging.INFO, logger="tg_signer.runtime.diagnostics"):
        trace = RunTrace.for_task("private-session", "private-account", "private-task")
        token = run_trace.set(trace)
        try:
            log_runtime_event("run_finished", "failed", failure_code="timeout")
        finally:
            run_trace.reset(token)
    payload = json.loads(caplog.records[-1].getMessage())
    assert payload["trace_id"] == trace.trace_id
    assert payload["run_id"] == trace.run_id
    assert payload["failure_code"] == "timeout"
    assert "private-" not in caplog.records[-1].getMessage()


@pytest.mark.asyncio
async def test_loop_lag_sampler_records_and_propagates_cancellation():
    from tg_signer.runtime.diagnostics import RuntimeDiagnostics

    meter = RuntimeDiagnostics()

    async def wait_for_samples():
        while meter.snapshot()["latency"]["event_loop"]["count"] < 2:
            await asyncio.sleep(0.001)

    task = asyncio.create_task(meter.sample_loop_lag(interval=0.001))
    try:
        await asyncio.wait_for(wait_for_samples(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_schedule_latency_uses_time_since_due_for_business_jobs(monkeypatch):
    from backend.services.ops_diagnostics import record_scheduler_delay
    from tg_signer.runtime import get_runtime_context

    runtime = get_runtime_context()
    before = runtime.telemetry.snapshot()["latency"]["scheduler"]["count"]
    now = 1_800_000_000
    monkeypatch.setattr("backend.services.ops_diagnostics.time.time", lambda: now)
    event = SimpleNamespace(
        job_id="sign-account-task",
        scheduled_run_times=[datetime.fromtimestamp(now - 0.25, timezone.utc)],
    )
    record_scheduler_delay(event)
    event.job_id = "system-maintenance"
    record_scheduler_delay(event)
    latency = runtime.telemetry.snapshot()["latency"]["scheduler"]
    assert latency["count"] == before + 1
    assert latency["last_ms"] == 250


def test_sqlite_lock_is_measured_without_swallowing_error(isolated_env, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from backend.core import database
    from tg_signer.runtime import get_runtime_context

    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    meter = get_runtime_context().telemetry
    before = meter.snapshot()["counters"]["sqlite_lock_errors"]
    engine = database.get_engine()
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE diagnostics_lock_probe(id INTEGER)")
        with engine.connect() as conn1, engine.connect() as conn2:
            conn2.exec_driver_sql("PRAGMA busy_timeout=1")
            conn1.exec_driver_sql("BEGIN IMMEDIATE")
            with pytest.raises(OperationalError):
                conn2.exec_driver_sql("INSERT INTO diagnostics_lock_probe VALUES (1)")
    finally:
        engine.dispose()
    assert meter.snapshot()["counters"]["sqlite_lock_errors"] == before + 1


@pytest.mark.asyncio
async def test_history_backpressure_is_visible_in_aggregate():
    from backend.services.sign_history_events import (
        HISTORY_SUBSCRIBER_MAX,
        delivery_snapshot,
        publish_sign_history,
        reset_for_tests,
        subscribe,
        unsubscribe,
    )

    reset_for_tests()
    queue = subscribe()
    try:
        for index in range(queue.maxsize + 3):
            publish_sign_history({"time": str(index)})
        await asyncio.sleep(0)
        assert delivery_snapshot() == {
            "subscribers": 1,
            "max_subscribers": HISTORY_SUBSCRIBER_MAX,
            "backlog": queue.maxsize,
            "dropped_events": 3,
        }
    finally:
        unsubscribe(queue)
        reset_for_tests()
