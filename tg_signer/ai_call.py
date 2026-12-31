"""Shared AI action deadlines and content-free attempt diagnostics."""

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import ParamSpec, TypeVar

import httpx

from tg_signer.ai_protocols import AIResponseTruncatedError
from tg_signer.utils import read_positive_float_env

_P = ParamSpec("_P")
_T = TypeVar("_T")
_deadline: ContextVar[float | None] = ContextVar("ai_deadline", default=None)
_attempts: ContextVar[list[str] | None] = ContextVar("ai_attempts", default=None)
logger = logging.getLogger(__name__)


class AIActionBudgetExceeded(TimeoutError):
    def __init__(self) -> None:
        super().__init__("AI 动作总时限耗尽 (AI_BUDGET_EXHAUSTED)")


def remaining_ai_time(limit: float) -> float:
    deadline = _deadline.get()
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AIActionBudgetExceeded()
    return min(limit, remaining)


def bounded_ai_action(fn: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    @wraps(fn)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        if _deadline.get() is not None:
            return await fn(*args, **kwargs)
        timeout = read_positive_float_env("SIGN_TASK_AI_ACTION_TIMEOUT", 60.0, 10.0)
        if not math.isfinite(timeout):
            timeout = 60.0
        token = _deadline.set(time.monotonic() + timeout)
        # asyncio.wait_for also covers preparation and any waits outside the transport.
        task = asyncio.ensure_future(fn(*args, **kwargs))
        try:
            return await asyncio.wait_for(task, timeout=timeout)
        except asyncio.TimeoutError:
            if task.cancelled():
                raise AIActionBudgetExceeded() from None
            raise
        finally:
            _deadline.reset(token)

    return run


@contextmanager
def capture_ai_attempts() -> Iterator[list[str]]:
    attempts: list[str] = []
    token = _attempts.set(attempts)
    try:
        yield attempts
    finally:
        _attempts.reset(token)


def ai_failure_code(exc: Exception) -> str:
    if isinstance(exc, AIActionBudgetExceeded):
        return "AI_BUDGET_EXHAUSTED"
    status = getattr(exc, "status_code", None)
    if type(status) is int and 100 <= status <= 599:
        return f"HTTP_{status}"
    category = getattr(exc, "category", None)
    if category in ("timeout", "network", "invalid_json", "empty_answer", "api_error"):
        return f"AI_{category.upper()}"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return "AI_TIMEOUT"
    if isinstance(exc, httpx.RequestError):
        return "AI_NETWORK"
    if isinstance(exc.__cause__, (httpx.TimeoutException, httpx.RequestError)):
        return ai_failure_code(exc.__cause__)
    if isinstance(exc, AIResponseTruncatedError):
        return "AI_OUTPUT_TRUNCATED"
    return type(exc).__name__


def _label(value: str) -> str:
    return re.sub(r"[^\w.@/:-]", "_", str(value))[:100]


async def run_ai_attempt(
    node: str,
    model: str,
    timeout: float,
    call: Callable[[float], Awaitable[_T]],
) -> _T:
    budget = remaining_ai_time(timeout)
    started = time.monotonic()
    code = "OK"
    try:
        return await asyncio.wait_for(call(budget), timeout=budget)
    except asyncio.CancelledError:
        code = "AI_CANCELLED"
        raise
    except Exception as exc:
        code = ai_failure_code(exc)
        raise
    finally:
        elapsed = (time.monotonic() - started) * 1000
        record = f"node={_label(node)} model={_label(model)} elapsed_ms={elapsed:.0f} reason={code}"
        attempts = _attempts.get()
        if attempts is not None:
            attempts.append(record)
        logger.log(
            logging.DEBUG if code == "OK" else logging.WARNING, "AI 尝试 | %s", record
        )


def ai_attempt_summary(attempts: list[str]) -> str:
    return f"attempts={len(attempts)}" + (
        " | " + " → ".join(attempts[-5:]) if attempts else ""
    )
