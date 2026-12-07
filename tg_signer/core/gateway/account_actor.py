"""AccountActor with explicit session ownership, write serialization, bounded read concurrency, and leases."""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional, Set, TypeVar

from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec
from tg_signer.core.gateway.rate_limit import AccountRateBudget, RateLimitManager
from tg_signer.runtime.errors import ErrorCategory

T = TypeVar("T")

_HELD_WRITE_ACTORS: ContextVar[frozenset[str]] = ContextVar(
    "gateway_held_write_actors", default=frozenset()
)


class ActorReentrancyError(RuntimeError):
    """Raised when a coroutine attempts to re-enter the same AccountActor write lock."""

    non_retryable = True
    failure_code = "actor_write_reentrancy"


class ConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    SESSION_INVALID = "session_invalid"
    CLOSED = "closed"


@dataclass(frozen=True)
class ActorHealth:
    actor_key: str
    account_name: str
    mode: str
    connection_state: ConnectionState
    config_fingerprint: str
    active_leases: int
    remaining_cooldown_seconds: float
    last_activity_at: float
    last_error: Optional[str] = None


@dataclass
class ExecutionLease:
    actor_key: str
    owner_id: str
    acquired_at: float = field(default_factory=time.monotonic)


class AccountActor:
    """Per-account-mode actor owning session lifecycle, write serialization, and read budget.

    Concurrency guarantees:
    - Conflicting write operations on the same actor are serialized via ``_write_lock``.
    - Read-only operations run with bounded concurrency via ``_read_sem`` and never
      acquire ``_write_lock``.
    - Re-entering the same actor's write lock from the same coroutine raises
      ``ActorReentrancyError`` immediately instead of deadlocking.
    - Waiting for incoming messages must NOT hold ``_write_lock``.
    """

    def __init__(
        self,
        *,
        actor_key: str,
        spec: AccountClientSpec,
        rate_limiter: RateLimitManager,
        client_factory: Callable[[AccountClientSpec], Any],
        client_closer: Callable[[Any], Awaitable[None]],
        budget: Optional[AccountRateBudget] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.actor_key = actor_key
        self.spec = spec
        self.account_name = spec.account_name
        self.mode = "memory" if spec.in_memory else "file"
        self.config_fingerprint = spec.config_fingerprint()
        self._rate_limiter = rate_limiter
        self._client_factory = client_factory
        self._client_closer = client_closer
        self._budget = budget or rate_limiter.get_account_budget(spec.account_name)
        self._clock = clock

        self._connection_state = ConnectionState.DISCONNECTED
        self._client: Optional[Any] = None
        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._read_sem = asyncio.Semaphore(max(1, self._budget.max_concurrent_reads))
        self._leases: Dict[str, ExecutionLease] = {}
        self._subscriptions: Set[str] = set()
        self._last_activity_at: float = clock()
        self._last_error: Optional[str] = None

    @property
    def connection_state(self) -> ConnectionState:
        return self._connection_state

    @property
    def active_lease_count(self) -> int:
        return len(self._leases)

    @property
    def last_activity_at(self) -> float:
        return self._last_activity_at

    def touch(self) -> None:
        self._last_activity_at = self._clock()

    def acquire_lease(self, owner_id: str) -> ExecutionLease:
        lease = self._leases.get(owner_id)
        if lease is None:
            lease = ExecutionLease(
                actor_key=self.actor_key,
                owner_id=owner_id,
                acquired_at=self._clock(),
            )
            self._leases[owner_id] = lease
        self.touch()
        return lease

    def release_lease(self, owner_id: str) -> bool:
        removed = self._leases.pop(owner_id, None) is not None
        self.touch()
        return removed

    def register_subscription(self, subscription_id: str) -> None:
        self._subscriptions.add(subscription_id)
        self.touch()

    def unregister_subscription(self, subscription_id: str) -> None:
        self._subscriptions.discard(subscription_id)
        self.touch()

    @property
    def subscription_count(self) -> int:
        return len(self._subscriptions)

    def is_idle(self, idle_ttl_seconds: float) -> bool:
        if self._leases or self._subscriptions:
            return False
        if self._write_lock.locked():
            return False
        return (self._clock() - self._last_activity_at) >= float(idle_ttl_seconds)

    def mark_session_invalid(self, reason: str = "session_invalid") -> None:
        self._connection_state = ConnectionState.SESSION_INVALID
        self._last_error = reason
        self.touch()

    async def ensure_connected(self) -> Any:
        if self._connection_state == ConnectionState.SESSION_INVALID:
            raise ConnectionError(
                f"Account '{self.account_name}' session is invalid: {self._last_error or 'relogin required'}"
            )
        if self._connection_state == ConnectionState.CLOSED:
            raise ConnectionError(f"AccountActor '{self.actor_key}' is closed")

        async with self._connect_lock:
            if (
                self._client is not None
                and self._connection_state == ConnectionState.CONNECTED
            ):
                return self._client
            self._connection_state = ConnectionState.CONNECTING
            try:
                client = self._client_factory(self.spec)
                if hasattr(client, "connect") and not getattr(
                    client, "is_connected", False
                ):
                    res = client.connect()
                    if asyncio.iscoroutine(res):
                        await res
                self._client = client
                self._connection_state = ConnectionState.CONNECTED
                self._last_error = None
                self.touch()
                return client
            except Exception as exc:
                cls_info = self._rate_limiter.classify_error(exc)
                self._last_error = str(exc)
                if cls_info.category == ErrorCategory.SESSION_INVALID:
                    self._connection_state = ConnectionState.SESSION_INVALID
                else:
                    self._connection_state = ConnectionState.DISCONNECTED
                raise

    async def reconnect(self) -> Any:
        async with self._connect_lock:
            self._connection_state = ConnectionState.RECONNECTING
            if self._client is not None:
                try:
                    await self._client_closer(self._client)
                except Exception:
                    pass
                self._client = None
            self._connection_state = ConnectionState.DISCONNECTED
        return await self.ensure_connected()

    async def execute_write(
        self,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = False,
    ) -> T:
        """Serialize conflicting write operations for this account without self-deadlock."""
        held = _HELD_WRITE_ACTORS.get()
        if self.actor_key in held:
            raise ActorReentrancyError(
                f"Reentrant write detected on AccountActor '{self.actor_key}'"
            )

        self._rate_limiter.ensure_not_cooling_down(self.account_name)
        async with self._write_lock:
            token = _HELD_WRITE_ACTORS.set(held | {self.actor_key})
            try:
                client = await self.ensure_connected()
                self.touch()
                return await self._rate_limiter.execute(
                    self.account_name,
                    lambda: fn(client),
                    allow_retry=allow_retry,
                )
            except Exception as exc:
                cls_info = self._rate_limiter.classify_error(exc)
                self._last_error = str(exc)
                if cls_info.category == ErrorCategory.SESSION_INVALID:
                    self._connection_state = ConnectionState.SESSION_INVALID
                raise
            finally:
                _HELD_WRITE_ACTORS.reset(token)
                self.touch()

    async def execute_read(
        self,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = True,
    ) -> T:
        """Execute read-only operation with bounded concurrency (never takes _write_lock)."""
        self._rate_limiter.ensure_not_cooling_down(self.account_name)
        async with self._read_sem:
            client = await self.ensure_connected()
            self.touch()
            try:
                return await self._rate_limiter.execute(
                    self.account_name,
                    lambda: fn(client),
                    allow_retry=allow_retry,
                )
            except Exception as exc:
                cls_info = self._rate_limiter.classify_error(exc)
                self._last_error = str(exc)
                if cls_info.category == ErrorCategory.SESSION_INVALID:
                    self._connection_state = ConnectionState.SESSION_INVALID
                raise
            finally:
                self.touch()

    def health(self) -> ActorHealth:
        return ActorHealth(
            actor_key=self.actor_key,
            account_name=self.account_name,
            mode=self.mode,
            connection_state=self._connection_state,
            config_fingerprint=self.config_fingerprint,
            active_leases=len(self._leases),
            remaining_cooldown_seconds=self._rate_limiter.remaining_cooldown(
                self.account_name
            ),
            last_activity_at=self._last_activity_at,
            last_error=self._last_error,
        )

    async def close(self) -> None:
        async with self._connect_lock:
            self._connection_state = ConnectionState.CLOSED
            if self._client is not None:
                try:
                    await self._client_closer(self._client)
                except Exception:
                    pass
                self._client = None
            self._leases.clear()
            self._subscriptions.clear()
