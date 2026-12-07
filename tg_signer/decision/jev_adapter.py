"""L1 JEV 语义决策引擎与 SystemOne 协议适配器。

直接复用既有 tg_signer.semantic 的 JevClient、SemanticService、CircuitBreaker 与 JevDecisionCache，
严禁重写或削弱现有 JEV 语义决策与三态熔断能力。
"""

from __future__ import annotations

import time
from typing import Any

from tg_signer.decision.models import DecisionInput
from tg_signer.semantic.breaker import CircuitBreaker
from tg_signer.semantic.cache import JevDecisionCache
from tg_signer.semantic.client import JevClient
from tg_signer.semantic.models import Decision, DecisionRequest
from tg_signer.semantic.service import SemanticService


class SystemOneAdapter:
    """封装现有 JevClient（SystemOne 协议）与三态熔断/缓存统计。"""

    def __init__(
        self,
        client: JevClient | None = None,
        *,
        service: SemanticService | None = None,
    ) -> None:
        self._service = service
        self._client = client or (service.client if service is not None else None)

    @property
    def available(self) -> bool:
        return self._service is not None or self._client is not None

    @property
    def breaker(self) -> CircuitBreaker | None:
        if self._client is not None:
            return getattr(self._client, "breaker", None)
        return None

    @property
    def cache(self) -> JevDecisionCache | None:
        if self._client is not None:
            return getattr(self._client, "cache", None)
        return None

    async def query(
        self,
        request: DecisionRequest,
        *,
        deadline: float,
        run_id: str = "",
    ) -> Decision:
        if self._service is not None:
            direct = getattr(self._service, "_evaluate_jev_direct", None)
            if callable(direct):
                return await direct(
                    request, deadline=deadline, run_id=run_id or "decision-engine"
                )
            return await self._service.evaluate(
                request, deadline=deadline, run_id=run_id or "decision-engine"
            )
        if self._client is not None:
            return await self._client.query_choice(request, deadline=deadline)
        return Decision(status="unavailable", reason_code="JEV_NOT_CONFIGURED")

    def stats(self) -> dict[str, Any]:
        if self._client is not None and hasattr(self._client, "get_stats"):
            return self._client.get_stats()
        return {
            "available": self.available,
            "breaker": self.breaker.snapshot() if self.breaker else None,
            "cache": self.cache.stats() if self.cache else None,
        }


class JEVSemanticEngine:
    """L1 JEV 语义决策层，保持既有三态熔断与置信度语义。"""

    def __init__(
        self,
        adapter: SystemOneAdapter | None = None,
        *,
        default_timeout: float = 8.0,
    ) -> None:
        self.adapter = adapter or SystemOneAdapter()
        self.default_timeout = max(0.5, float(default_timeout))

    @property
    def available(self) -> bool:
        return self.adapter.available

    async def evaluate(
        self,
        inp: DecisionInput,
        *,
        timeout_seconds: float | None = None,
    ) -> Decision:
        timeout = (
            self.default_timeout
            if timeout_seconds is None
            else max(0.2, float(timeout_seconds))
        )
        deadline = time.monotonic() + timeout
        req = inp.to_jev_request()
        return await self.adapter.query(req, deadline=deadline, run_id=inp.run_id)
