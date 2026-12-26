"""Dedicated thread-pool executor for off-loop durable persistence I/O.

Keeps synchronous SQLite / UnitOfWork operations (and their bounded busy-retry
sleeps) strictly off the asyncio event loop thread while staying free of any
reverse imports on ``backend/``.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional, TypeVar

T = TypeVar("T")

_EXECUTOR_LOCK = threading.Lock()
_DURABLE_EXECUTOR: Optional[ThreadPoolExecutor] = None
_DURABLE_MAX_WORKERS = 2


def get_durable_executor() -> ThreadPoolExecutor:
    """Return (lazily creating) the module-level durable persistence executor."""
    global _DURABLE_EXECUTOR
    with _EXECUTOR_LOCK:
        if _DURABLE_EXECUTOR is None:
            _DURABLE_EXECUTOR = ThreadPoolExecutor(
                max_workers=_DURABLE_MAX_WORKERS,
                thread_name_prefix="durable-db",
            )
        return _DURABLE_EXECUTOR


def is_durable_executor_running() -> bool:
    """Return True if the durable persistence executor is currently active."""
    with _EXECUTOR_LOCK:
        return _DURABLE_EXECUTOR is not None


async def run_durable_io(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute a synchronous durable persistence callable on the dedicated pool."""
    loop = asyncio.get_running_loop()
    executor = get_durable_executor()
    call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else fn
    return await loop.run_in_executor(executor, call)


def shutdown_durable_executor(*, wait: bool = True) -> bool:
    """Drain and shut down the durable persistence executor if initialized.

    Subsequent calls to :func:`run_durable_io` will lazily recreate a fresh
    executor so single-process multi-lifespan test runs continue working.
    """
    global _DURABLE_EXECUTOR
    with _EXECUTOR_LOCK:
        executor = _DURABLE_EXECUTOR
        _DURABLE_EXECUTOR = None
    if executor is None:
        return False
    executor.shutdown(wait=wait)
    return True


async def aclose_durable_executor(*, wait: bool = True) -> bool:
    """Asynchronously drain and shut down the durable persistence executor."""
    global _DURABLE_EXECUTOR
    with _EXECUTOR_LOCK:
        executor = _DURABLE_EXECUTOR
        _DURABLE_EXECUTOR = None
    if executor is None:
        return False
    await asyncio.to_thread(executor.shutdown, wait=wait)
    return True
