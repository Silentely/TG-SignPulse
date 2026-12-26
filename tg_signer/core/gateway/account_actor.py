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
from tg_signer.core.kurigram_compat import managed_rpc_scope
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
        # 借用模式：客户端由既有 client.py 引用计数生命周期持有，Actor 只负责
        # 串行化/限流/冷却与连接状态跟踪，绝不关闭借来的会话（默认执行路径）。
        self._adopted = False
        # 每次 adopt_client 单调递增，用于锁外 release_adopted_client 校验归属，
        # 防止旧的解绑回调误解除并发新建的借用绑定。
        self._adopt_generation: int = 0
        # 借用绑定曾被显式释放：在重新 adopt 前禁止走工厂分支，避免释放并发
        # 窗口内又创建出第二套客户端/会话。
        self._detached = False
        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._read_sem = asyncio.Semaphore(max(1, self._budget.max_concurrent_reads))
        self._in_flight_writes: int = 0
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
        if self._write_lock.locked() or self._in_flight_writes > 0:
            return False
        return (self._clock() - self._last_activity_at) >= float(idle_ttl_seconds)

    def mark_session_invalid(self, reason: str = "session_invalid") -> None:
        self._connection_state = ConnectionState.SESSION_INVALID
        self._last_error = reason
        self.touch()

    @property
    def adopted(self) -> bool:
        """是否绑定在外部（client.py 引用计数）持有并管理的客户端上。"""
        return self._adopted

    @property
    def adopt_generation(self) -> int:
        """当前借用绑定的单调代际号。"""
        return self._adopt_generation

    def is_write_held(self) -> bool:
        """当前协程是否已持有本 Actor 的写锁（用于安全跳过重入包装）。"""
        return self.actor_key in _HELD_WRITE_ACTORS.get()

    async def adopt_client(self, client: Any) -> int:
        """绑定一个已存在/已连接的客户端，会话关闭权仍归属于原持有者。

        默认签到/监听执行由既有 ``Client.__aenter__`` 负责连接、校验与引用计数，
        Gateway 只在该连接生命周期内接管操作协调；因此这里只记录所有权，
        不重复 connect，也不会在释放时 stop 客户端。
        """
        async with self._connect_lock:
            if self._connection_state == ConnectionState.CLOSED:
                raise ConnectionError(f"AccountActor '{self.actor_key}' is closed")
            self._client = client
            self._adopted = True
            self._detached = False
            self._adopt_generation += 1
            self._last_error = None
            if getattr(client, "is_connected", False):
                self._connection_state = ConnectionState.CONNECTED
            else:
                self._connection_state = ConnectionState.CONNECTING
            self.touch()
            return self._adopt_generation

    async def release_adopted_client(
        self,
        client: Any = None,
        *,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """解除借用绑定（不关闭客户端）。"""
        async with self._connect_lock:
            if not self._adopted:
                return False
            if client is not None and self._client is not client:
                return False
            if (
                expected_generation is not None
                and self._adopt_generation != expected_generation
            ):
                return False
            self._client = None
            self._adopted = False
            self._detached = True
            if self._connection_state != ConnectionState.CLOSED:
                self._connection_state = ConnectionState.DISCONNECTED
            self.touch()
            return True

    async def ensure_connected(self) -> Any:
        if self._connection_state == ConnectionState.SESSION_INVALID:
            raise ConnectionError(
                f"Account '{self.account_name}' session is invalid: {self._last_error or 'relogin required'}"
            )
        if self._connection_state == ConnectionState.CLOSED:
            raise ConnectionError(f"AccountActor '{self.actor_key}' is closed")

        async with self._connect_lock:
            if self._client is not None:
                if getattr(self._client, "is_connected", True):
                    self._connection_state = ConnectionState.CONNECTED
                    return self._client
                if self._adopted:
                    # 借用的连接暂时断开：保留同一客户端对象，交由上层重连
                    # （``on_retry``）重新 connect 后继续，绝不新建第二套
                    # MTProto 连接，也不把会话所有权转走。
                    self._connection_state = ConnectionState.DISCONNECTED
                    self.touch()
                    raise ConnectionError(
                        f"Account '{self.account_name}' adopted client is disconnected"
                    )
            if self._detached:
                # 借用绑定已释放但尚未重新 adopt：绝不能回落到工厂新建连接。
                self._connection_state = ConnectionState.DISCONNECTED
                raise ConnectionError(
                    f"Account '{self.account_name}' gateway binding released; rebind required"
                )
            self._connection_state = ConnectionState.CONNECTING
            try:
                client = self._client_factory(self.spec)
                if hasattr(client, "connect") and not getattr(
                    client, "is_connected", False
                ):
                    with managed_rpc_scope(False):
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
        if self._adopted:
            # 借用模式不允许关闭/重建会话：只重连同一客户端，所有权仍属
            # client.py 引用计数生命周期。
            async with self._connect_lock:
                self._connection_state = ConnectionState.RECONNECTING
                client = self._client
                if client is None:
                    self._connection_state = ConnectionState.DISCONNECTED
                    raise ConnectionError(
                        f"Account '{self.account_name}' adopted client unavailable"
                    )
                try:
                    if not getattr(client, "is_connected", False) and hasattr(
                        client, "connect"
                    ):
                        with managed_rpc_scope(False):
                            res = client.connect()
                            if asyncio.iscoroutine(res):
                                await res
                    self._connection_state = (
                        ConnectionState.CONNECTED
                        if getattr(client, "is_connected", False)
                        else ConnectionState.DISCONNECTED
                    )
                    self.touch()
                    return client
                except Exception:
                    self._connection_state = ConnectionState.DISCONNECTED
                    raise

        old_client: Optional[Any] = None
        async with self._connect_lock:
            self._connection_state = ConnectionState.RECONNECTING
            if self._client is not None and not self._adopted:
                old_client = self._client
                self._client = None
            self._connection_state = ConnectionState.DISCONNECTED
        if old_client is not None:
            try:
                await self._client_closer(old_client)
            except Exception:
                pass
        return await self.ensure_connected()

    async def execute_write(
        self,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = False,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
        inline_flood_wait_cap_seconds: Optional[float] = None,
    ) -> T:
        """Serialize conflicting write operations for this account without self-deadlock.

        ``_write_lock`` 仅包裹单次实际连接与发送尝试；FloodWait 休眠、退避等待与
        ``on_retry`` 重连钩子均在释放写锁后执行，避免长等待阻塞同账号其他写入。
        """
        held = _HELD_WRITE_ACTORS.get()
        if self.actor_key in held:
            raise ActorReentrancyError(
                f"Reentrant write detected on AccountActor '{self.actor_key}'"
            )

        async def _run_operation() -> T:
            async with self._write_lock:
                # 排队获得写锁后复查冷却：若前序写请求刚触发 FloodWait 并释放写锁，
                # 后续等待者应立刻感知冷却快速失败，不再发出重复 RPC。
                self._rate_limiter.ensure_not_cooling_down(self.account_name)
                token = _HELD_WRITE_ACTORS.set(held | {self.actor_key})
                try:
                    # 连接建立也纳入单层重试：借用连接瞬断时由 on_retry 在锁外重连
                    # 同一客户端后再取锁重试，避免直接失败或新建第二套会话。
                    client = await self.ensure_connected()
                    self.touch()
                    with managed_rpc_scope():
                        return await fn(client)
                finally:
                    _HELD_WRITE_ACTORS.reset(token)
                    self.touch()

        self._in_flight_writes += 1
        try:
            return await self._rate_limiter.execute(
                self.account_name,
                _run_operation,
                allow_retry=allow_retry,
                on_retry=on_retry,
                max_attempts=max_attempts,
                inline_flood_wait_cap_seconds=inline_flood_wait_cap_seconds,
            )
        except Exception as exc:
            cls_info = self._rate_limiter.classify_error(exc)
            self._last_error = str(exc)
            if cls_info.category == ErrorCategory.SESSION_INVALID:
                self._connection_state = ConnectionState.SESSION_INVALID
            raise
        finally:
            self._in_flight_writes = max(0, self._in_flight_writes - 1)
            self.touch()

    async def execute_write_raw(
        self,
        fn: Callable[[Any], Awaitable[T]],
    ) -> T:
        """仅串行化单次短临界区写入，不接管重试/冷却分类。

        供回调确认等自带重试与错误语义的既有链路使用：获得账号级互斥，
        但保留调用方原本的 FloodWait/超时处理（调用方应在锁外执行重试等待）。
        """
        held = _HELD_WRITE_ACTORS.get()
        if self.actor_key in held:
            raise ActorReentrancyError(
                f"Reentrant write detected on AccountActor '{self.actor_key}'"
            )
        self._in_flight_writes += 1
        try:
            async with self._write_lock:
                token = _HELD_WRITE_ACTORS.set(held | {self.actor_key})
                try:
                    client = await self.ensure_connected()
                    self.touch()
                    with managed_rpc_scope(False):
                        return await fn(client)
                finally:
                    _HELD_WRITE_ACTORS.reset(token)
                    self.touch()
        finally:
            self._in_flight_writes = max(0, self._in_flight_writes - 1)

    async def execute_read(
        self,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = True,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
    ) -> T:
        """Execute read-only operation with bounded concurrency (never takes _write_lock)."""
        self._rate_limiter.ensure_not_cooling_down(self.account_name)
        async with self._read_sem:
            try:

                async def _run_read() -> T:
                    client = await self.ensure_connected()
                    self.touch()
                    with managed_rpc_scope():
                        return await fn(client)

                return await self._rate_limiter.execute(
                    self.account_name,
                    _run_read,
                    allow_retry=allow_retry,
                    on_retry=on_retry,
                    max_attempts=max_attempts,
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
        client_to_close: Optional[Any] = None
        async with self._connect_lock:
            self._connection_state = ConnectionState.CLOSED
            if self._client is not None:
                # 借用的会话由 client.py 引用计数生命周期关闭；Actor 关闭时
                # 只解除绑定，避免在仍被监听/其它任务引用时提前断开连接。
                if not self._adopted:
                    client_to_close = self._client
                self._client = None
            self._adopted = False
            self._detached = False
            self._leases.clear()
            self._subscriptions.clear()
        # 在释放 _connect_lock 后再调用 _client_closer，避免 closer 回调
        # release_gateway_client -> GatewayRuntime._lock 时形成 ABBA 锁序反转。
        if client_to_close is not None:
            try:
                await self._client_closer(client_to_close)
            except Exception:
                pass
