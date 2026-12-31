"""统一决策引擎门面（DecisionEngine）与分级路由（DecisionRouter）。

架构结构：
DecisionEngine
├── DecisionRouter (L0 Rules -> L1 JEV -> L2 LLM/Vision -> L3 Safe Stop)
├── DeterministicRuleEngine (L0)
├── JEVSemanticEngine / SystemOneAdapter (L1，完整保留三态熔断与语义决策)
├── LLMDecisionProvider / ProviderRegistry / CapabilityResolver (L2)
├── DecisionCache (带真实 tier/source 元数据的 LRU 缓存，敏感请求绝不缓存)
├── CircuitBreaker (三态熔断)
└── DecisionTrace (全链路可观测追踪)
"""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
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


@dataclass(frozen=True)
class CachedDecisionEntry:
    """带真实决策层级与来源元数据的缓存条目（防止 L2 伪装成 L1）。"""

    tier: DecisionTier
    source: str
    decision: Decision
    provider_id: str = ""
    structured_data: dict[str, Any] = field(default_factory=dict)


class DecisionCache:
    """带 tier/source 元数据的短 TTL LRU 决策缓存。"""

    def __init__(
        self, maxsize: int = 500, ttl: float = 60.0, namespace: str = "decision_engine"
    ) -> None:
        self.maxsize = max(1, maxsize)
        self.ttl = max(0.1, ttl)
        self.namespace = namespace
        self._entries: OrderedDict[str, tuple[float, CachedDecisionEntry]] = (
            OrderedDict()
        )
        self.hits: int = 0
        self.misses: int = 0

    def _qualify(self, key: str) -> str:
        return f"{self.namespace}:{key}" if self.namespace else key

    def get_entry(
        self, key: str, now: float | None = None
    ) -> CachedDecisionEntry | None:
        q_key = self._qualify(key)
        ts_now = time.monotonic() if now is None else now
        if q_key not in self._entries:
            self.misses += 1
            return None
        entry_time, entry = self._entries[q_key]
        if ts_now - entry_time > self.ttl:
            del self._entries[q_key]
            self.misses += 1
            return None
        self._entries.move_to_end(q_key)
        self.hits += 1
        return CachedDecisionEntry(
            tier=entry.tier,
            source=entry.source,
            decision=replace(entry.decision, cache_hit=True),
            provider_id=entry.provider_id,
            structured_data=dict(entry.structured_data),
        )

    def set_entry(
        self, key: str, entry: CachedDecisionEntry, now: float | None = None
    ) -> None:
        q_key = self._qualify(key)
        ts_now = time.monotonic() if now is None else now
        if q_key in self._entries:
            self._entries.move_to_end(q_key)
        elif len(self._entries) >= self.maxsize:
            self._entries.popitem(last=False)
        self._entries[q_key] = (ts_now, entry)

    def clear(self) -> None:
        self._entries.clear()
        self.hits = 0
        self.misses = 0

    def stats(self) -> dict[str, Any]:
        total = self.hits + self.misses
        hit_rate = (self.hits / total) if total > 0 else 0.0
        return {
            "size": len(self._entries),
            "maxsize": self.maxsize,
            "ttl": self.ttl,
            "namespace": self.namespace,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(hit_rate, 4),
        }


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
        cache: DecisionCache | JevDecisionCache | None = None,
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
        self.cache: DecisionCache | JevDecisionCache = (
            cache
            if cache is not None
            else DecisionCache(maxsize=500, ttl=60.0, namespace="decision_engine")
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

    def _lookup_cache(
        self,
        cache_key: str,
        inp: DecisionInput,
        allowed_tiers: set[DecisionTier],
    ) -> CachedDecisionEntry | None:
        """读取缓存并强制校验 allowed_tiers、min_confidence 与动作授权边界。"""
        entry: CachedDecisionEntry | None = None
        if isinstance(self.cache, DecisionCache):
            entry = self.cache.get_entry(cache_key)
        else:
            raw = self.cache.get(cache_key)
            if raw is not None:
                entry = CachedDecisionEntry(
                    tier=DecisionTier.L1_JEV,
                    source=f"jev:{raw.model or 'systemone'}",
                    decision=raw,
                )

        if entry is None or entry.decision.status != "ok":
            return None
        # 严格校验缓存来源 tier 在本次允许的 allowed_tiers 内
        if entry.tier not in allowed_tiers:
            return None
        # 严格校验缓存置信度满足本次 min_confidence 门槛
        if entry.decision.confidence < inp.min_confidence:
            return None
        return entry

    def _store_cache(self, cache_key: str, entry: CachedDecisionEntry) -> None:
        if isinstance(self.cache, DecisionCache):
            self.cache.set_entry(cache_key, entry)
        elif entry.tier == DecisionTier.L1_JEV:
            # 兼容外部传入纯 JevDecisionCache 时，仅写入真实 L1_JEV 条目，绝不把 L2 伪装为 L1
            self.cache.set(cache_key, entry.decision)

    async def decide(
        self,
        inp: DecisionInput,
        *,
        timeout_seconds: float | None = None,
    ) -> DecisionOutcome:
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

        # 2. 先经 DecisionRouter 计算本次允许的决策层级
        llm_candidates = self.capability_resolver.resolve(
            require_vision=inp.require_vision,
            preferred_provider_ids=inp.preferred_provider_ids,
        )
        tiers = self.router.select_tiers(
            inp,
            jev_available=self.jev_engine.available,
            llm_available=bool(llm_candidates),
        )
        allowed_tier_set = set(tiers)

        # 3. 缓存查询（敏感请求绝不缓存；命中后严格按 allowed_tiers / min_confidence 过滤并返回真实 tier）
        jev_req = inp.to_jev_request()
        sensitive = is_sensitive_request(jev_req)
        cache_key = ""
        if inp.allow_cache and not sensitive and not inp.require_vision:
            cache_key = compute_cache_key(
                jev_req, model=inp.kind, base_url="decision_engine"
            )
            cached_entry = self._lookup_cache(cache_key, inp, allowed_tier_set)
            if cached_entry is not None:
                try:
                    safe_sel = validate_authorized_action(
                        cached_entry.decision.selected,
                        inp.action_policy,
                        allowed_choices=inp.choices.keys(),
                    )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=cached_entry.tier,
                        source=f"cache:{cached_entry.source}",
                        status="ok",
                        selected=safe_sel,
                        confidence=cached_entry.decision.confidence,
                        provider_id=cached_entry.provider_id,
                        model=cached_entry.decision.model,
                        cache_hit=True,
                        elapsed_ms=elapsed_ms,
                        reason_code="cache_hit",
                    )
                    self._record_trace(trace)
                    return DecisionOutcome(
                        tier=cached_entry.tier,
                        status="ok",
                        selected=safe_sel,
                        confidence=cached_entry.decision.confidence,
                        source=trace.source,
                        trace=trace,
                        probabilities=dict(cached_entry.decision.probabilities),
                        structured_data=dict(cached_entry.structured_data),
                        raw_decision=cached_entry.decision,
                        reason_code="cache_hit",
                    )
                except DecisionSecurityError:
                    pass

        # 4. 逐层执行决策
        last_jev_decision: Decision | None = None
        for tier in tiers:
            remaining = (
                timeout_seconds - (time.monotonic() - started)
                if timeout_seconds is not None
                else None
            )
            if (
                tier in (DecisionTier.L1_JEV, DecisionTier.L2_LLM)
                and remaining is not None
                and remaining <= 0
            ):
                fallback_chain.append("DEADLINE_EXCEEDED")
                break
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
                jev_decision = await self.jev_engine.evaluate(
                    inp, timeout_seconds=remaining
                )
                last_jev_decision = jev_decision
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

                    source_label = f"jev:{jev_decision.model or 'systemone'}"
                    if cache_key and not sensitive:
                        self._store_cache(
                            cache_key,
                            CachedDecisionEntry(
                                tier=DecisionTier.L1_JEV,
                                source=source_label,
                                decision=jev_decision,
                            ),
                        )

                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L1_JEV,
                        source=source_label,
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
                        source=source_label,
                        trace=trace,
                        probabilities=dict(jev_decision.probabilities),
                        raw_decision=jev_decision,
                        reason_code=jev_decision.reason_code or "ok",
                    )
                fallback_chain.append(
                    f"L1:{jev_decision.status}:{jev_decision.reason_code or 'low_confidence'}"
                )

            elif tier == DecisionTier.L2_LLM:
                llm_res = await self.llm_provider.evaluate(
                    inp, timeout_seconds=remaining
                )
                fallback_chain.extend(f"L2:{item}" for item in llm_res.fallback_chain)
                if llm_res.ok and llm_res.confidence >= inp.min_confidence:
                    source_label = f"llm:{llm_res.provider_id}"
                    llm_decision = Decision(
                        status="ok",
                        selected=llm_res.selected,
                        confidence=llm_res.confidence,
                        model=llm_res.model,
                        elapsed_ms=llm_res.elapsed_ms,
                        input_tokens=llm_res.input_tokens,
                    )
                    if cache_key and not sensitive and not inp.require_vision:
                        self._store_cache(
                            cache_key,
                            CachedDecisionEntry(
                                tier=DecisionTier.L2_LLM,
                                source=source_label,
                                decision=llm_decision,
                                provider_id=llm_res.provider_id,
                                structured_data=dict(llm_res.structured_data),
                            ),
                        )
                    elapsed_ms = (time.monotonic() - started) * 1000.0
                    trace = DecisionTrace(
                        trace_id=trace_id,
                        run_id=inp.run_id,
                        kind=inp.kind,
                        scope=inp.scope,
                        tier=DecisionTier.L2_LLM,
                        source=source_label,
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
                        source=source_label,
                        trace=trace,
                        structured_data=dict(llm_res.structured_data),
                        raw_decision=llm_decision,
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
            raw_decision=last_jev_decision,
            requires_manual_review=True,
            reason_code=final_reason,
        )
