"""Per-account rate limiting, FloodWait cooldown isolation, and anti-amplification retry policy."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Optional, TypeVar

from tg_signer.runtime.errors import ErrorCategory, ErrorClassification, ErrorClassifier

T = TypeVar("T")


class FloodWaitActiveError(RuntimeError):
    """Raised when an account is in active FloodWait cooldown so other accounts stay unblocked."""

    failure_code = "telegram_flood_wait"
    retryable = True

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
        self.value = self.retry_after_seconds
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
        self._sleep = sleep_fn
        self._classifier = ErrorClassifier()
        self._cooldown_until: Dict[str, float] = {}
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

    def clear_cooldown(self, account_name: str) -> None:
        self._cooldown_until.pop(account_name, None)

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

    async def execute(
        self,
        account_name: str,
        fn: Callable[[], Awaitable[T]],
        *,
        allow_retry: bool = True,
    ) -> T:
        """Execute an operation under per-account cooldown & bounded single-layer retry."""
        self.ensure_not_cooling_down(account_name)
        budget = self.get_account_budget(account_name)
        max_attempts = 1 + (budget.max_gateway_retries if allow_retry else 0)
        acct_stats = self._stats.setdefault(
            account_name, {"flood_waits": 0, "retries": 0, "rejected_cooldown": 0}
        )

        for attempt in range(1, max_attempts + 1):
            try:
                return await fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                cls_info = self.classify_error(exc)
                if cls_info.category == ErrorCategory.FLOOD_WAIT:
                    wait_sec = cls_info.retry_after_seconds or 1.0
                    until = self.record_flood_wait(account_name, wait_sec)
                    if (
                        allow_retry
                        and attempt < max_attempts
                        and wait_sec <= budget.inline_flood_wait_cap_seconds
                    ):
                        acct_stats["retries"] += 1
                        await self._sleep(wait_sec)
                        self.clear_cooldown(account_name)
                        continue
                    err = FloodWaitActiveError(
                        account_name,
                        retry_after_seconds=wait_sec,
                        cooldown_until=until,
                    )
                    err.gateway_retried = True  # type: ignore[attr-defined]
                    raise err from exc

                if (
                    allow_retry
                    and cls_info.retryable
                    and cls_info.category
                    in {ErrorCategory.TRANSIENT_NETWORK, ErrorCategory.TIMEOUT}
                    and attempt < max_attempts
                ):
                    acct_stats["retries"] += 1
                    await self._sleep(budget.base_backoff_seconds * attempt)
                    continue

                try:
                    exc.gateway_retried = True
                    exc.error_classification = cls_info
                except Exception:
                    pass
                raise
        raise RuntimeError("unreachable")  # pragma: no cover
