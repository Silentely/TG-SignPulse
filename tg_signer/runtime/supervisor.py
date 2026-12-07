from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("tg_signer.runtime.supervisor")


@dataclass
class SupervisedTaskInfo:
    name: str
    group: str
    started_at: float
    task: asyncio.Task[Any]
    metadata: Dict[str, Any] = field(default_factory=dict)


class TaskSupervisor:
    """Central supervisor for background asyncio tasks.

    Provides named registration, duplicate-key protection, automatic exception
    logging, identity-checked unregistration, group/name cancellation, and
    graceful shutdown draining.
    """

    def __init__(self, *, name: str = "default") -> None:
        self._name = name
        self._tasks: Dict[str, SupervisedTaskInfo] = {}
        self._seq = 0
        self._closing = False

    @property
    def is_closing(self) -> bool:
        return self._closing

    def active_count(self, *, group: Optional[str] = None) -> int:
        return sum(
            1
            for info in self._tasks.values()
            if not info.task.done() and (group is None or info.group == group)
        )

    def snapshot(self) -> List[Dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "name": info.name,
                "group": info.group,
                "done": info.task.done(),
                "cancelled": info.task.cancelled(),
                "age_seconds": round(max(0.0, now - info.started_at), 3),
            }
            for info in self._tasks.values()
        ]

    def spawn(
        self,
        awaitable: Awaitable[Any],
        *,
        name: Optional[str] = None,
        group: str = "default",
        replace_existing: bool = False,
        on_done: Optional[Callable[[asyncio.Task[Any]], None]] = None,
        task_logger: Optional[logging.Logger] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> asyncio.Task[Any]:
        """Spawn and supervise a background asyncio task."""
        if self._closing:
            # Avoid unawaited coroutine warning when rejecting during shutdown.
            close_fn = getattr(awaitable, "close", None)
            if callable(close_fn):
                close_fn()
            raise RuntimeError(
                f"TaskSupervisor '{self._name}' is shutting down; cannot spawn '{name or group}'"
            )

        if name is None:
            self._seq += 1
            task_name = f"{group}-{self._seq}"
        else:
            task_name = name

        existing = self._tasks.get(task_name)
        if existing is not None and not existing.task.done():
            if not replace_existing:
                close_fn = getattr(awaitable, "close", None)
                if callable(close_fn):
                    close_fn()
                raise ValueError(f"Supervised task '{task_name}' is already running")
            existing.task.cancel()

        task = asyncio.create_task(awaitable, name=task_name)
        info = SupervisedTaskInfo(
            name=task_name,
            group=group,
            started_at=time.monotonic(),
            task=task,
            metadata=dict(metadata or {}),
        )
        self._tasks[task_name] = info
        log = task_logger or logger

        def _finalize(completed: asyncio.Task[Any]) -> None:
            current = self._tasks.get(task_name)
            if current is not None and current.task is completed:
                self._tasks.pop(task_name, None)

            if on_done is not None:
                try:
                    on_done(completed)
                except Exception:
                    log.exception(
                        "Supervised task '%s' on_done callback failed", task_name
                    )

            if completed.cancelled():
                return
            try:
                exc = completed.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                log.error(
                    "Supervised task '%s' failed: %s",
                    task_name,
                    exc,
                    exc_info=exc,
                )

        task.add_done_callback(_finalize)
        return task

    def get(self, name: str) -> Optional[asyncio.Task[Any]]:
        info = self._tasks.get(name)
        return info.task if info is not None else None

    def cancel(self, name: str) -> bool:
        info = self._tasks.get(name)
        if info is None or info.task.done():
            return False
        info.task.cancel()
        return True

    def cancel_group(self, group: str) -> int:
        count = 0
        for info in list(self._tasks.values()):
            if info.group == group and not info.task.done():
                info.task.cancel()
                count += 1
        return count

    async def shutdown(self, *, timeout: float = 10.0) -> Dict[str, int]:
        """Stop accepting new tasks, cancel active ones, and wait up to timeout."""
        self._closing = True
        pending = [
            info.task for info in list(self._tasks.values()) if not info.task.done()
        ]
        if not pending:
            return {"cancelled": 0, "remaining": 0}

        for task in pending:
            task.cancel()

        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout,
            )

        still_running = sum(1 for task in pending if not task.done())
        return {"cancelled": len(pending), "remaining": still_running}

    def reset(self) -> None:
        """Reset closing flag for tests or re-initialization after clean shutdown."""
        self._closing = False
        self._tasks.clear()
