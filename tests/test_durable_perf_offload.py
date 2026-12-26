"""PERF-1 & PERF-2 verification: off-loop durable SQLite, reduced intent tx,
off-loop finalize persistence, artifact retention pruning, and shutdown drain.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import DbCheckpointSink, DbOperationIntentSink
from tg_signer.core.durable_executor import (
    aclose_durable_executor,
    is_durable_executor_running,
    run_durable_io,
)
from tg_signer.core.flow_checkpoint_adapter import run_pulseflow_with_checkpoints
from tg_signer.core.flow_context import ScopedFlowContext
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
    wrap_executor_with_side_effect_guard,
)
from tg_signer.core.operation_receipts import (
    mark_operation_attempted,
)


def _pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _make_five_node_graph() -> ExecutionGraph:
    return ExecutionGraph(
        entry_node_id="n1",
        nodes={
            "n1": ActionNode(id="n1", next_node_id="n2"),
            "n2": ActionNode(id="n2", next_node_id="n3"),
            "n3": ActionNode(id="n3", next_node_id="n4"),
            "n4": ActionNode(id="n4", next_node_id="n5"),
            "n5": ActionNode(id="n5", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )


class _TrackingCheckpointSink:
    def __init__(self, inner: DbCheckpointSink) -> None:
        self._inner = inner
        self.thread_ids: List[int] = []
        self.save_calls = 0

    def save(self, checkpoint) -> None:
        self.thread_ids.append(threading.get_ident())
        self.save_calls += 1
        self._inner.save(checkpoint)

    def load_latest(self, run_id: str):
        self.thread_ids.append(threading.get_ident())
        return self._inner.load_latest(run_id)


class _TrackingIntentSink:
    def __init__(self, inner: DbOperationIntentSink) -> None:
        self._inner = inner
        self.thread_ids: List[int] = []
        self.write_calls_by_run: Dict[str, int] = {}
        self.safety_read_calls_by_run: Dict[str, int] = {}

    def _note_write(self, run_id: str) -> None:
        self.thread_ids.append(threading.get_ident())
        self.write_calls_by_run[run_id] = self.write_calls_by_run.get(run_id, 0) + 1

    def record_planned(self, **kwargs) -> None:
        self._note_write(kwargs["run_id"])
        self._inner.record_planned(**kwargs)

    def record_attempted(self, **kwargs) -> None:
        self._note_write(kwargs["run_id"])
        self._inner.record_attempted(**kwargs)

    def mark_attempted(self, operation_id: str, *, evidence=None) -> None:
        run_id = operation_id.split(":", 1)[0]
        self._note_write(run_id)
        self._inner.mark_attempted(operation_id, evidence=evidence)

    def mark_confirmed(
        self, operation_id: str, *, remote_id=None, evidence=None
    ) -> None:
        run_id = operation_id.split(":", 1)[0]
        self._note_write(run_id)
        self._inner.mark_confirmed(operation_id, remote_id=remote_id, evidence=evidence)

    def mark_unknown(self, operation_id: str, *, evidence=None) -> None:
        run_id = operation_id.split(":", 1)[0]
        self._note_write(run_id)
        self._inner.mark_unknown(operation_id, evidence=evidence)

    def mark_not_started(self, operation_id: str, *, evidence=None) -> None:
        run_id = operation_id.split(":", 1)[0]
        self._note_write(run_id)
        self._inner.mark_not_started(operation_id, evidence=evidence)

    def list_for_run(self, run_id: str):
        self.thread_ids.append(threading.get_ident())
        return self._inner.list_for_run(run_id)

    def list_uncertain_for_run(self, run_id: str):
        self.thread_ids.append(threading.get_ident())
        self.safety_read_calls_by_run[run_id] = (
            self.safety_read_calls_by_run.get(run_id, 0) + 1
        )
        return self._inner.list_uncertain_for_run(run_id)


async def _measure_loop_lag(
    stop_event: asyncio.Event, interval: float = 0.001
) -> List[float]:
    lags_ms: List[float] = []
    loop = asyncio.get_running_loop()
    while not stop_event.is_set():
        t0 = loop.time()
        await asyncio.sleep(interval)
        lag_ms = max(0.0, (loop.time() - t0 - interval) * 1000.0)
        lags_ms.append(lag_ms)
    return lags_ms


async def _run_perf1_lock_contention_scenario(tmp_path) -> Dict[str, Any]:
    """Run 200ms SQLite write lock + 5 concurrent 5-node durable flows and verify structural invariants."""
    db_path = tmp_path / "perf1_probe.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
    )

    @event.listens_for(engine, "connect")
    def _configure(dbapi_conn, _conn_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    loop_thread_id = threading.get_ident()
    cp_sink = _TrackingCheckpointSink(DbCheckpointSink(factory))
    intent_sink = _TrackingIntentSink(DbOperationIntentSink(factory))

    lock_acquired = threading.Event()
    lock_errors: List[BaseException] = []

    def _hold_write_lock_200ms() -> None:
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            lock_acquired.set()
            time.sleep(0.20)
            conn.execute("COMMIT")
        except BaseException as exc:  # pragma: no cover
            lock_errors.append(exc)
        finally:
            conn.close()

    async def _node_exec(node, _ctx):
        mark_operation_attempted()
        await asyncio.sleep(0.002)
        return StepOutcome(
            node_id=node.id,
            status=NodeStatus.SUCCESS,
            output_text=f"ok-{node.id}",
            details={"message_id": 100},
        )

    stop_probe = asyncio.Event()
    lag_task = asyncio.create_task(_measure_loop_lag(stop_probe))

    locker = threading.Thread(target=_hold_write_lock_200ms, daemon=True)
    locker.start()
    await asyncio.to_thread(lock_acquired.wait, 2.0)

    t0 = time.perf_counter()
    try:
        results = await asyncio.gather(
            *[
                run_pulseflow_with_checkpoints(
                    PulseFlowEngine(),
                    _make_five_node_graph(),
                    ScopedFlowContext(),
                    _node_exec,
                    run_id=f"perf1_run_{i}",
                    sink=cp_sink,
                    intent_sink=intent_sink,
                )
                for i in range(5)
            ]
        )
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stop_probe.set()
        lags_ms = await lag_task
        locker.join(timeout=5.0)
        engine.dispose()

    assert not lock_errors
    assert all(r["status"] == "success" for r in results)

    # 1) Zero synchronous durable DB calls on the event loop thread
    assert cp_sink.thread_ids and loop_thread_id not in cp_sink.thread_ids
    assert intent_sink.thread_ids and loop_thread_id not in intent_sink.thread_ids

    # 2) <= 2 intent transactions per node (5 nodes -> <= 10 writes per run)
    #    and safety check read at most once per run
    for i in range(5):
        rid = f"perf1_run_{i}"
        assert intent_sink.write_calls_by_run[rid] <= 10
        assert intent_sink.safety_read_calls_by_run.get(rid, 0) <= 1

    return {
        "samples": len(lags_ms),
        "p50_lag_ms": _pct(lags_ms, 50),
        "p95_lag_ms": _pct(lags_ms, 95),
        "max_lag_ms": max(lags_ms) if lags_ms else 0.0,
        "elapsed_ms": elapsed_ms,
    }


@pytest.mark.asyncio
async def test_perf1_sqlite_write_lock_contention_offloads_durable_io(tmp_path):
    """PERF-1 structural regression: durable DB ops stay off-loop with <=2 intent tx/node."""
    await _run_perf1_lock_contention_scenario(tmp_path)


@pytest.mark.perf
@pytest.mark.skipif(
    os.getenv("SCALE_BENCH_FULL") != "1",
    reason="Set SCALE_BENCH_FULL=1 to run event-loop lag wall-clock probe",
)
@pytest.mark.asyncio
async def test_perf1_sqlite_write_lock_contention_loop_lag_probe(tmp_path):
    """PERF-1 wall-clock probe (SCALE_BENCH_FULL=1): P95 1ms timer lag <50ms under 200ms write lock."""
    metrics = await _run_perf1_lock_contention_scenario(tmp_path)
    p95_lag = metrics["p95_lag_ms"]
    print(
        f"[PERF-1 probe] samples={metrics['samples']} "
        f"p50={metrics['p50_lag_ms']:.2f}ms p95={p95_lag:.2f}ms "
        f"max={metrics['max_lag_ms']:.2f}ms elapsed={metrics['elapsed_ms']:.1f}ms"
    )
    assert p95_lag < 50.0, (
        f"Event-loop P95 lag too high under lock contention: {p95_lag:.2f}ms"
    )


@pytest.mark.asyncio
async def test_perf1_cached_safety_blocks_immediately_on_new_uncertain_receipt():
    """Safety cache reads once at init and flips immediately if an uncertain receipt occurs."""

    class _CountingInMemorySink(InMemoryOperationIntentSink):
        def __init__(self) -> None:
            super().__init__()
            self.safety_reads = 0
            self.write_ops = 0

        def record_attempted(self, **kwargs) -> None:
            self.write_ops += 1
            super().record_attempted(**kwargs)

        def mark_confirmed(
            self, operation_id, *, remote_id=None, evidence=None
        ) -> None:
            self.write_ops += 1
            raise RuntimeError("disk full")

        def list_uncertain_for_run(self, run_id: str):
            self.safety_reads += 1
            return super().list_uncertain_for_run(run_id)

    sink = _CountingInMemorySink()
    node = ActionNode(id="n1", next_node_id=TERMINAL_COMPLETE_ID)

    async def _send(_node, _ctx):
        mark_operation_attempted()
        return StepOutcome(node_id=_node.id, status=NodeStatus.SUCCESS)

    guarded = wrap_executor_with_side_effect_guard(
        _send, run_id="run_cache_flip", intent_sink=sink
    )
    with pytest.raises(UncertainSideEffectError):
        await guarded(node, ScopedFlowContext())

    assert sink.safety_reads == 1
    assert sink.write_ops == 2  # 1 record_attempted + 1 failed mark_confirmed

    # Second call must block immediately from cached safety without another DB read
    with pytest.raises(UncertainSideEffectError):
        await guarded(node, ScopedFlowContext())
    assert sink.safety_reads == 1


@pytest.mark.asyncio
async def test_perf1_durable_executor_drains_on_shutdown_and_recreates_lazily():
    """Dedicated durable executor drains in-flight work on shutdown and supports lazy recreation."""
    started = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def _slow_io() -> str:
        started.set()
        release.wait(timeout=5.0)
        completed.set()
        return threading.current_thread().name

    task = asyncio.create_task(run_durable_io(_slow_io))
    await asyncio.to_thread(started.wait, 2.0)
    assert is_durable_executor_running() is True

    shutdown_task = asyncio.create_task(aclose_durable_executor(wait=True))
    await asyncio.sleep(0.02)
    assert not completed.is_set()
    release.set()

    thread_name = await task
    closed = await shutdown_task
    assert thread_name.startswith("durable-db")
    assert closed is True
    assert completed.is_set()
    assert is_durable_executor_running() is False

    # Lazy recreation after shutdown keeps subsequent durable operations working
    next_name = await run_durable_io(lambda: threading.current_thread().name)
    assert next_name.startswith("durable-db")
    assert is_durable_executor_running() is True
    await aclose_durable_executor(wait=True)


async def _run_perf2_finalize_scenario(isolated_env, monkeypatch) -> Dict[str, Any]:
    """Run 20 sequential + 20 concurrent finalize runs and verify structural invariants."""
    import backend.core.database as db_mod
    from backend.core.config import get_settings
    from backend.core.database import Base, get_session_local, init_engine
    from backend.services import run_artifacts as artifact_store
    from backend.services.sign_task_history_index import clear_memory_cache
    from backend.services.sign_task_runner import (
        _runner_record_artifact,
        _runner_save_run_info,
    )
    from backend.services.sign_tasks import SignTaskService

    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None
    init_engine()
    Base.metadata.create_all(bind=get_session_local()().get_bind())
    clear_memory_cache()

    workdir = get_settings().resolve_workdir()
    monkeypatch.setattr(
        artifact_store, "artifact_root", lambda: workdir / "run_artifacts"
    )
    monkeypatch.setattr(artifact_store, "MAX_ARTIFACTS", 10)

    svc = SignTaskService()
    svc.create_task(
        task_name="perf2_task",
        sign_at="08:00",
        chats=[
            {
                "chat_id": 12345,
                "name": "bot",
                "actions": [{"action": 1, "text": "/sign"}],
            }
        ],
        account_name="acc_perf2",
        execution_mode="fixed",
    )
    # Prime memory cache so we verify apply_run_info_cache updates it on the event loop
    svc.list_tasks(force_refresh=True)

    loop_thread_id = threading.get_ident()
    persist_threads: List[int] = []
    cache_threads: List[int] = []
    artifact_threads: List[int] = []
    fsync_threads: List[int] = []

    orig_persist = svc.persist_run_info
    orig_apply_cache = svc.apply_run_info_cache
    orig_record_artifact = artifact_store.record_run_artifact
    orig_fsync = os.fsync

    def _wrapped_persist(*args, **kwargs):
        persist_threads.append(threading.get_ident())
        return orig_persist(*args, **kwargs)

    def _wrapped_apply_cache(*args, **kwargs):
        cache_threads.append(threading.get_ident())
        return orig_apply_cache(*args, **kwargs)

    def _wrapped_record_artifact(*args, **kwargs):
        artifact_threads.append(threading.get_ident())
        return orig_record_artifact(*args, **kwargs)

    def _wrapped_fsync(fd):
        fsync_threads.append(threading.get_ident())
        return orig_fsync(fd)

    monkeypatch.setattr(svc, "persist_run_info", _wrapped_persist)
    monkeypatch.setattr(svc, "apply_run_info_cache", _wrapped_apply_cache)
    monkeypatch.setattr(artifact_store, "record_run_artifact", _wrapped_record_artifact)
    monkeypatch.setattr(os, "fsync", _wrapped_fsync)

    glob_calls = 0
    orig_glob = Path.glob

    def _counting_glob(self, pattern, *args, **kwargs):
        nonlocal glob_calls
        if self == workdir / "run_artifacts" and pattern == "*.json":
            glob_calls += 1
        return orig_glob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", _counting_glob)

    def _make_state(idx: int) -> Dict[str, Any]:
        return {
            "svc": svc,
            "account_name": "acc_perf2",
            "task_name": "perf2_task",
            "run_id": f"perf2_run_{idx:03d}",
            "success": True,
            "last_reply": f"签到成功 +{idx}",
            "final_logs": [f"line-{idx}"],
            "raw_task_cfg": {"name": "perf2_task"},
            "task_cfg": {"name": "perf2_task"},
            "targets": [],
            "aggregate_status": "confirmed",
        }

    stop_probe = asyncio.Event()
    lag_task = asyncio.create_task(_measure_loop_lag(stop_probe))
    t0 = time.perf_counter()

    try:
        # 20 sequential finalize pairs
        for i in range(20):
            st = _make_state(i)
            await _runner_record_artifact(st)
            await _runner_save_run_info(st)

        # 20 concurrent finalize pairs
        async def _one(i: int) -> None:
            st = _make_state(i)
            await _runner_record_artifact(st)
            await _runner_save_run_info(st)

        await asyncio.gather(*[_one(20 + i) for i in range(20)])
    finally:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        stop_probe.set()
        lags_ms = await lag_task
        clear_memory_cache()
        get_settings.cache_clear()
        db_mod._engine = None
        db_mod._SessionLocal = None

    # 1) All disk/DB writes and fsyncs ran off the event loop; cache updates ran on loop
    assert len(persist_threads) == 40
    assert loop_thread_id not in persist_threads
    assert len(artifact_threads) == 40
    assert loop_thread_id not in artifact_threads
    assert fsync_threads and loop_thread_id not in fsync_threads
    assert len(cache_threads) == 40
    assert all(tid == loop_thread_id for tid in cache_threads)

    # 2) Zero per-run artifact directory glob calls
    assert glob_calls == 0
    assert len(list(orig_glob(workdir / "run_artifacts", "*.json"))) == 40

    # 3) Explicit maintenance prune enforces MAX_ARTIFACTS
    removed = artifact_store.prune_run_artifacts()
    assert removed == 30
    assert len(list(orig_glob(workdir / "run_artifacts", "*.json"))) == 10

    # 4) In-memory cache reflects updated last_run
    cached_tasks = svc.list_tasks(force_refresh=False)
    assert cached_tasks and cached_tasks[0].get("last_run") is not None

    return {
        "samples": len(lags_ms),
        "p50_lag_ms": _pct(lags_ms, 50),
        "p95_lag_ms": _pct(lags_ms, 95),
        "max_lag_ms": max(lags_ms) if lags_ms else 0.0,
        "elapsed_ms": elapsed_ms,
        "fsync_count": len(fsync_threads),
    }


@pytest.mark.asyncio
async def test_perf2_finalize_offload_and_zero_per_run_artifact_glob(
    isolated_env, monkeypatch
):
    """PERF-2 structural regression: off-loop finalize, 0 per-run artifact glob, prune, cache sync."""
    await _run_perf2_finalize_scenario(isolated_env, monkeypatch)


@pytest.mark.perf
@pytest.mark.skipif(
    os.getenv("SCALE_BENCH_FULL") != "1",
    reason="Set SCALE_BENCH_FULL=1 to run event-loop lag wall-clock probe",
)
@pytest.mark.asyncio
async def test_perf2_finalize_offload_loop_lag_probe(isolated_env, monkeypatch):
    """PERF-2 wall-clock probe (SCALE_BENCH_FULL=1): P95 1ms timer lag <50ms across 40 finalizes."""
    metrics = await _run_perf2_finalize_scenario(isolated_env, monkeypatch)
    p95_lag = metrics["p95_lag_ms"]
    print(
        f"[PERF-2 probe] samples={metrics['samples']} "
        f"p50={metrics['p50_lag_ms']:.2f}ms p95={p95_lag:.2f}ms "
        f"max={metrics['max_lag_ms']:.2f}ms elapsed={metrics['elapsed_ms']:.1f}ms "
        f"fsyncs={metrics['fsync_count']}"
    )
    assert metrics["elapsed_ms"] > 0.0
    assert p95_lag < 50.0, f"Finalize P95 loop lag too high: {p95_lag:.2f}ms"


@pytest.mark.asyncio
async def test_perf2_startup_and_maintenance_prune_artifacts_warning_only_on_failure(
    tmp_path, monkeypatch, caplog
):
    """Startup/maintenance prune enforces MAX_ARTIFACTS and logs warning only on error."""
    from backend.scheduler import _job_maintenance
    from backend.services import durable_execution
    from backend.services import run_artifacts as artifact_store

    monkeypatch.setattr(artifact_store, "artifact_root", lambda: tmp_path)
    monkeypatch.setattr(artifact_store, "MAX_ARTIFACTS", 2)
    for i in range(4):
        artifact_store.record_run_artifact(
            run_id=f"maint_run_{i}",
            config_revision="r",
            graph_revision="g",
            terminal_status="success",
            node_outcomes=[],
            events=[],
            receipts=[],
        )
    assert len(list(tmp_path.glob("*.json"))) == 4

    class _DummySignSvc:
        def _cleanup_old_logs(self):
            return None

        def _prune_stale_entries(self):
            return None

    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service", lambda: _DummySignSvc()
    )
    monkeypatch.setattr(
        "backend.services.execution_queue_runtime.prune_execution_history", lambda: 0
    )
    monkeypatch.setattr(durable_execution, "prune_durable_run_history", lambda: 0)
    await _job_maintenance()
    assert len(list(tmp_path.glob("*.json"))) == 2

    # Failure during maintenance prune must only warn, not raise
    def _boom():
        raise OSError("simulated prune failure")

    monkeypatch.setattr(artifact_store, "prune_run_artifacts", _boom)
    with caplog.at_level("WARNING", logger="backend.scheduler"):
        await _job_maintenance()
    assert any("清理运行工件失败" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_maintenance_prunes_durable_runs_off_loop_after_other_maintenance_failure(
    monkeypatch, caplog
):
    from backend.scheduler import _job_maintenance
    from backend.services import durable_execution

    maintenance_threads = []

    def fail_log_cleanup():
        raise OSError("log cleanup failed")

    def fail_durable_prune():
        maintenance_threads.append(threading.get_ident())
        raise OSError("durable prune failed")

    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service",
        lambda: SimpleNamespace(_cleanup_old_logs=fail_log_cleanup),
    )
    monkeypatch.setattr(
        durable_execution, "prune_durable_run_history", fail_durable_prune
    )

    with caplog.at_level("WARNING", logger="backend.scheduler"):
        await _job_maintenance()

    assert len(maintenance_threads) == 1
    assert maintenance_threads[0] != threading.get_ident()
    assert "log cleanup failed" in caplog.text
    assert "清理持久运行记录失败" in caplog.text
