"""默认执行路径的 Telegram Gateway 绑定（Batch 4c）。

把既有 ``TelegramGateway`` / ``AccountActor`` / ``RateLimitManager`` /
``PeerResolver`` 接入签到、PulseFlow 与关键词监听的默认连接路径：

* 执行前按 ``AccountClientSpec`` 取得账号 ``AccountActor``，并**借用**既有
  ``tg_signer.core.client`` 引用计数连接（不重复 connect、不提前 close）；
* 写操作（发送文本/骰子/转发等）经账号级写锁串行化，并经 ``RateLimitManager``
  统一 FloodWait 冷却与单层有界重试；
* 经绑定执行的读操作（如 peer 解析、监听消息读取）走有界并发信号量；peer
  预热结果经 ``PeerResolver`` 按账号 + 客户端作用域 TTL 缓存；
* ``gateway_enabled`` / ``APP_GATEWAY_ENABLED``（默认开启）关闭，或 Gateway
  初始化/绑定失败时，调用方逐次回退既有直连路径，确保网关故障不影响登录与
  发起执行；已进入绑定的 Telegram 操作错误仍按既有任务失败分类处理。

为兼容 CLI 的多事件循环（``_run_signers_isolated``）与测试隔离，运行时实例按
事件循环惰性创建；绑定只存在于同一 loop 内，跨 loop 不共享 asyncio.Lock。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import itertools
import logging
import os
import weakref
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, TypeVar

from tg_signer.core.gateway.account_actor import (
    AccountActor,
    ConnectionState,
    ExecutionLease,
)
from tg_signer.core.gateway.gateway import TelegramGateway
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec
from tg_signer.core.gateway.rate_limit import AccountRateBudget, RateLimitManager
from tg_signer.core.gateway.session_manager import SessionManager
from tg_signer.core.kurigram_compat import managed_rpc_scope

T = TypeVar("T")

logger = logging.getLogger("tg-signer.gateway")

# 与既有 ``call_with_retry(max_flood_wait=300)`` 默认值对齐：短 FloodWait
# 在网关内等待并重试，超限交给上层失败分类与账号冷却。
DEFAULT_INLINE_FLOOD_WAIT_CAP_SECONDS = 300.0
# 与既有 call_with_retry(max_retries=4) 的总尝试次数对齐，避免多层重试叠加。
DEFAULT_GATEWAY_RETRY_BUDGET = 3

_POLICY_RESOLVER: Optional[Callable[[], bool]] = None
_ENABLED_OVERRIDE: Optional[bool] = None

# 每个事件循环一个运行时：CLI 会为每次运行新建 loop，asyncio.Lock 不可跨 loop 复用。
_RUNTIMES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, GatewayRuntime]" = (
    weakref.WeakKeyDictionary()
)

# 当前协程已持有哪些 GatewayRuntime._lock（用于关闭回调重入时避免自锁）。
_LOCK_HELD: contextvars.ContextVar[frozenset[int]] = contextvars.ContextVar(
    "gateway_runtime_locks_held", default=frozenset()
)
# 每个客户端对象的稳定 peer 缓存作用域：string session 每轮新建客户端会拿到
# 新作用域，确保新客户端仍执行 peer 预热，不会复用旧客户端的解析结果。
_PEER_SCOPE_SEQ = itertools.count(1)
_PEER_SCOPES: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()


def peer_cache_scope(client: Any) -> str:
    try:
        scope = _PEER_SCOPES.get(client)
    except TypeError:  # pragma: no cover - 不可弱引用/不可哈希替身
        scope = None
    if not scope:
        scope = f"{id(client)}:{next(_PEER_SCOPE_SEQ)}"
        try:
            _PEER_SCOPES[client] = scope
        except TypeError:  # pragma: no cover
            pass
    return str(scope)


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def set_gateway_policy_resolver(
    resolver: Optional[Callable[[], bool]],
) -> None:
    """注册宿主（backend）的开关解析器；返回 None 时回退环境变量。"""
    global _POLICY_RESOLVER
    _POLICY_RESOLVER = resolver


def set_gateway_enabled_override(value: Optional[bool]) -> None:
    """测试/运维显式覆盖开关（优先级最高）。"""
    global _ENABLED_OVERRIDE
    _ENABLED_OVERRIDE = value


def is_gateway_enabled() -> bool:
    """是否走统一 Gateway 默认路径（默认 True）。"""
    if _ENABLED_OVERRIDE is not None:
        return bool(_ENABLED_OVERRIDE)
    if _POLICY_RESOLVER is not None:
        try:
            return bool(_POLICY_RESOLVER())
        except Exception:  # noqa: BLE001 - 解析失败按默认开启处理
            logger.debug("Gateway 开关解析失败，按默认开启处理", exc_info=True)
    return _parse_bool(os.getenv("APP_GATEWAY_ENABLED"), True)


def build_account_client_spec(
    account_name: str,
    *,
    workdir: Any = ".",
    in_memory: bool = False,
    session_string: Optional[str] = None,
    proxy: Any = None,
    api_id: Optional[int] = None,
    api_hash: Optional[str] = None,
    device_model: Optional[str] = None,
    system_version: Optional[str] = None,
    app_version: Optional[str] = None,
    lang_code: Optional[str] = None,
    system_lang_code: Optional[str] = None,
    no_updates: Optional[bool] = None,
) -> AccountClientSpec:
    """按 ``get_client`` 的口径构造账号规格（凭据/代理解析一致）。"""
    from tg_signer.core.client import get_proxy

    # 与 ``get_client`` 的 ``proxy or get_proxy()`` 口径保持一致：空 dict 视为未配置。
    resolved_proxy = proxy if (isinstance(proxy, dict) and proxy) else get_proxy(proxy)
    try:
        from tg_signer.core.client import resolve_account_api_credentials

        api_id, api_hash = resolve_account_api_credentials(
            account_name, api_id=api_id, api_hash=api_hash
        )
    except Exception:  # noqa: BLE001 - 解析失败保留原值，绑定阶段会安全回退
        logger.debug(
            "Gateway 账号凭据解析失败，使用原始配置: account=%s",
            account_name,
            exc_info=True,
        )
    return AccountClientSpec(
        account_name=str(account_name),
        workdir=workdir,
        in_memory=bool(in_memory),
        session_string=session_string,
        proxy=resolved_proxy,
        api_id=api_id,
        api_hash=api_hash,
        device_model=device_model,
        system_version=system_version,
        app_version=app_version,
        lang_code=lang_code,
        system_lang_code=system_lang_code,
        no_updates=no_updates,
    )


def is_bindable_client(client: Any) -> bool:
    """只绑定真实 ``Client`` 实例，测试替身/Mock 一律走既有直连路径。"""
    try:
        from tg_signer.core.client import Client
    except Exception:  # pragma: no cover - client 导入失败时安全回退
        return False
    return isinstance(client, Client)


@dataclass
class GatewayBinding:
    """一次执行作用域内对某账号 Actor 的借用绑定。"""

    runtime: "GatewayRuntime"
    actor: AccountActor
    client: Any
    spec: AccountClientSpec
    lease: ExecutionLease
    adopt_generation: Optional[int] = None

    async def execute_write(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        allow_retry: bool = True,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
        inline_flood_wait_cap_seconds: Optional[float] = None,
    ) -> T:
        if self.actor.is_write_held():
            # 外层已持有写锁：直接执行，避免 ActorReentrancyError 造成原本可用的
            # 嵌套发送路径回归；串行化仍由外层写锁保证。
            return await fn()
        return await self.actor.execute_write(
            lambda _client: fn(),
            allow_retry=allow_retry,
            on_retry=on_retry,
            max_attempts=max_attempts,
            inline_flood_wait_cap_seconds=inline_flood_wait_cap_seconds,
        )

    async def execute_write_raw(self, fn: Callable[[], Awaitable[T]]) -> T:
        """仅串行化、保留调用方自带重试语义（如按钮回调确认）。"""
        if self.actor.is_write_held():
            with managed_rpc_scope(False):
                return await fn()
        return await self.actor.execute_write_raw(lambda _client: fn())

    async def execute_read(
        self,
        fn: Callable[[], Awaitable[T]],
        *,
        allow_retry: bool = True,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
    ) -> T:
        return await self.actor.execute_read(
            lambda _client: fn(),
            allow_retry=allow_retry,
            on_retry=on_retry,
            max_attempts=max_attempts,
        )

    async def resolve_peer(
        self,
        peer_ref: Any,
        fetcher: Callable[[Any], Awaitable[Any]],
        *,
        force_refresh: bool = False,
        cache_key: Any = None,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> Any:
        async def _fetch(ref: Any) -> Any:
            return await self.actor.execute_read(
                lambda _client: fetcher(ref), on_retry=on_retry
            )

        # cache_key 需同时覆盖客户端身份（peer 预热是客户端本地存储状态）与
        # 解析输入（name/username/dialog_limit），避免新客户端复用旧解析结果。
        return await self.runtime.gateway.peer_resolver.resolve(
            self.spec.account_name,
            cache_key if cache_key is not None else peer_ref,
            _fetch,
            force_refresh=force_refresh,
        )

    async def release(self) -> None:
        """释放租约并解除借用；通过代际号避免旧释放误解除并发新建的绑定。"""
        try:
            self.actor.release_lease(self.lease.owner_id)
        finally:
            await self.actor.release_adopted_client(
                self.client, expected_generation=self.adopt_generation
            )


class GatewayRuntime:
    """当前事件循环内共享的 Gateway 绑定、冷却与健康状态。"""

    def __init__(
        self,
        *,
        gateway: Optional[TelegramGateway] = None,
        rate_limiter: Optional[RateLimitManager] = None,
    ) -> None:
        budget = AccountRateBudget(
            max_concurrent_reads=4,
            max_gateway_retries=DEFAULT_GATEWAY_RETRY_BUDGET,
            inline_flood_wait_cap_seconds=DEFAULT_INLINE_FLOOD_WAIT_CAP_SECONDS,
            base_backoff_seconds=1.0,
        )
        self.rate_limiter = rate_limiter or RateLimitManager(default_budget=budget)
        self.gateway = gateway or TelegramGateway(rate_limiter=self.rate_limiter)
        self._bindings: "weakref.WeakKeyDictionary[Any, GatewayBinding]" = (
            weakref.WeakKeyDictionary()
        )
        self._by_actor: Dict[str, GatewayBinding] = {}
        self._lock = asyncio.Lock()
        self._shutdown = False

    # ---------- 绑定生命周期 ----------

    @contextlib.asynccontextmanager
    async def _critical_section(self):
        """运行注册表临界区；同一协程重入（关闭回调链）时直接放行避免自锁。"""
        held = _LOCK_HELD.get()
        if id(self) in held:
            yield
            return
        token = _LOCK_HELD.set(held | {id(self)})
        try:
            async with self._lock:
                yield
        finally:
            _LOCK_HELD.reset(token)

    def _detach_binding_locked(self, binding: GatewayBinding) -> None:
        """仅在持有 ``_lock`` 时从内存注册表摘除绑定，不执行任何 await。"""
        if self._bindings.get(binding.client) is binding:
            self._bindings.pop(binding.client, None)
        if self._by_actor.get(binding.actor.actor_key) is binding:
            self._by_actor.pop(binding.actor.actor_key, None)

    @staticmethod
    async def _release_bindings_unlocked(bindings: list[GatewayBinding]) -> None:
        """在释放 ``_lock`` 后异步释放已摘除的绑定，不阻断全局绑定临界区。"""
        for binding in bindings:
            try:
                await binding.release()
            except Exception:  # noqa: BLE001 - 清理失败不阻断新绑定
                logger.debug("Gateway 绑定释放失败", exc_info=True)

    async def ensure_binding(
        self, client: Any, spec: Optional[AccountClientSpec]
    ) -> Optional[GatewayBinding]:
        """取得/创建绑定；任何初始化问题都返回 None 让调用方回退直连。

        锁协议：``_lock`` 仅保护内存注册表读写（无 await），``get_actor``、
        ``adopt_client`` 与旧绑定释放全部在释放 ``_lock`` 后执行，消除
        ``Runtime._lock`` 与 ``_connect_lock`` 的嵌套与潜在 ABBA 死锁。
        """
        if self._shutdown or spec is None or not is_gateway_enabled():
            return None
        if not is_bindable_client(client):
            return None
        if not bool(getattr(client, "is_connected", False)):
            # 尚未连接时由既有 async with client 负责建立连接，绑定等下一次调用。
            return None

        actor_key = SessionManager.actor_key_for(spec)
        fingerprint = spec.config_fingerprint()

        stale_bindings: list[GatewayBinding] = []
        existing_rebind: Optional[GatewayBinding] = None
        async with self._critical_section():
            if self._shutdown:
                return None
            existing = self._bindings.get(client)
            if existing is not None:
                if (
                    existing.actor.actor_key != actor_key
                    or existing.actor.config_fingerprint != fingerprint
                    or existing.actor.connection_state == ConnectionState.CLOSED
                ):
                    # 模式、凭据/代理/设备变更或 Actor 已关闭：摘除旧绑定，锁外释放
                    self._detach_binding_locked(existing)
                    stale_bindings.append(existing)
                elif existing.actor.adopted:
                    existing.actor.touch()
                    return existing
                else:
                    # 连接中断后 Actor 会主动解除借用；客户端重连后在锁外恢复借用
                    existing_rebind = existing

        if stale_bindings:
            await self._release_bindings_unlocked(stale_bindings)

        if existing_rebind is not None:
            try:
                rebind_gen = await existing_rebind.actor.adopt_client(client)
            except Exception:  # noqa: BLE001 - 恢复失败摘除旧绑定并回退直连
                to_release: list[GatewayBinding] = []
                async with self._critical_section():
                    if self._bindings.get(client) is existing_rebind:
                        self._detach_binding_locked(existing_rebind)
                        to_release.append(existing_rebind)
                if to_release:
                    await self._release_bindings_unlocked(to_release)
                return None

            keep_rebind = False
            async with self._critical_section():
                if (
                    not self._shutdown
                    and self._bindings.get(client) is existing_rebind
                    and existing_rebind.actor.connection_state != ConnectionState.CLOSED
                ):
                    existing_rebind.adopt_generation = rebind_gen
                    existing_rebind.actor.touch()
                    keep_rebind = True
            if keep_rebind:
                return existing_rebind
            await existing_rebind.actor.release_adopted_client(
                client, expected_generation=rebind_gen
            )
            return None

        # 锁外获取/重建 Actor（可能触发旧 Actor 关闭）并执行 adopt_client
        for _ in range(2):
            try:
                actor = await self.gateway.sessions.get_actor(
                    spec, invalidate_client_cache=False
                )
                adopt_gen = await actor.adopt_client(client)
            except Exception as exc:  # noqa: BLE001 - 初始化失败回退直连
                logger.warning(
                    "Telegram Gateway 初始化失败，回退既有直连链路: account=%s error=%s",
                    spec.account_name,
                    exc,
                )
                return None

            replaced_bindings: list[GatewayBinding] = []
            registered: Optional[GatewayBinding] = None
            retry_race = False
            async with self._critical_section():
                if self._shutdown or actor.connection_state == ConnectionState.CLOSED:
                    pass
                elif actor.adopt_generation != adopt_gen:
                    # 并发 ensure_binding 对同一 Actor 执行了新的 adopt，重试一次对齐状态
                    retry_race = True
                else:
                    current_for_client = self._bindings.get(client)
                    if (
                        current_for_client is not None
                        and current_for_client.actor is actor
                        and current_for_client.actor.actor_key == actor_key
                        and current_for_client.actor.config_fingerprint == fingerprint
                    ):
                        current_for_client.adopt_generation = adopt_gen
                        current_for_client.actor.touch()
                        registered = current_for_client
                    else:
                        if current_for_client is not None:
                            self._detach_binding_locked(current_for_client)
                            replaced_bindings.append(current_for_client)
                        previous = self._by_actor.get(actor_key)
                        if previous is not None and previous.client is not client:
                            self._detach_binding_locked(previous)
                            replaced_bindings.append(previous)

                        lease = actor.acquire_lease(f"binding:{id(client)}:{adopt_gen}")
                        registered = GatewayBinding(
                            runtime=self,
                            actor=actor,
                            client=client,
                            spec=spec,
                            lease=lease,
                            adopt_generation=adopt_gen,
                        )
                        self._bindings[client] = registered
                        self._by_actor[actor_key] = registered

            if replaced_bindings:
                await self._release_bindings_unlocked(replaced_bindings)
            if registered is not None:
                return registered
            if retry_race:
                continue
            await actor.release_adopted_client(client, expected_generation=adopt_gen)
            return None

        return None

    def binding_for_client(self, client: Any) -> Optional[GatewayBinding]:
        """已绑定客户端的查表（不隐式创建绑定）。"""
        if self._shutdown or not is_gateway_enabled():
            return None
        return self._bindings.get(client)

    async def release_client(self, client: Any) -> None:
        """解除某客户端的绑定（不关闭客户端）。

        仅在临界区内摘除注册表，释放锁后再异步解除借用；通过代际号防止旧的
        释放回调误解除并发 ``ensure_binding`` 新建立的绑定。
        """
        async with self._critical_section():
            binding = self._bindings.pop(client, None)
            if binding is None:
                return
            if self._by_actor.get(binding.actor.actor_key) is binding:
                self._by_actor.pop(binding.actor.actor_key, None)
        try:
            await binding.release()
        except Exception:  # noqa: BLE001 - 关闭路径不得抛出
            logger.debug("Gateway 绑定释放失败", exc_info=True)

    async def execute_write_for_client(
        self,
        client: Any,
        callback: Callable[[], Awaitable[T]],
        *,
        allow_retry: bool = True,
        on_retry: Optional[Callable[[], Awaitable[None]]] = None,
        max_attempts: Optional[int] = None,
    ) -> T:
        binding = self._bindings.get(client)
        if binding is None:
            return await callback()
        return await binding.execute_write(
            callback,
            allow_retry=allow_retry,
            on_retry=on_retry,
            max_attempts=max_attempts,
        )

    async def execute_write_raw_for_client(
        self, client: Any, callback: Callable[[], Awaitable[T]]
    ) -> T:
        binding = self._bindings.get(client)
        if binding is None:
            return await callback()
        return await binding.execute_write_raw(callback)

    async def invalidate_account(self, account_name: str) -> int:
        """回收指定账号在 Gateway 中的绑定、Actor、Peer 缓存与限频状态。

        仅在临界区内摘除绑定表，释放锁后再执行 binding.release 与 gateway.invalidate_account，
        避免在持有 Runtime._lock 时等待 Actor/_connect_lock 造成锁序冲突。
        """
        released_bindings: list[GatewayBinding] = []
        async with self._critical_section():
            for client_key, binding in list(self._bindings.items()):
                if binding.actor.account_name == account_name:
                    self._bindings.pop(client_key, None)
                    released_bindings.append(binding)
            for actor_key, binding in list(self._by_actor.items()):
                if binding.actor.account_name == account_name:
                    self._by_actor.pop(actor_key, None)

        for binding in released_bindings:
            try:
                await binding.release()
            except Exception:  # noqa: BLE001 - best-effort 清理不阻断回收
                logger.debug("Gateway 账号回收释放绑定失败", exc_info=True)

        return await self.gateway.invalidate_account(account_name)

    def health_snapshot(self):
        return self.gateway.health_snapshot()

    async def shutdown(self) -> None:
        async with self._critical_section():
            self._shutdown = True
            bindings = list(self._bindings.values())
            self._bindings.clear()
            self._by_actor.clear()
        for binding in bindings:
            try:
                await binding.release()
            except Exception:  # noqa: BLE001
                logger.debug("Gateway 关闭时释放绑定失败", exc_info=True)
        try:
            await self.gateway.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("Telegram Gateway 关闭失败", exc_info=True)


def get_gateway_runtime() -> GatewayRuntime:
    """返回当前事件循环的 Gateway 运行时（惰性创建）。"""
    loop = asyncio.get_running_loop()
    runtime = _RUNTIMES.get(loop)
    if runtime is None:
        runtime = GatewayRuntime()
        _RUNTIMES[loop] = runtime
    return runtime


async def release_gateway_client(client: Any) -> None:
    """关闭/停止客户端时解除绑定；跨 loop 或未初始化时静默跳过。"""
    if client is None or not _RUNTIMES:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    runtime = _RUNTIMES.get(loop)
    if runtime is not None:
        await runtime.release_client(client)


async def invalidate_gateway_account(account_name: str) -> int:
    """账号删除/改名时回收当前事件循环 Gateway 运行时中的账号状态；未初始化时静默返回 0。"""
    if not account_name or not _RUNTIMES:
        return 0
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0
    runtime = _RUNTIMES.get(loop)
    if runtime is None:
        return 0
    return await runtime.invalidate_account(account_name)


async def shutdown_gateway_runtime() -> None:
    """应用关闭时释放所有 loop 的绑定与 Actor（默认路径只解除借用）。"""
    runtimes = list(_RUNTIMES.values())
    _RUNTIMES.clear()
    for runtime in runtimes:
        try:
            await runtime.shutdown()
        except Exception:  # noqa: BLE001
            logger.debug("Gateway 运行时关闭失败", exc_info=True)


def reset_gateway_runtime_for_tests() -> None:
    """测试辅助：丢弃当前进程的运行时注册表（不执行异步关闭）。"""
    _RUNTIMES.clear()
    set_gateway_enabled_override(None)
    set_gateway_policy_resolver(None)
