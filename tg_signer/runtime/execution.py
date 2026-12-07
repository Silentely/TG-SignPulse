from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from tg_signer.runtime.cancellation import CancellationToken


class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass
class ExecutionContext:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    account_name: str = ""
    task_name: str = ""
    trigger_source: str = "manual"
    attempt: int = 1
    cancellation: CancellationToken = field(default_factory=CancellationToken)
    started_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def task_key(self) -> Tuple[str, str]:
        return (self.account_name, self.task_name)


@dataclass
class RunHandle:
    context: ExecutionContext
    task: Optional[asyncio.Task[Any]] = None
    status: RunStatus = RunStatus.PENDING
    failure_code: Optional[str] = None
    finished_at: Optional[float] = None


class RunManager:
    """Tracks active automation runs, concurrency counts, and safe cancellation."""

    def __init__(self) -> None:
        self._by_run_id: Dict[str, RunHandle] = {}
        self._by_key: Dict[Tuple[str, str], RunHandle] = {}

    def register(
        self,
        context: ExecutionContext,
        task: Optional[asyncio.Task[Any]] = None,
    ) -> RunHandle:
        handle = RunHandle(context=context, task=task, status=RunStatus.RUNNING)
        if task is not None:
            context.cancellation.bind_task(task)
        self._by_run_id[context.run_id] = handle
        self._by_key[context.task_key] = handle
        return handle

    def get_by_run_id(self, run_id: str) -> Optional[RunHandle]:
        return self._by_run_id.get(run_id)

    def get_by_key(self, task_key: Tuple[str, str]) -> Optional[RunHandle]:
        return self._by_key.get(task_key)

    def complete(
        self,
        run_id: str,
        *,
        status: RunStatus,
        failure_code: Optional[str] = None,
        expected_task: Optional[asyncio.Task[Any]] = None,
    ) -> bool:
        handle = self._by_run_id.get(run_id)
        if handle is None:
            return False
        if expected_task is not None and handle.task is not expected_task:
            return False
        handle.status = status
        handle.failure_code = failure_code
        handle.finished_at = time.time()
        self._by_run_id.pop(run_id, None)
        if self._by_key.get(handle.context.task_key) is handle:
            self._by_key.pop(handle.context.task_key, None)
        return True

    def unregister_by_key(
        self,
        task_key: Tuple[str, str],
        expected_task: Optional[asyncio.Task[Any]] = None,
    ) -> bool:
        handle = self._by_key.get(task_key)
        if handle is None:
            return False
        if expected_task is not None and handle.task is not expected_task:
            return False
        self._by_key.pop(task_key, None)
        self._by_run_id.pop(handle.context.run_id, None)
        return True

    def cancel_by_key(
        self, task_key: Tuple[str, str], *, reason: str = "user_cancelled"
    ) -> bool:
        handle = self._by_key.get(task_key)
        if handle is None:
            return False
        handle.context.cancellation.cancel(reason)
        if handle.task is not None and not handle.task.done():
            handle.task.cancel()
        handle.status = RunStatus.CANCELLED
        return True

    def cancel_by_run_id(self, run_id: str, *, reason: str = "user_cancelled") -> bool:
        handle = self._by_run_id.get(run_id)
        if handle is None:
            return False
        return self.cancel_by_key(handle.context.task_key, reason=reason)

    def active_runs(self) -> List[RunHandle]:
        return list(self._by_run_id.values())

    def active_count_for_account(self, account_name: str) -> int:
        return sum(
            1
            for h in self._by_run_id.values()
            if h.context.account_name == account_name
            and (h.task is None or not h.task.done())
        )

    def snapshot(self) -> Dict[str, Any]:
        active = self.active_runs()
        return {
            "active_count": len(active),
            "runs": [
                {
                    "run_id": h.context.run_id,
                    "account_name": h.context.account_name,
                    "task_name": h.context.task_name,
                    "status": h.status.value,
                    "trigger_source": h.context.trigger_source,
                    "attempt": h.context.attempt,
                }
                for h in active
            ],
        }
