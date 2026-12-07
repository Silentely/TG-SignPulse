"""TTL-cached, concurrency-safe PeerResolver for Unified Telegram Gateway."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple


@dataclass(frozen=True)
class _CachedPeer:
    peer: Any
    expires_at: float


class PeerResolver:
    """Resolves and caches Telegram peer entities per account with bounded TTL."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        max_entries_per_account: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._max_entries = max(1, int(max_entries_per_account))
        self._clock = clock
        self._cache: Dict[Tuple[str, str], _CachedPeer] = {}

    @staticmethod
    def _normalize_ref(peer_ref: Any) -> str:
        return str(peer_ref).strip().lower()

    async def resolve(
        self,
        account_name: str,
        peer_ref: Any,
        fetcher: Callable[[Any], Awaitable[Any]],
        *,
        force_refresh: bool = False,
    ) -> Any:
        key = (account_name, self._normalize_ref(peer_ref))
        now = self._clock()
        if not force_refresh:
            entry = self._cache.get(key)
            if entry is not None and entry.expires_at > now:
                return entry.peer

        peer = await fetcher(peer_ref)
        self._evict_if_needed(account_name, now)
        self._cache[key] = _CachedPeer(peer=peer, expires_at=now + self._ttl)
        return peer

    def invalidate(self, account_name: str, peer_ref: Optional[Any] = None) -> int:
        if peer_ref is not None:
            key = (account_name, self._normalize_ref(peer_ref))
            return 1 if self._cache.pop(key, None) is not None else 0
        keys = [k for k in self._cache if k[0] == account_name]
        for k in keys:
            self._cache.pop(k, None)
        return len(keys)

    def _evict_if_needed(self, account_name: str, now: float) -> None:
        # Remove expired entries for this account first
        expired = [
            k
            for k, v in self._cache.items()
            if k[0] == account_name and v.expires_at <= now
        ]
        for k in expired:
            self._cache.pop(k, None)

        acct_keys = [k for k in self._cache if k[0] == account_name]
        if len(acct_keys) >= self._max_entries:
            acct_keys.sort(key=lambda k: self._cache[k].expires_at)
            for k in acct_keys[: len(acct_keys) - self._max_entries + 1]:
                self._cache.pop(k, None)
