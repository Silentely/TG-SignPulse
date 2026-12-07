from __future__ import annotations

import asyncio
import logging
from typing import Callable, Optional

logger = logging.getLogger("tg_signer.runtime.cancellation")


class CancellationToken:
    """Cooperative cancellation primitive with parent-child propagation."""

    def __init__(self, *, parent: Optional["CancellationToken"] = None) -> None:
        self._cancelled = False
        self._reason: str = ""
        self._event: Optional[asyncio.Event] = None
        self._callbacks: list[Callable[[str], None]] = []
        self._children: list["CancellationToken"] = []
        self._tasks: set[asyncio.Task] = set()
        if parent is not None:
            if parent.is_cancelled:
                self.cancel(parent.reason)
            else:
                parent._children.append(self)

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str:
        return self._reason

    def cancel(self, reason: str = "cancelled") -> bool:
        """Mark token cancelled and notify bound callbacks, tasks, and children."""
        if self._cancelled:
            return False
        self._cancelled = True
        self._reason = reason or "cancelled"
        if self._event is not None:
            self._event.set()

        for task in list(self._tasks):
            if not task.done():
                task.cancel()

        for cb in list(self._callbacks):
            try:
                cb(self._reason)
            except Exception:
                logger.exception("CancellationToken callback failed")

        for child in list(self._children):
            child.cancel(self._reason)
        return True

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError(self._reason or "cancelled")

    async def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait until cancelled or timeout expires. Returns True if cancelled."""
        if self._cancelled:
            return True
        if self._event is None:
            self._event = asyncio.Event()
        if timeout is None:
            await self._event.wait()
            return True
        try:
            await asyncio.wait_for(self._event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def add_callback(self, callback: Callable[[str], None]) -> None:
        if self._cancelled:
            try:
                callback(self._reason)
            except Exception:
                logger.exception("CancellationToken immediate callback failed")
            return
        self._callbacks.append(callback)

    def bind_task(self, task: asyncio.Task) -> None:
        """Bind an asyncio.Task so cancelling this token cancels the task."""
        if self._cancelled:
            if not task.done():
                task.cancel()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def create_child(self) -> "CancellationToken":
        return CancellationToken(parent=self)
