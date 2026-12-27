"""Per-account rate limiting, FloodWait cooldown isolation, and anti-amplification retry policy."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Optional, TypeVar

from tg_signer.core.kurigram_compat import managed_rpc_scope
from tg_signer.runtime.errors import ErrorCategory, ErrorClassification, ErrorClassifier

T = TypeVar("T")

# 与既有任务日志同源：子 logger 会传播到 "tg-signer" 的 TaskLogHandler。
logger = logging.getLogger("tg-signer.gateway")


_HELD_WRITE_ACTORS: ContextVar[frozenset[asyncio.Lock]] = ContextVar(
    "gateway_held_write_actors", default=frozenset()
)


class ActorReentrancyError(RuntimeError):
    """Raised when a coroutine attempts to re-enter the same AccountActor write lock."""

    non_retryable = True
    failure_code = "actor_write_reentrancy"


class FloodWaitActiveError(RuntimeError):
    """Raised when an account is in active FloodWait cooldown so other accounts stay unblocked."""

    failure_code = "telegram_flood_wait"
    retryable = True
    gateway_retried = True

    def __init__(
        self,
        account_name: str,
        retry_after_seconds: float,
        cooldown_until: float,
    ) -> None:
        super().__init__(
            f"Account '{account_name}' is in FloodWait cooldown for "
            f"{retry_after_seconds:.2f}s"
        )
        self.account_name = account_name
        self.retry_after_seconds = float(retry_after_seconds)
        # 既有 FloodWait 解析链（tg_signer.utils / flow_adapter）按整数
        # ``value`` 识别等待秒数；向上取整避免提前重试撞冷却。
        self.value = int(math.ceil(self.retry_after_seconds))
        self.cooldown_until = float(cooldown_until)


@dataclass(frozen=True)
class AccountRateBudget:
    """Per-account concurrency and retry budget preventing multi-layer amplification."""

    max_concurrent_reads: int = 4
    max_gateway_retries: int = 1
    inline_flood_wait_cap_seconds: float = 5.0
    base_backoff_seconds: float = 0.2


class RateLimitManager:
    """Centralized per-account FloodWait cooldown, error classification, and retry control.

    - FloodWait on account A ONLY puts account A into cooldown; account B is unaffected.
    - Enforces single-layer bounded retry at the gateway boundary and stamps exceptions
      with ``gateway_retried=True`` so upper node/task layers avoid multiplicative retries.
    """

    def __init__(
        self,
        *,
        default_budget: Optional[AccountRateBudget] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._default_budget = default_budget or AccountRateBudget()
        self._clock = clock
        self._next_unbound_warning: dict[str, float] = {}
        self._sleep = sleep_fn
        self._classifier = ErrorClassifier()
        self._cooldown_until: Dict[str, float] = {}
        self._write_locks: dict[str, asyncio.Lock] = {}
        self._account_budgets: Dict[str, AccountRateBudget] = {}
        self._stats: Dict[str, Dict[str, int]] = {}

    def set_account_budget(self, account_name: str, budget: AccountRateBudget) -> None:
        self._account_budgets[account_name] = budget

    def get_account_budget(self, account_name: str) -> AccountRateBudget:
        return self._account_budgets.get(account_name, self._default_budget)

    def classify_error(self, exc: BaseException) -> ErrorClassification:
        return self._classifier.classify(exc)

    def record_flood_wait(self, account_name: str, wait_seconds: float) -> float:
        wait = max(0.0, float(wait_seconds))
        until = self._clock() + wait
        prev = self._cooldown_until.get(account_name, 0.0)
        effective_until = max(prev, until)
        self._cooldown_until[account_name] = effective_until
        acct_stats = self._stats.setdefault(
            account_name, {"flood_waits": 0, "retries": 0, "rejected_cooldown": 0}
        )
        acct_stats["flood_waits"] += 1
        return effective_until

    def remaining_cooldown(self, account_name: str) -> float:
        until = self._cooldown_until.get(account_name)
        if until is None:
            return 0.0
        rem = until - self._clock()
        if rem <= 0.0:
            self._cooldown_until.pop(account_name, None)
            return 0.0
        return rem

    def clear_cooldown(
        self,
        account_name: str,
        *,
        expected_until: Optional[float] = None,
    ) -> None:
        if expected_until is not None:
            current = self._cooldown_until.get(account_name)
            if current is None or current > expected_until:
                return
        self._cooldown_until.pop(account_name, None)

    def invalidate_account(self, account_name: str) -> None:
        """账号删除或改名时回收冷却、预算覆盖与累计统计条目。"""
        self._cooldown_until.pop(account_name, None)
        self._account_budgets.pop(account_name, None)
        self._stats.pop(account_name, None)

    def get_stats(self, account_name: str) -> Dict[str, int]:
        return dict(
            self._stats.get(
                account_name, {"flood_waits": 0, "retries": 0, "rejected_cooldown": 0}
            )
        )

    def ensure_not_cooling_down(self, account_name: str) -> None:
        rem = self.remaining_cooldown(account_name)
        if rem > 0.0:
            acct_stats = self._stats.setdefault(
                account_name, {"flood_waits": 0, "retries": 0, "rejected_cooldown": 0}
            )
            acct_stats["rejected_cooldown"] += 1
            raise FloodWaitActiveError(
                account_name,
                retry_after_seconds=rem,
                cooldown_until=self._cooldown_until[account_name],
            )

    def write_lock(self, account_name: str) -> asyncio.Lock:
        if account_name not in self._write_locks:
            self._write_locks[account_name] = asyncio.Lock()
        return self._write_locks[account_name]

    async def execute_unbound(self, account_name, callback, *, write=True, **options):
        """绑定缺失时仍与 Actor 共享单次写锁及冷却。"""

        now = self._clock()
        if now >= self._next_unbound_warning.get(account_name, 0):
            logger.warning("Gateway 未绑定，使用账号限流: account=%s", account_name)
            self._next_unbound_warning[account_name] = now + 60

        async def invoke():
            with managed_rpc_scope():
                return await callback()

        if not write:
            return await self.execute(account_name, invoke, **options)

        lock = self.write_lock(account_name)
        held = _HELD_WRITE_ACTORS.get()
        if lock in held:
            raise ActorReentrancyError(
                f"Reentrant write detected on account '{account_name}'"
            )

        async def attempt():
            async with lock:
                self.ensure_not_cooling_down(account_name)
                token = _HELD_WRITE_ACTORS.set(held | {lock})
                try:
                    return await invoke()
                finally:
                    _HELD_WRITE_ACTORS.reset(token)

        return await self.execute(account_name, attempt, **options)

    async def execute(
        self,
        account_name: str,
        fn: Callable[[], Awaitable[T]],
        *,
        allow_retry: bool = True,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
        inline_flood_wait_cap_seconds: Optional[float] = None,
    ) -> T:
        """Execute an operation under per-account cooldown & bounded single-layer retry.

        ``max_attempts`` 允许调用方收紧总尝试次数（例如既有 ``call_with_retry``
        的 ``max_retries``），但不会放大账号默认重试预算。
        """
        budget = self.get_account_budget(account_name)
        attempts = 1 + (budget.max_gateway_retries if allow_retry else 0)
        if max_attempts is not None:
            attempts = min(attempts, max(1, int(max_attempts)))
        max_attempts = attempts
        flood_wait_cap = budget.inline_flood_wait_cap_seconds
        if inline_flood_wait_cap_seconds is not None:
            flood_wait_cap = min(flood_wait_cap, inline_flood_wait_cap_seconds)
        acct_stats = self._stats.setdefault(
            account_name, {"flood_waits": 0, "retries": 0, "rejected_cooldown": 0}
        )

        for attempt in range(1, max_attempts + 1):
            self.ensure_not_cooling_down(account_name)
            try:
                return await fn()
            except (asyncio.CancelledError, FloodWaitActiveError):
                raise
            except Exception as exc:
                if getattr(exc, "gateway_retried", False):
                    raise
                cls_info = self.classify_error(exc)
                if cls_info.category == ErrorCategory.FLOOD_WAIT:
                    wait_sec = cls_info.retry_after_seconds or 1.0
                    until = self.record_flood_wait(account_name, wait_sec)
                    cooldown = max(wait_sec, until - self._clock())
                    if (
                        allow_retry
                        and cls_info.retryable
                        and attempt < max_attempts
                        and cooldown <= flood_wait_cap
                    ):
                        acct_stats["retries"] += 1
                        logger.warning(
                            "账号 %s 触发 FloodWait，%ss 后重试 (%s/%s)",
                            account_name,
                            int(cooldown),
                            attempt,
                            max_attempts,
                        )
                        await self._run_retry_hook(on_retry)
                        await self._sleep(cooldown)
                        self.clear_cooldown(account_name, expected_until=until)
                        continue
                    logger.warning(
                        "账号 %s 触发 FloodWait (%ss)，进入冷却并交由上层失败分类",
                        account_name,
                        int(wait_sec),
                    )
                    raise FloodWaitActiveError(
                        account_name,
                        retry_after_seconds=cooldown,
                        cooldown_until=until,
                    ) from exc

                if (
                    allow_retry
                    and cls_info.retryable
                    and cls_info.category
                    in {ErrorCategory.TRANSIENT_NETWORK, ErrorCategory.TIMEOUT}
                    and attempt < max_attempts
                ):
                    acct_stats["retries"] += 1
                    # 与既有 call_with_retry 一致的指数退避（1/2/4… 秒，±20% 抖动）
                    base = budget.base_backoff_seconds * (2 ** (attempt - 1))
                    delay = min(8.0, base)
                    if delay > 0:
                        delay = round(delay * random.uniform(0.8, 1.2), 2)
                    logger.warning(
                        "账号 %s 操作暂时失败，%ss 后重试 (%s/%s): %s",
                        account_name,
                        delay,
                        attempt,
                        max_attempts,
                        type(exc).__name__,
                    )
                    await self._run_retry_hook(on_retry)
                    await self._sleep(delay)
                    continue

                try:
                    exc.gateway_retried = True
                    exc.error_classification = cls_info
                    if not cls_info.retryable:
                        exc.non_retryable = True
                except Exception:
                    pass
                raise
        raise RuntimeError("unreachable")  # pragma: no cover

    @staticmethod
    async def _run_retry_hook(
        on_retry: Optional[Callable[[], Awaitable[None]]],
    ) -> None:
        """重试前执行调用方提供的重连钩子；失败不阻断重试预算。"""
        if on_retry is None:
            return
        try:
            await on_retry()
        except Exception:  # noqa: BLE001 - 与既有 call_with_retry 一致：重连失败仅降级
            pass
