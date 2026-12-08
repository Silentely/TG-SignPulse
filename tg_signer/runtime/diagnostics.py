"""Bounded process-local telemetry for the automation runtime."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import uuid
from collections import Counter
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from enum import Enum
from hashlib import blake2s
from threading import Lock
from typing import Any

logger = logging.getLogger(__name__)
_ID_KEY = secrets.token_bytes(16)
_RUN_ID = re.compile(r"[0-9a-f]{32}")


class Latency(str, Enum):
    EVENT_LOOP = "event_loop"
    SCHEDULER = "scheduler"
    NODE = "node"
    JEV = "jev"
    AI = "ai"


class RuntimeCounter(str, Enum):
    SQLITE_LOCK_ERRORS = "sqlite_lock_errors"
    NODE_RETRIES = "node_retries"
    TELEGRAM_CONNECTS = "telegram_connects"
    TELEGRAM_REUSES = "telegram_reuses"
    EXECUTION_WORKERS = "execution_workers"


class RunOutcome(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


@dataclass
class LatencySummary:
    count: int = 0
    total_ms: float = 0.0
    last_ms: float | None = None
    max_ms: float | None = None

    def add(self, ms: float) -> None:
        self.count += 1
        self.total_ms += ms
        self.last_ms = ms
        self.max_ms = max(self.max_ms or 0.0, ms)

    def snapshot(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "last_ms": None if self.last_ms is None else round(self.last_ms, 3),
            "max_ms": None if self.max_ms is None else round(self.max_ms, 3),
            "avg_ms": round(self.total_ms / self.count, 3) if self.count else None,
        }


class RuntimeDiagnostics:
    """Keep cumulative totals and latency summaries without per-entity dimensions."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._latencies = {name: LatencySummary() for name in Latency}
        self._counts: Counter[RuntimeCounter] = Counter()
        self._outcomes: Counter[RunOutcome] = Counter()
        self._failures: Counter[str] = Counter()

    def observe(self, name: Latency, ms: float) -> None:
        with self._lock:
            self._latencies[name].add(max(0.0, ms))

    def increment(self, name: RuntimeCounter, count: int = 1) -> None:
        with self._lock:
            self._counts[name] += count

    def record_run(self, outcome: RunOutcome, failure_code: Enum | None = None) -> None:
        """Record a business outcome. Callers supply a normalized enum value."""
        with self._lock:
            self._outcomes[outcome] += 1
            if outcome is RunOutcome.FAILED:
                self._failures[failure_code.value if failure_code else "unknown"] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            completed = (
                self._outcomes[RunOutcome.SUCCEEDED] + self._outcomes[RunOutcome.FAILED]
            )
            return {
                "latency": {
                    name.value: summary.snapshot()
                    for name, summary in self._latencies.items()
                },
                "counters": {name.value: self._counts[name] for name in RuntimeCounter},
                "runs": {
                    **{name.value: self._outcomes[name] for name in RunOutcome},
                    "success_rate": (
                        round(self._outcomes[RunOutcome.SUCCEEDED] / completed, 4)
                        if completed
                        else None
                    ),
                    "failures_by_code": dict(self._failures),
                },
            }

    async def sample_loop_lag(self, *, interval: float = 1.0) -> None:
        """Sample timer lateness without starting a new task for each sample."""
        loop = asyncio.get_running_loop()
        while True:
            deadline = loop.time() + interval
            await asyncio.sleep(interval)
            self.observe(Latency.EVENT_LOOP, (loop.time() - deadline) * 1000)


def _opaque_id(value: str) -> str:
    return blake2s(value.encode("utf-8"), key=_ID_KEY, digest_size=12).hexdigest()


@dataclass(frozen=True)
class RunTrace:
    trace_id: str
    run_id: str
    account_id: str
    task_id: str
    workflow_revision: str | None = None

    @classmethod
    def for_task(cls, run_id: str | None, account: str, task: str) -> RunTrace:
        trace_id = uuid.uuid4().hex
        safe_run_id = (
            run_id
            if run_id and _RUN_ID.fullmatch(run_id)
            else _opaque_id(run_id)
            if run_id
            else trace_id
        )
        return cls(trace_id, safe_run_id, _opaque_id(account), _opaque_id(task))


run_trace: ContextVar[RunTrace | None] = ContextVar("runtime_run_trace", default=None)


def log_runtime_event(
    event: str,
    status: str,
    *,
    failure_code: str | None = None,
    node_id: str | None = None,
    attempt: int | None = None,
    event_id: str | None = None,
    worker_id: str | None = None,
    level: int = logging.INFO,
) -> None:
    """Emit a JSON record with correlation data and no arbitrary payloads."""
    trace = run_trace.get()
    if trace is None or not logger.isEnabledFor(level):
        return
    fields = {
        **asdict(trace),
        "event": event,
        "status": status,
        "node_id": _opaque_id(node_id) if node_id else None,
        "attempt": attempt,
        "event_id": event_id,
        "worker_id": _opaque_id(worker_id) if worker_id else None,
        "failure_code": failure_code,
    }
    logger.log(level, json.dumps(fields, separators=(",", ":")))
