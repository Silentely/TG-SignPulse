"""统一决策引擎门面（DecisionEngine）与分级路由（DecisionRouter）。

架构结构：
DecisionEngine
├── DecisionRouter (L0 Rules -> L1 JEV -> L2 LLM/Vision -> L3 Safe Stop)
├── DeterministicRuleEngine (L0)
├── JEVSemanticEngine / SystemOneAdapter (L1，完整保留三态熔断与语义决策)
├── LLMDecisionProvider / ProviderRegistry / CapabilityResolver (L2)
├── DecisionCache (复用 JevDecisionCache，敏感请求绝不缓存)
├── CircuitBreaker (三态熔断)
└── DecisionTrace (全链路可观测追踪)
"""

from __future__ import annotations

import time
import uuid
from collections import deque
from typing import Any

from tg_signer.decision.jev_adapter import JEVSemanticEngine, SystemOneAdapter
from tg_signer.decision.models import (
    DecisionBudget,
    DecisionInput,
    DecisionOutcome,
    DecisionTier,
    DecisionTrace,
)
from tg_signer.decision.providers import (
    BudgetTracker,
    CapabilityResolver,
    LLMDecisionProvider,
    ProviderRegistry,
)
from tg_signer.decision.rules import DeterministicRuleEngine
from tg_signer.decision.security import (
    DecisionSecurityError,
    detect_prompt_injection,
    validate_authorized_action,
)
from tg_signer.semantic.cache import (
    JevDecisionCache,
    compute_cache_key,
    is_sensitive_request,
)
from tg_signer.semantic.models import Decision


class DecisionRouter:
    """按场景能力与策略动态选择决策路径（不要求每次走全链 L0→L1→L2→L3）。"""

    @staticmethod
    def select_tiers(
        inp: DecisionInput,
        *,
        jev_available: bool,
        llm_available: bool,
    ) -> list[DecisionTier]:
        selected: list[DecisionTier] = []
        for tier in inp.allowed_tiers:
            if tier == DecisionTier.L0_RULE:
                selected.append(tier)
            elif tier == DecisionTier.L1_JEV:
                # 视觉验证码场景 JEV 文本语义不适用，自动跳过进入 L2 视觉模型
                if inp.require_vision:
                    continue
                if jev_available:
                    selected.append(tier)
            elif tier == DecisionTier.L2_LLM:
                if llm_available:
                    selected.append(tier)
            elif tier == DecisionTier.L3_SAFE_STOP:
                selected.append(tier)
        if DecisionTier.L3_SAFE_STOP not in selected:
            selected.append(DecisionTier.L3_SAFE_STOP)
        return selected


class DecisionEngine:
    """TG-SignPulse 统一决策引擎门面。"""

    def __init__(
        self,
        *,
        rule_engine: DeterministicRuleEngine | None = None,
        jev_engine: JEVSemanticEngine | None = None,
        provider_registry: ProviderRegistry | None = None,
        llm_provider: LLMDecisionProvider | None = None,
        cache: JevDecisionCache | None = None,
        budget: DecisionBudget | None = None,
        router: DecisionRouter | None = None,
        max_traces: int = 500,
    ) -> None:
        self.rule_engine = rule_engine or DeterministicRuleEngine()
        self.jev_engine = jev_engine or JEVSemanticEngine(SystemOneAdapter())
        self.provider_registry = provider_registry or ProviderRegistry()
        self.budget_tracker = BudgetTracker(budget)
        self.llm_provider = llm_provider or LLMDecisionProvider(
            self.provider_registry, budget_tracker=self.budget_tracker
        )
        self.capability_resolver = CapabilityResolver(self.provider_registry)
        self.cache = cache or JevDecisionCache(
            maxsize=500, ttl=60.0, namespace="decision_engine"
        )
        self.router = router or DecisionRouter()
        self._traces: deque[DecisionTrace] = deque(maxlen=max(10, max_traces))

    def _record_trace(self, trace: DecisionTrace) -> None:
        self._traces.append(trace)

    def recent_traces(self, limit: int = 50) -> list[dict[str, Any]]:
        items = list(self._traces)[-max(1, limit) :]
        return [t.to_dict() for t in items]

    def stats(self) -> dict[str, Any]:
        return {
            "rules": self.rule_engine.list_rules(),
            "jev": self.jev_engine.adapter.stats(),
            "llm_metrics": self.budget_tracker.metrics.snapshot(),
            "providers": self.provider_registry.health_snapshot(),
            "cache": self.cache.stats(),
            "trace_count": len(self._traces),
        }

    async def decide(self, inp: DecisionInput) -> DecisionOutcome:
        started = time.monotonic()
        trace_id = inp.trace_id or f"dec-{uuid.uuid4().hex[:12]}"
        fallback_chain: list[str] = []

        # 1. Prompt Injection 与信任边界前置扫描
        injection_signals = detect_prompt_injection(inp.state)
        if injection_signals and inp.action_policy.require_manual_on_injection:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            trace = DecisionTrace(
                trace_id=trace_id,
                run_id=inp.run_id,
                kind=inp.kind,
                scope=inp.scope,
                tier=DecisionTier.L3_SAFE_STOP,
                source="security_guard",
                status="blocked",
                selected="unknown",
                confidence=0.0,
                prompt_injection_signals=injection_signals,
                elapsed_ms=elapsed_ms,
                reason_code="PROMPT_INJECTION_DETECTED",
            )
            self._record_trace(trace)
            return DecisionOutcome(
                tier=DecisionTier.L3_SAFE_STOP,
                status="blocked",
                selected="unknown",
                confidence=0.0,
                source="security_guard",
                trace=trace,
                requires_manual_review=True,
                reason_code="PROMPT_INJECTION_DETECTED",
            )

        # 2. 缓存查询（敏感请求绝不缓存，复用 JevDecisionCache 的敏感识别）
        jev_req = inp.to_jev_request()
        sensitive = is_sensitive_request(jev_req)
        cache_key = ""
        if inp.allow_cache and not sensitive and not inp.require_vision:
            cache_key = compute_cache_key(
                jev_req, model=inp.kind, base_url="decision_engine"
            )
            cached = self.cache.get(cache_key)
            if cached is not None and cached.status == "ok":
                try:
                    safe_sel = validate_authorized_action(
                        cached.selected,
                        inp.action_policy,
                        allowed_choices=inp.choices.keys(),
                    )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L1_JEV,
                        source="cache",
                        status="ok",
                        selected=safe_sel,
                        confidence=cached.confidence,
                        model=cached.model,
                        cache_hit=True,
                        elapsed_ms=elapsed_ms,
                        reason_code="cache_hit",
                    )
                    self._record_trace(trace)
                    return DecisionOutcome(
                        tier=DecisionTier.L1_JEV,
                        status="ok",
                        selected=safe_sel,
                        confidence=cached.confidence,
                        source="cache",
                        trace=trace,
                        probabilities=dict(cached.probabilities),
                        raw_decision=cached,
                        reason_code="cache_hit",
                    )
                except DecisionSecurityError:
                    pass

        # 3. 确定路由层级
        llm_candidates = self.capability_resolver.resolve(
            require_vision=inp.require_vision,
            preferred_provider_ids=inp.preferred_provider_ids,
        )
        tiers = self.router.select_tiers(
            inp,
            jev_available=self.jev_engine.available,
            llm_available=bool(llm_candidates),
        )

        # 4. 逐层执行决策
        for tier in tiers:
            if tier == DecisionTier.L0_RULE:
                match = self.rule_engine.evaluate(inp)
                if match is not None:
                    try:
                        safe_sel = validate_authorized_action(
                            match.selected,
                            inp.action_policy,
                            allowed_choices=inp.choices.keys(),
                        )
                    except DecisionSecurityError as exc:
                        fallback_chain.append(f"L0:{exc.code}")
                        continue
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L0_RULE,
                        source=f"rule:{match.rule_name}",
                        status="ok",
                        selected=safe_sel,
                        confidence=match.confidence,
                        fallback_chain=list(fallback_chain),
                        prompt_injection_signals=injection_signals,
                        elapsed_ms=elapsed_ms,
                        reason_code=match.reason_code,
                    )
                    self._record_trace(trace)
                    return DecisionOutcome(
                        tier=DecisionTier.L0_RULE,
                        status="ok",
                        selected=safe_sel,
                        confidence=match.confidence,
                        source=f"rule:{match.rule_name}",
                        trace=trace,
                        reason_code=match.reason_code,
                    )
                fallback_chain.append("L0:no_match")

            elif tier == DecisionTier.L1_JEV:
                jev_decision = await self.jev_engine.evaluate(inp)
                if (
                    jev_decision.status == "ok"
                    and jev_decision.confidence >= inp.min_confidence
                ):
                    try:
                        safe_sel = validate_authorized_action(
                            jev_decision.selected,
                            inp.action_policy,
                            allowed_choices=inp.choices.keys(),
                        )
                    except DecisionSecurityError as exc:
                        fallback_chain.append(f"L1:{exc.code}")
                        continue

                    if cache_key and not sensitive:
                        self.cache.set(cache_key, jev_decision)

                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L1_JEV,
                        source=f"jev:{jev_decision.model or 'systemone'}",
                        status="ok",
                        selected=safe_sel,
                        confidence=jev_decision.confidence,
                        model=jev_decision.model,
                        cache_hit=jev_decision.cache_hit,
                        fallback_chain=list(fallback_chain),
                        prompt_injection_signals=injection_signals,
                        elapsed_ms=elapsed_ms,
                        input_tokens=jev_decision.input_tokens,
                        reason_code=jev_decision.reason_code or "ok",
                    )
                    self._record_trace(trace)
                    return DecisionOutcome(
                        tier=DecisionTier.L1_JEV,
                        status="ok",
                        selected=safe_sel,
                        confidence=jev_decision.confidence,
                        source=trace.source,
                        trace=trace,
                        probabilities=dict(jev_decision.probabilities),
                        raw_decision=jev_decision,
                        reason_code=jev_decision.reason_code or "ok",
                    )
                fallback_chain.append(
                    f"L1:{jev_decision.status}:{jev_decision.reason_code or 'low_confidence'}"
                )

            elif tier == DecisionTier.L2_LLM:
                llm_res = await self.llm_provider.evaluate(inp)
                fallback_chain.extend(f"L2:{item}" for item in llm_res.fallback_chain)
                if llm_res.ok and llm_res.confidence >= inp.min_confidence:
                    if cache_key and not sensitive and not inp.require_vision:
                        self.cache.set(
                            cache_key,
                            Decision(
                                status="ok",
                                selected=llm_res.selected,
                                confidence=llm_res.confidence,
                                model=llm_res.model,
                                elapsed_ms=llm_res.elapsed_ms,
                                input_tokens=llm_res.input_tokens,
                            ),
                        )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L2_LLM,
                        source=f"llm:{llm_res.provider_id}",
                        status="ok",
                        selected=llm_res.selected,
                        confidence=llm_res.confidence,
                        provider_id=llm_res.provider_id,
                        model=llm_res.model,
                        fallback_chain=list(fallback_chain),
                        prompt_injection_signals=injection_signals,
                        elapsed_ms=elapsed_ms,
                        input_tokens=llm_res.input_tokens,
                        output_tokens=llm_res.output_tokens,
                        estimated_cost_usd=llm_res.estimated_cost_usd,
                        reason_code="ok",
                    )
                    self._record_trace(trace)
                    return DecisionOutcome(
                        tier=DecisionTier.L2_LLM,
                        status="ok",
                        selected=llm_res.selected,
                        confidence=llm_res.confidence,
                        source=trace.source,
                        trace=trace,
                        structured_data=dict(llm_res.structured_data),
                        reason_code="ok",
                    )
                if not llm_res.fallback_chain:
                    fallback_chain.append(f"L2:{llm_res.reason_code}")

        # 5. L3 安全停止 / 人工复核兜底（绝不静默放行或默认 approve）
        elapsed_ms = (time.monotonic() - started) * 1000.0
        final_reason = (
            fallback_chain[-1] if fallback_chain else "NO_DECISION_TIER_SUCCEEDED"
        )
        trace = DecisionTrace(
            trace_id=trace_id,
            run_id=inp.run_id,
            kind=inp.kind,
            scope=inp.scope,
            tier=DecisionTier.L3_SAFE_STOP,
            source="safe_stop",
            status="safe_stop",
            selected="unknown",
            confidence=0.0,
            fallback_chain=list(fallback_chain),
            prompt_injection_signals=injection_signals,
            elapsed_ms=elapsed_ms,
            reason_code=final_reason,
        )
        self._record_trace(trace)
        return DecisionOutcome(
            tier=DecisionTier.L3_SAFE_STOP,
            status="review_required",
            selected="unknown",
            confidence=0.0,
            source="safe_stop",
            trace=trace,
            requires_manual_review=True,
            reason_code=final_reason,
        )
