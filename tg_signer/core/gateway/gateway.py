"""Unified TelegramGateway facade coordinating SessionManager, AccountActors, PeerResolver, and RateLimitManager."""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, List, Optional, TypeVar

from tg_signer.core.gateway.account_actor import (
    AccountActor,
    ActorHealth,
    ExecutionLease,
)
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec, KurigramAdapter
from tg_signer.core.gateway.peer_resolver import PeerResolver
from tg_signer.core.gateway.rate_limit import RateLimitManager
from tg_signer.core.gateway.session_manager import SessionManager
from tg_signer.core.gateway.update_dispatcher import UpdateDispatcher
from tg_signer.runtime.events import ModularEventBus

T = TypeVar("T")


class TelegramGateway:
    """Single entry point for Telegram account operations, leases, peer resolution, and health."""

    def __init__(
        self,
        *,
        adapter: Optional[KurigramAdapter] = None,
        rate_limiter: Optional[RateLimitManager] = None,
        peer_resolver: Optional[PeerResolver] = None,
        session_manager: Optional[SessionManager] = None,
        update_dispatcher: Optional[UpdateDispatcher] = None,
        event_bus: Optional[ModularEventBus] = None,
        client_factory: Optional[Callable[[AccountClientSpec], Any]] = None,
        client_closer: Optional[Callable[[Any], Awaitable[None]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.adapter = adapter or KurigramAdapter()
        self.rate_limiter = rate_limiter or RateLimitManager(clock=clock)
        self.peer_resolver = peer_resolver or PeerResolver(clock=clock)
        self.dispatcher = update_dispatcher or UpdateDispatcher(event_bus=event_bus)
        self.sessions = session_manager or SessionManager(
            adapter=self.adapter,
            rate_limiter=self.rate_limiter,
            client_factory=client_factory,
            client_closer=client_closer,
            clock=clock,
        )

    async def get_actor(self, spec: AccountClientSpec) -> AccountActor:
        return await self.sessions.get_actor(spec)

    async def execute_write(
        self,
        spec: AccountClientSpec,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = False,
    ) -> T:
        actor = await self.sessions.get_actor(spec)
        return await actor.execute_write(fn, allow_retry=allow_retry)

    async def execute_read(
        self,
        spec: AccountClientSpec,
        fn: Callable[[Any], Awaitable[T]],
        *,
        allow_retry: bool = True,
    ) -> T:
        actor = await self.sessions.get_actor(spec)
        return await actor.execute_read(fn, allow_retry=allow_retry)

    async def resolve_peer(
        self,
        spec: AccountClientSpec,
        peer_ref: Any,
        *,
        fetcher: Optional[Callable[[Any], Awaitable[Any]]] = None,
        force_refresh: bool = False,
    ) -> Any:
        if fetcher is not None:
            return await self.peer_resolver.resolve(
                spec.account_name, peer_ref, fetcher, force_refresh=force_refresh
            )
        return await self.execute_read(
            spec,
            lambda client: self.peer_resolver.resolve(
                spec.account_name,
                peer_ref,
                lambda ref: client.get_chat(ref),
                force_refresh=force_refresh,
            ),
        )

    async def acquire_lease(
        self, spec: AccountClientSpec, owner_id: str
    ) -> ExecutionLease:
        actor = await self.sessions.get_actor(spec)
        return actor.acquire_lease(owner_id)

    async def release_lease(self, spec: AccountClientSpec, owner_id: str) -> bool:
        actor = await self.sessions.get_actor(spec)
        return actor.release_lease(owner_id)

    async def invalidate_account(self, account_name: str) -> int:
        self.peer_resolver.invalidate(account_name)
        count = await self.sessions.invalidate_account(account_name)
        self.rate_limiter.invalidate_account(account_name)
        await self.dispatcher.dispatch_session_invalidated(
            account_name, reason="account_invalidated"
        )
        return count

    async def reap_idle(self, idle_ttl_seconds: float = 300.0) -> List[str]:
        return await self.sessions.reap_idle_actors(idle_ttl_seconds)

    def health_snapshot(self) -> List[ActorHealth]:
        return self.sessions.health_snapshot()

    async def shutdown(self) -> None:
        await self.dispatcher.close()
        await self.sessions.shutdown()
