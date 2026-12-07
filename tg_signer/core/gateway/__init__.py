"""Unified Telegram Gateway package (Phase 4a)."""

from tg_signer.core.gateway.account_actor import (
    AccountActor,
    ActorHealth,
    ActorReentrancyError,
    ConnectionState,
    ExecutionLease,
)
from tg_signer.core.gateway.gateway import TelegramGateway
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec, KurigramAdapter
from tg_signer.core.gateway.peer_resolver import PeerResolver
from tg_signer.core.gateway.rate_limit import (
    AccountRateBudget,
    FloodWaitActiveError,
    RateLimitManager,
)
from tg_signer.core.gateway.session_manager import SessionManager

__all__ = [
    "AccountActor",
    "AccountClientSpec",
    "AccountRateBudget",
    "ActorHealth",
    "ActorReentrancyError",
    "ConnectionState",
    "ExecutionLease",
    "FloodWaitActiveError",
    "KurigramAdapter",
    "PeerResolver",
    "RateLimitManager",
    "SessionManager",
    "TelegramGateway",
]
