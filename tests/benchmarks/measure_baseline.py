#!/usr/bin/env python3
"""Isolated runtime baseline benchmark script for TG-SignPulse.

Runs entirely against ephemeral temp directories (or an explicitly provided
isolated data directory) and in-memory mocks. Never connects to Telegram or
mutates repository/production data.

Named ``measure_baseline.py`` (not ``test_*.py``) so pytest does not collect
it during normal test runs.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import gc
import json
import logging
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence
from unittest.mock import AsyncMock, patch


def pct(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def get_rss_mb(pid: int | None = None) -> float:
    target_pid = pid or os.getpid()
    status_path = Path(f"/proc/{target_pid}/status")
    if not status_path.exists():
        return 0.0
    with status_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return round(kb / 1024.0, 2)
    return 0.0


def _make_work_dir(base_dir: Path | None, prefix: str) -> tuple[Path, bool]:
    """Create an isolated subdirectory under base_dir or system temp."""
    if base_dir is not None:
        base_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(base_dir)))
        return path, True
    path = Path(tempfile.mkdtemp(prefix=prefix))
    return path, True


def measure_cold_startup_and_idle(
    *,
    repo_root: Path,
    python_exe: Path,
    data_dir: Path | None,
    idle_seconds: float,
) -> Dict[str, Any]:
    """Measure cold startup time and idle RSS/CPU in an isolated subprocess."""
    work_dir, should_clean = _make_work_dir(data_dir, "tgsp-bench-startup-")
    try:
        probe_code = f"""
import json, time
t0 = time.perf_counter()
import backend.main as main_mod
t_import = time.perf_counter()
from fastapi.testclient import TestClient
with TestClient(main_mod.app) as client:
    t_ready = time.perf_counter()
    r = client.get("/healthz")
    status_code = r.status_code
    def rss_mb():
        try:
            with open("/proc/self/status", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024.0, 2)
        except OSError:
            pass
        return 0.0
    rss_boot = rss_mb()
    c0 = time.process_time()
    w0 = time.perf_counter()
    time.sleep({idle_seconds!r})
    c1 = time.process_time()
    w1 = time.perf_counter()
    rss_idle = rss_mb()
    idle_cpu_pct = round(((c1 - c0) / max(w1 - w0, 1e-6)) * 100.0, 2)
print(json.dumps({{
    "import_ms": round((t_import - t0) * 1000, 2),
    "lifespan_ready_ms": round((t_ready - t0) * 1000, 2),
    "healthz_status": status_code,
    "rss_after_boot_mb": rss_boot,
    "rss_after_idle_mb": rss_idle,
    "idle_seconds": {idle_seconds!r},
    "idle_cpu_pct": idle_cpu_pct,
}}))
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo_root)
        env["APP_DATA_DIR"] = str(work_dir)
        env["DATA_DIR"] = str(work_dir)
        env["APP_DATABASE_URL"] = f"sqlite:///{work_dir}/db.sqlite"
        env["APP_SCHEDULER_LOCK"] = "0"
        env["APP_DISABLE_BACKGROUND_TASKS"] = "0"
        env["SECRET_KEY"] = "benchmark-secret-key-not-production"
        proc = subprocess.run(
            [str(python_exe), "-c", probe_code],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        lines = [
            ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")
        ]
        if not lines:
            return {"error": proc.stderr[-500:], "returncode": proc.returncode}
        return json.loads(lines[-1])
    finally:
        if should_clean:
            shutil.rmtree(work_dir, ignore_errors=True)


def measure_task_list_queries(
    *,
    repo_root: Path,
    python_exe: Path,
    data_dir: Path | None,
    task_counts: Sequence[int],
    cold_runs: int,
    hot_runs: int,
) -> Dict[str, Any]:
    """Measure SignTaskService.list_tasks (cold disk scan vs cached)."""
    results: Dict[str, Any] = {}
    for count in task_counts:
        work_dir, should_clean = _make_work_dir(data_dir, f"tgsp-bench-tasks-{count}-")
        try:
            probe_code = f"""
import json, time
from backend.services.sign_tasks import SignTaskService
svc = SignTaskService()
for i in range({count}):
    svc.create_task(
        task_name=f"bench_task_{{i:03d}}",
        sign_at="08:00",
        chats=[{{"chat_id": 100000 + i, "name": f"bot_{{i}}", "actions": [{{"action": 1, "text": "/checkin"}}]}}],
        account_name=f"acc_{{i % 5}}",
        execution_mode="fixed",
    )
cold_ms = []
for _ in range({cold_runs}):
    t0 = time.perf_counter()
    items = svc.list_tasks(force_refresh=True)
    cold_ms.append((time.perf_counter() - t0) * 1000)
hot_ms = []
for _ in range({hot_runs}):
    t0 = time.perf_counter()
    items = svc.list_tasks(force_refresh=False)
    hot_ms.append((time.perf_counter() - t0) * 1000)
print(json.dumps({{"task_count": len(items), "cold_ms": cold_ms, "hot_ms": hot_ms}}))
"""
            env = os.environ.copy()
            env["PYTHONPATH"] = str(repo_root)
            env["APP_DATA_DIR"] = str(work_dir)
            env["DATA_DIR"] = str(work_dir)
            env["APP_DATABASE_URL"] = f"sqlite:///{work_dir}/db.sqlite"
            env["SECRET_KEY"] = "benchmark-secret-key-not-production"
            proc = subprocess.run(
                [str(python_exe), "-c", probe_code],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            lines = [
                ln.strip()
                for ln in proc.stdout.splitlines()
                if ln.strip().startswith("{")
            ]
            if not lines:
                results[f"n_{count}"] = {"error": proc.stderr[-500:]}
                continue
            data = json.loads(lines[-1])
            results[f"n_{count}"] = {
                "task_count": data["task_count"],
                "cold_samples": len(data["cold_ms"]),
                "hot_samples": len(data["hot_ms"]),
                "cold_p50_ms": round(pct(data["cold_ms"], 50), 2),
                "cold_p95_ms": round(pct(data["cold_ms"], 95), 2),
                "hot_p50_ms": round(pct(data["hot_ms"], 50), 2),
                "hot_p95_ms": round(pct(data["hot_ms"], 95), 2),
            }
        finally:
            if should_clean:
                shutil.rmtree(work_dir, ignore_errors=True)
    return results


async def measure_scheduler_latency(*, samples: int) -> Dict[str, Any]:
    """Measure APScheduler AsyncIOScheduler internal trigger dispatch latency."""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    sched = AsyncIOScheduler(timezone=timezone.utc)
    sched.start()
    delays_ms: List[float] = []
    done = asyncio.Event()

    async def job_fn(target_ts: float) -> None:
        delays_ms.append(max(0.0, (time.time() - target_ts) * 1000.0))
        if len(delays_ms) >= samples:
            done.set()

    now = datetime.now(timezone.utc)
    for i in range(samples):
        run_dt = now + timedelta(milliseconds=120 + i * 40)
        sched.add_job(
            job_fn,
            trigger="date",
            run_date=run_dt,
            args=[run_dt.timestamp()],
            id=f"bench-job-{i}",
        )
    await asyncio.wait_for(done.wait(), timeout=max(15.0, samples * 0.2 + 5.0))
    sched.shutdown(wait=False)
    return {
        "samples": len(delays_ms),
        "p50_ms": round(pct(delays_ms, 50), 2),
        "p95_ms": round(pct(delays_ms, 95), 2),
        "max_ms": round(max(delays_ms), 2),
    }


def measure_scheduler_sync_responsiveness(
    *,
    repo_root: Path,
    python_exe: Path,
    data_dir: Path | None,
    tasks: int,
    samples: int,
) -> Dict[str, Any]:
    """Measure timer lateness during a real scheduler sync with synthetic tasks."""
    with tempfile.TemporaryDirectory(
        prefix="tgsp-bench-sync-", dir=data_dir
    ) as work_dir:
        probe = f"""
import asyncio, json
from unittest.mock import patch
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from backend import scheduler as scheduler_module
from backend.services.sign_tasks import get_sign_task_service

async def main():
    service = get_sign_task_service()
    for i in range({tasks}):
        service.create_task(
            task_name=f"bench_sync_{{i:03d}}",
            sign_at="08:00",
            chats=[{{"chat_id": 100000 + i, "actions": [{{"action": 1, "text": "/checkin"}}]}}],
            account_name=f"bench_{{i % 5}}",
            execution_mode="fixed",
        )
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start(paused=True)
    loop = asyncio.get_running_loop()
    lateness = []
    sync_time = []
    try:
        with patch.object(scheduler_module, "scheduler", scheduler), patch(
            "backend.scheduler.instance_lock.has_scheduler_lock", return_value=True
        ):
            for _ in range({samples}):
                tick = loop.create_future()
                start = loop.time()
                deadline = start + 0.001
                loop.call_at(deadline, lambda: tick.set_result(loop.time()))
                await scheduler_module.sync_jobs()
                sync_time.append((loop.time() - start) * 1000)
                lateness.append(max(0, ((await tick) - deadline) * 1000))
        scheduled = sum(job.id.startswith("sign-") for job in scheduler.get_jobs())
        assert scheduled == {tasks}, scheduled
    finally:
        scheduler.shutdown(wait=False)
    print(json.dumps({{"lateness": lateness, "sync_time": sync_time}}))

asyncio.run(main())
"""
        env = os.environ.copy()
        env.update(
            PYTHONPATH=str(repo_root),
            APP_DATA_DIR=work_dir,
            DATA_DIR=work_dir,
            APP_DATABASE_URL=f"sqlite:///{work_dir}/db.sqlite",
            SECRET_KEY="benchmark-secret-key-not-production",
        )
        proc = subprocess.run(
            [str(python_exe), "-c", probe],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
        if proc.returncode or not lines:
            return {"error": proc.stderr[-1000:], "returncode": proc.returncode}
        data = json.loads(lines[-1])
        return {
            "tasks": tasks,
            "samples": samples,
            "timer_lateness_p50_ms": round(pct(data["lateness"], 50), 3),
            "timer_lateness_p95_ms": round(pct(data["lateness"], 95), 3),
            "sync_p50_ms": round(pct(data["sync_time"], 50), 3),
            "sync_p95_ms": round(pct(data["sync_time"], 95), 3),
        }


async def measure_pulseflow_execution(*, samples: int) -> Dict[str, Any]:
    """Measure PulseFlow compile + run latency with mock executor."""
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_event_bus import TelegramEventBus
    from tg_signer.core.flow_models import (
        TERMINAL_COMPLETE_ID,
        ActionNode,
        ConditionNode,
        ExecutionGraph,
        NodeStatus,
        StepOutcome,
    )

    source_chat = {
        "chat_id": 1001,
        "name": "bench_bot",
        "actions": [
            {"action": 1, "text": "/checkin"},
            {"action": 1, "text": "confirm"},
            {"action": 1, "text": "status"},
        ],
    }
    graph_exec = ExecutionGraph(
        entry_node_id="n1",
        nodes={
            "n1": ActionNode(id="n1", next_node_id="n2"),
            "n2": ConditionNode(
                id="n2",
                expression="ok == True",
                true_node_id="n3",
                false_node_id=TERMINAL_COMPLETE_ID,
            ),
            "n3": ActionNode(id="n3", next_node_id=TERMINAL_COMPLETE_ID),
        },
    )

    compile_ms: List[float] = []
    run_ms: List[float] = []
    bus = TelegramEventBus()
    engine = PulseFlowEngine(event_bus=bus)

    async def mock_executor(node: Any, ctx: ScopedFlowContext) -> StepOutcome:
        if node.id == "n1":
            ctx.set_var("ok", True)
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS, output_text="ok")

    for _ in range(samples):
        t0 = time.perf_counter()
        _compiled = ExecutionGraph.compile(source_chat)
        t1 = time.perf_counter()
        ctx = ScopedFlowContext()
        res = await engine.run(graph_exec, ctx, mock_executor)
        t2 = time.perf_counter()
        assert res is not None
        compile_ms.append((t1 - t0) * 1000.0)
        run_ms.append((t2 - t1) * 1000.0)

    return {
        "samples": len(run_ms),
        "compile_p50_ms": round(pct(compile_ms, 50), 3),
        "compile_p95_ms": round(pct(compile_ms, 95), 3),
        "run_p50_ms": round(pct(run_ms, 50), 3),
        "run_p95_ms": round(pct(run_ms, 95), 3),
    }


async def measure_mock_client_reuse(*, data_dir: Path | None) -> Dict[str, Any]:
    """Measure Telegram Client cache hit and ref-count reuse with mocked RPCs."""
    from tg_signer.core.client import _CLIENT_INSTANCES, _CLIENT_REFS, get_client

    work_dir, should_clean = _make_work_dir(data_dir, "tgsp-bench-client-")
    try:
        connect_calls = 0

        async def fake_connect(self: Any) -> bool:
            nonlocal connect_calls
            connect_calls += 1
            self.is_connected = True
            return True

        async def fake_disconnect(self: Any) -> None:
            self.is_connected = False

        with (
            patch("tg_signer.core.client.Client.connect", fake_connect),
            patch("tg_signer.core.client.Client.disconnect", fake_disconnect),
            patch(
                "tg_signer.core.client.Client.get_me",
                AsyncMock(return_value=object()),
            ),
            patch(
                "tg_signer.core.client.Client.invoke",
                AsyncMock(return_value=object()),
            ),
            patch(
                "tg_signer.core.client.Client.initialize",
                AsyncMock(return_value=None),
            ),
        ):
            session_str = "1BVtsOHwA" + "A" * 300
            c1 = get_client(
                "bench_acc",
                workdir=str(work_dir),
                in_memory=True,
                session_string=session_str,
                api_id=12345,
                api_hash="0" * 32,
            )
            c2 = get_client(
                "bench_acc",
                workdir=str(work_dir),
                in_memory=True,
                session_string=session_str,
                api_id=12345,
                api_hash="0" * 32,
            )
            c1.storage = object()
            reused_instance = c1 is c2
            t0 = time.perf_counter()
            async with c1:
                refs_1 = _CLIENT_REFS.get(c1.key, 0)
                async with c2:
                    refs_2 = _CLIENT_REFS.get(c1.key, 0)
            t1 = time.perf_counter()
            refs_after = _CLIENT_REFS.get(c1.key, 0)
            return {
                "reused_instance": reused_instance,
                "connect_calls_for_2_nested_enters": connect_calls,
                "refs_at_depth_1": refs_1,
                "refs_at_depth_2": refs_2,
                "refs_after_exit": refs_after,
                "nested_enter_exit_ms": round((t1 - t0) * 1000, 3),
            }
    finally:
        _CLIENT_INSTANCES.clear()
        _CLIENT_REFS.clear()
        if should_clean:
            shutil.rmtree(work_dir, ignore_errors=True)


def measure_sqlite_lock_contention(
    *,
    data_dir: Path | None,
    worker_counts: Sequence[int],
    writes_per_worker: int,
) -> Dict[str, Any]:
    """Measure SQLite WAL concurrent write contention across worker thread counts."""
    work_dir, should_clean = _make_work_dir(data_dir, "tgsp-bench-sqlite-")
    db_path = work_dir / "bench.sqlite"
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(
            "CREATE TABLE items ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, worker INT, val TEXT, ts REAL)"
        )
        conn.commit()
        conn.close()

        out: Dict[str, Any] = {}
        for workers in worker_counts:
            latencies: List[float] = []
            locked_errors = 0

            def write_batch(wid: int) -> tuple[List[float], int]:
                local_lat: List[float] = []
                local_err = 0
                c = sqlite3.connect(db_path, timeout=5.0)
                c.execute("PRAGMA busy_timeout=5000;")
                for i in range(writes_per_worker):
                    t0 = time.perf_counter()
                    try:
                        c.execute(
                            "INSERT INTO items (worker, val, ts) VALUES (?, ?, ?)",
                            (wid, f"v-{i}", time.time()),
                        )
                        c.commit()
                        local_lat.append((time.perf_counter() - t0) * 1000.0)
                    except sqlite3.OperationalError:
                        local_err += 1
                        c.rollback()
                c.close()
                return local_lat, local_err

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(write_batch, w) for w in range(workers)]
                for f in futs:
                    ll, le = f.result()
                    latencies.extend(ll)
                    locked_errors += le

            out[f"workers_{workers}"] = {
                "total_writes": len(latencies),
                "locked_errors": locked_errors,
                "p50_ms": round(pct(latencies, 50), 2),
                "p95_ms": round(pct(latencies, 95), 2),
                "max_ms": round(max(latencies) if latencies else 0.0, 2),
            }
        return out
    finally:
        if should_clean:
            shutil.rmtree(work_dir, ignore_errors=True)


async def measure_event_bus_throughput(*, total_msgs: int) -> Dict[str, Any]:
    """Measure TelegramEventBus throughput and drop rate under fast vs slow consumer."""
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent

    logging.disable(logging.WARNING)
    try:
        bus = TelegramEventBus()
        q_fast = bus.subscribe(chat_id=1001)
        q_slow = bus.subscribe(chat_id=1001)

        received_fast = 0

        async def fast_drain() -> None:
            nonlocal received_fast
            while True:
                item = await q_fast.get()
                if item is None:
                    break
                received_fast += 1

        drain_task = asyncio.create_task(fast_drain())
        t0 = time.perf_counter()
        for i in range(total_msgs):
            ev = TelegramMessageEvent(
                event_id=f"ev-{i}",
                chat_id=1001,
                message_thread_id=None,
                message_id=i + 1,
                sender_id=42,
                event_type="new_message",
                text=f"msg {i}",
                occurred_at=time.time(),
            )
            await bus.publish(ev)
        t1 = time.perf_counter()
        await asyncio.sleep(0.05)
        await q_fast.put(None)
        await drain_task
        stats_fast = bus.get_delivery_stats(q_fast)
        stats_slow = bus.get_delivery_stats(q_slow)
        bus.unsubscribe(1001, None, q_fast)
        bus.unsubscribe(1001, None, q_slow)
        elapsed = max(t1 - t0, 1e-6)
        return {
            "published": total_msgs,
            "fast_consumer_received": received_fast,
            "slow_consumer_queued": q_slow.qsize(),
            "throughput_msgs_per_sec": round(total_msgs / elapsed, 1),
            "fast_delivery_stats": {
                "dropped": getattr(stats_fast, "dropped_events", None),
            },
            "slow_delivery_stats": {
                "dropped": getattr(stats_slow, "dropped_events", None),
            },
        }
    finally:
        logging.disable(logging.NOTSET)


async def measure_sse_latency(*, samples: int) -> Dict[str, Any]:
    """Measure sign_history_events publish -> subscriber queue delivery latency."""
    from backend.services import sign_history_events as she

    she.reset_for_tests()
    q = she.subscribe()
    latencies_ms: List[float] = []
    for i in range(samples):
        t0 = time.perf_counter()
        she.publish_sign_history({"task_name": f"t-{i}"})
        _item = await asyncio.wait_for(q.get(), timeout=2.0)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    she.unsubscribe(q)
    she.reset_for_tests()
    return {
        "samples": len(latencies_ms),
        "p50_ms": round(pct(latencies_ms, 50), 4),
        "p95_ms": round(pct(latencies_ms, 95), 4),
        "max_ms": round(max(latencies_ms), 4),
    }


async def measure_long_run_growth(*, cycles: int) -> Dict[str, Any]:
    """Run N cycles of PulseFlow + EventBus publish and check RSS and task growth."""
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_engine import PulseFlowEngine
    from tg_signer.core.flow_event_bus import TelegramEventBus, TelegramMessageEvent
    from tg_signer.core.flow_models import (
        TERMINAL_COMPLETE_ID,
        ActionNode,
        ExecutionGraph,
        NodeStatus,
        StepOutcome,
    )

    gc.collect()
    rss_before = get_rss_mb()
    tasks_before = len(asyncio.all_tasks())

    bus = TelegramEventBus()
    engine = PulseFlowEngine(event_bus=bus)
    graph = ExecutionGraph(
        entry_node_id="n1",
        nodes={"n1": ActionNode(id="n1", next_node_id=TERMINAL_COMPLETE_ID)},
    )

    async def mock_executor(node: Any, ctx: ScopedFlowContext) -> StepOutcome:
        return StepOutcome(node_id=node.id, status=NodeStatus.SUCCESS, output_text="ok")

    for i in range(cycles):
        ctx = ScopedFlowContext()
        await engine.run(graph, ctx, mock_executor)
        await bus.publish(
            TelegramMessageEvent(
                event_id=f"soak-ev-{i}",
                chat_id=2000 + (i % 50),
                message_thread_id=None,
                message_id=i + 1,
                sender_id=1,
                event_type="new_message",
                text="ok",
                occurred_at=time.time(),
            )
        )

    gc.collect()
    rss_after = get_rss_mb()
    tasks_after = len(asyncio.all_tasks())
    return {
        "cycles": cycles,
        "rss_before_mb": rss_before,
        "rss_after_mb": rss_after,
        "rss_delta_mb": round(rss_after - rss_before, 2),
        "asyncio_tasks_before": tasks_before,
        "asyncio_tasks_after": tasks_after,
        "asyncio_tasks_delta": tasks_after - tasks_before,
    }


def _parse_int_list(raw: str) -> List[int]:
    return [int(part.strip()) for part in raw.split(",") if part.strip()]


def build_parser() -> argparse.ArgumentParser:
    default_repo = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        description="Run isolated TG-SignPulse runtime baseline benchmarks."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=default_repo,
        help="Repository root added to PYTHONPATH for child probes.",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=Path(sys.executable),
        help="Python interpreter used for subprocess probes (default: sys.executable).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Optional parent directory for ephemeral benchmark subdirs (auto-cleaned).",
    )
    parser.add_argument("--idle-seconds", type=float, default=2.0)
    parser.add_argument("--task-counts", type=_parse_int_list, default=[50, 200])
    parser.add_argument("--cold-runs", type=int, default=15)
    parser.add_argument("--hot-runs", type=int, default=30)
    parser.add_argument("--scheduler-samples", type=int, default=30)
    parser.add_argument("--scheduler-sync-samples", type=int, default=15)
    parser.add_argument("--pulseflow-samples", type=int, default=100)
    parser.add_argument("--sqlite-workers", type=_parse_int_list, default=[8, 16])
    parser.add_argument("--sqlite-writes", type=int, default=40)
    parser.add_argument("--event-bus-messages", type=int, default=2000)
    parser.add_argument("--sse-samples", type=int, default=200)
    parser.add_argument("--soak-cycles", type=int, default=500)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON benchmark report.",
    )
    return parser


async def run_benchmarks(args: argparse.Namespace) -> Dict[str, Any]:
    repo_root = args.repo_root.resolve()
    # Keep symlink intact so virtualenv interpreters preserve their site-packages.
    python_exe = args.python
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    report: Dict[str, Any] = {
        "env": {
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "cpu_count": os.cpu_count(),
            "platform": platform.platform(),
        },
        "params": {
            "idle_seconds": args.idle_seconds,
            "task_counts": args.task_counts,
            "cold_runs": args.cold_runs,
            "hot_runs": args.hot_runs,
            "scheduler_samples": args.scheduler_samples,
            "scheduler_sync_samples": args.scheduler_sync_samples,
            "pulseflow_samples": args.pulseflow_samples,
            "sqlite_workers": args.sqlite_workers,
            "sqlite_writes": args.sqlite_writes,
            "event_bus_messages": args.event_bus_messages,
            "sse_samples": args.sse_samples,
            "soak_cycles": args.soak_cycles,
        },
    }
    report["startup_and_idle"] = measure_cold_startup_and_idle(
        repo_root=repo_root,
        python_exe=python_exe,
        data_dir=args.data_dir,
        idle_seconds=args.idle_seconds,
    )
    report["task_list_queries"] = measure_task_list_queries(
        repo_root=repo_root,
        python_exe=python_exe,
        data_dir=args.data_dir,
        task_counts=args.task_counts,
        cold_runs=args.cold_runs,
        hot_runs=args.hot_runs,
    )
    report["scheduler_latency"] = await measure_scheduler_latency(
        samples=args.scheduler_samples
    )
    report["scheduler_sync_responsiveness"] = measure_scheduler_sync_responsiveness(
        repo_root=repo_root,
        python_exe=python_exe,
        data_dir=args.data_dir,
        tasks=max(args.task_counts),
        samples=args.scheduler_sync_samples,
    )
    report["pulseflow_execution"] = await measure_pulseflow_execution(
        samples=args.pulseflow_samples
    )
    report["mock_client_reuse"] = await measure_mock_client_reuse(
        data_dir=args.data_dir
    )
    report["sqlite_lock_contention"] = measure_sqlite_lock_contention(
        data_dir=args.data_dir,
        worker_counts=args.sqlite_workers,
        writes_per_worker=args.sqlite_writes,
    )
    report["event_bus_throughput"] = await measure_event_bus_throughput(
        total_msgs=args.event_bus_messages
    )
    report["sse_latency"] = await measure_sse_latency(samples=args.sse_samples)
    report["long_run_growth"] = await measure_long_run_growth(cycles=args.soak_cycles)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = asyncio.run(run_benchmarks(args))
    payload = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
