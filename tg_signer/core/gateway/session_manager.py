"""SessionManager governing AccountActor lifecycle, config invalidation, and idle reaping."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from tg_signer.core.gateway.account_actor import AccountActor, ActorHealth
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec, KurigramAdapter
from tg_signer.core.gateway.rate_limit import RateLimitManager


async def _default_close_client(client: Any) -> None:
    from tg_signer.core.client import _safe_close_client

    await _safe_close_client(client, timeout=5.0)


class SessionManager:
    """Manages AccountActor instances across file (monitor) and memory (execution) modes.

    Explicitly preserves separate actor keys for ``file`` vs ``memory`` modes
    (matching ``tg_signer.core.client.get_client``) so keyword monitors and
    in-memory task runs do not contend on the same SQLite session file until
    UpdateDispatcher unifies event handlers in Batch 4b.
    """

    def __init__(
        self,
        *,
        adapter: Optional[KurigramAdapter] = None,
        rate_limiter: Optional[RateLimitManager] = None,
        client_factory: Optional[Callable[[AccountClientSpec], Any]] = None,
        client_closer: Optional[Callable[[Any], Awaitable[None]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter or KurigramAdapter()
        self._rate_limiter = rate_limiter or RateLimitManager(clock=clock)
        self._client_factory = client_factory or self._adapter.create_client
        self._client_closer = client_closer or _default_close_client
        self._clock = clock
        self._actors: Dict[str, AccountActor] = {}
        self._registry_lock = asyncio.Lock()

    @staticmethod
    def actor_key_for(spec: AccountClientSpec) -> str:
        mode = "memory" if spec.in_memory else "file"
        return f"{spec.account_name}::{mode}"

    async def get_actor(
        self,
        spec: AccountClientSpec,
        *,
        invalidate_client_cache: bool = True,
    ) -> AccountActor:
        """Return an AccountActor for ``spec``, rebuilding if credentials/proxy/device changed.

        ``invalidate_client_cache=False`` 供默认执行路径的借用模式使用：客户端
        由 ``tg_signer.core.client`` 引用计数生命周期持有，配置指纹变化只重建
        Actor，不得把仍在使用的客户端从缓存与引用计数中移除。
        """
        key = self.actor_key_for(spec)
        fp = spec.config_fingerprint()
        old_actor: Optional[AccountActor] = None

        async with self._registry_lock:
            existing = self._actors.get(key)
            if existing is not None:
                if existing.config_fingerprint == fp:
                    existing.touch()
                    return existing
                # Credentials, proxy, device, or session_string changed: invalidate & replace
                old_actor = self._actors.pop(key)

            actor = AccountActor(
                actor_key=key,
                spec=spec,
                rate_limiter=self._rate_limiter,
                client_factory=self._client_factory,
                client_closer=self._client_closer,
                clock=self._clock,
            )
            self._actors[key] = actor

        if old_actor is not None:
            await old_actor.close()
            if invalidate_client_cache:
                self._adapter.invalidate_cache(spec.account_name)
        return actor

    async def invalidate_account(self, account_name: str) -> int:
        """Close and evict all cached actors (both file and memory modes) for an account."""
        to_close: List[AccountActor] = []
        async with self._registry_lock:
            keys = [
                k for k, a in self._actors.items() if a.account_name == account_name
            ]
            for k in keys:
                to_close.append(self._actors.pop(k))

        for actor in to_close:
            await actor.close()
        self._adapter.invalidate_cache(account_name)
        self._rate_limiter.invalidate_account(account_name)
        return len(to_close)

    async def relogin_account(self, spec: AccountClientSpec) -> AccountActor:
        """Invalidate previous session state and recreate a fresh connected actor."""
        await self.invalidate_account(spec.account_name)
        actor = await self.get_actor(spec)
        await actor.ensure_connected()
        return actor

    async def mark_session_invalid(
        self, account_name: str, reason: str = "session_invalid"
    ) -> int:
        marked = 0
        async with self._registry_lock:
            for actor in self._actors.values():
                if actor.account_name == account_name:
                    actor.mark_session_invalid(reason)
                    marked += 1
        return marked

    async def reap_idle_actors(self, idle_ttl_seconds: float) -> List[str]:
        """Close and evict actors that have no active leases/subscriptions and exceeded TTL."""
        to_close: List[AccountActor] = []
        async with self._registry_lock:
            for key, actor in list(self._actors.items()):
                if actor.is_idle(idle_ttl_seconds):
                    to_close.append(self._actors.pop(key))

        reaped: List[str] = []
        for actor in to_close:
            await actor.close()
            reaped.append(actor.actor_key)
        return reaped

    def health_snapshot(self) -> List[ActorHealth]:
        return [actor.health() for actor in self._actors.values()]

    async def shutdown(self) -> None:
        async with self._registry_lock:
            actors = list(self._actors.values())
            self._actors.clear()
        for actor in actors:
            await actor.close()
