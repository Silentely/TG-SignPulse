"""统一决策引擎（Decision Engine）核心数据模型。

定义分级决策层级（L0-L3）、模型能力声明、预算控制、授权动作边界与决策追踪。
不依赖 FastAPI / backend，保持核心运行时零框架耦合。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, FrozenSet

from tg_signer.semantic.models import Decision, DecisionRequest


class DecisionTier(str, Enum):
    """分级决策层级。"""

    L0_RULE = "L0_RULE"
    L1_JEV = "L1_JEV"
    L2_LLM = "L2_LLM"
    L3_SAFE_STOP = "L3_SAFE_STOP"


@dataclass(frozen=True)
class ModelCapability:
    """模型与供应商能力声明（明确区分文本、视觉与结构化输出能力）。"""

    supports_text: bool = True
    supports_vision: bool = False
    supports_json_schema: bool = False
    max_input_tokens: int = 8192
    cost_per_1k_input_tokens: float = 0.0
    cost_per_1k_output_tokens: float = 0.0
    provider_type: str = "openai"  # openai (含 AxonHub 等兼容网关) / cloudflare / jev

    def estimate_cost(self, input_tokens: int, output_tokens: int = 0) -> float:
        in_cost = (max(0, input_tokens) / 1000.0) * max(
            0.0, self.cost_per_1k_input_tokens
        )
        out_cost = (max(0, output_tokens) / 1000.0) * max(
            0.0, self.cost_per_1k_output_tokens
        )
        return round(in_cost + out_cost, 8)


@dataclass(frozen=True)
class DecisionBudget:
    """AI / 决策调用预算与并发约束。"""

    max_calls: int = 100
    max_total_tokens: int = 200_000
    max_cost_usd: float = 1.0
    max_concurrency: int = 4
    timeout_seconds: float = 15.0


@dataclass(frozen=True)
class ActionScopePolicy:
    """AI 决策动作授权边界。

    AI 输出绝不允许获得任意工具、系统命令或敏感凭据访问权限；
    仅允许在显式授权的动作名称与候选值范围内作出选择。
    """

    allowed_actions: FrozenSet[str] = field(default_factory=frozenset)
    allow_system_commands: bool = False
    allow_arbitrary_tools: bool = False
    allow_credential_access: bool = False
    require_manual_on_injection: bool = True

    def is_action_allowed(self, action: str) -> bool:
        if not self.allowed_actions:
            return True
        return action in self.allowed_actions


@dataclass(frozen=True)
class DecisionInput:
    """进入 DecisionEngine 的统一决策请求。"""

    kind: str  # result / button / triage / monitor / captcha / custom
    scope: str
    state: dict[str, Any]
    choices: dict[str, str]
    instructions: str = ""
    request_key: str = ""
    config_revision: str = ""
    run_id: str = ""
    trace_id: str = ""
    require_vision: bool = False
    image_base64: str | None = None
    allowed_tiers: tuple[DecisionTier, ...] = (
        DecisionTier.L0_RULE,
        DecisionTier.L1_JEV,
        DecisionTier.L2_LLM,
        DecisionTier.L3_SAFE_STOP,
    )
    action_policy: ActionScopePolicy = field(default_factory=ActionScopePolicy)
    preferred_provider_ids: tuple[str, ...] = ()
    allow_cache: bool = True
    min_confidence: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_jev_request(self) -> DecisionRequest:
        return DecisionRequest(
            kind=self.kind,
            scope=self.scope,
            state=dict(self.state),
            choices=dict(self.choices),
            instructions=self.instructions,
            request_key=self.request_key or uuid.uuid4().hex[:12],
            config_revision=self.config_revision,
        )


@dataclass
class DecisionTrace:
    """单次决策全链路追踪记录（来源、可信度、耗时、Token、费用与回退链）。"""

    trace_id: str
    run_id: str
    kind: str
    scope: str
    tier: DecisionTier
    source: str  # rule:<name> / jev:<model> / llm:<provider_id> / safe_stop
    status: str  # ok / escalated / budget_exceeded / blocked / error / safe_stop
    selected: str = "unknown"
    confidence: float = 0.0
    provider_id: str = ""
    model: str = ""
    cache_hit: bool = False
    fallback_chain: list[str] = field(default_factory=list)
    prompt_injection_signals: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    reason_code: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "run_id": self.run_id,
            "kind": self.kind,
            "scope": self.scope,
            "tier": self.tier.value,
            "source": self.source,
            "status": self.status,
            "selected": self.selected,
            "confidence": self.confidence,
            "provider_id": self.provider_id,
            "model": self.model,
            "cache_hit": self.cache_hit,
            "fallback_chain": list(self.fallback_chain),
            "prompt_injection_signals": list(self.prompt_injection_signals),
            "elapsed_ms": round(self.elapsed_ms, 2),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 8),
            "reason_code": self.reason_code,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class DecisionOutcome:
    """DecisionEngine 统一决策输出。"""

    tier: DecisionTier
    status: str  # ok / safe_stop / review_required / blocked / budget_exceeded
    selected: str
    confidence: float
    source: str
    trace: DecisionTrace
    probabilities: dict[str, float] = field(default_factory=dict)
    structured_data: dict[str, Any] = field(default_factory=dict)
    raw_decision: Decision | None = None
    requires_manual_review: bool = False
    reason_code: str = ""

    @property
    def is_accepted(self) -> bool:
        return self.status == "ok" and not self.requires_manual_review
