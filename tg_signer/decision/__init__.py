"""TG-SignPulse 统一决策引擎（JEV + AI + 确定性规则 + 自愈验证）。"""

from __future__ import annotations

from tg_signer.decision.engine import (
    CachedDecisionEntry,
    DecisionCache,
    DecisionEngine,
    DecisionRouter,
)
from tg_signer.decision.jev_adapter import JEVSemanticEngine, SystemOneAdapter
from tg_signer.decision.models import (
    ActionScopePolicy,
    DecisionBudget,
    DecisionInput,
    DecisionOutcome,
    DecisionTier,
    DecisionTrace,
    ModelCapability,
)
from tg_signer.decision.providers import (
    AICallMetrics,
    BudgetTracker,
    CapabilityResolver,
    LLMDecisionProvider,
    LLMDecisionResult,
    ProviderRegistry,
    ProviderSpec,
)
from tg_signer.decision.rules import DeterministicRuleEngine, RuleMatch
from tg_signer.decision.security import (
    DecisionSecurityError,
    detect_prompt_injection,
    extract_json_object,
    sanitize_untrusted_text,
    validate_authorized_action,
    validate_structured_decision,
    wrap_untrusted_message,
)
from tg_signer.decision.self_healing import (
    RuleHealingProposal,
    RuleHealingStatus,
    RuleHealingValidator,
    SelfHealingGuardError,
)
from tg_signer.semantic.breaker import CircuitBreaker
from tg_signer.semantic.cache import JevDecisionCache

__all__ = [
    "ActionScopePolicy",
    "AICallMetrics",
    "BudgetTracker",
    "CachedDecisionEntry",
    "CapabilityResolver",
    "CircuitBreaker",
    "DecisionBudget",
    "DecisionCache",
    "DecisionEngine",
    "DecisionInput",
    "DecisionOutcome",
    "DecisionRouter",
    "DecisionSecurityError",
    "DecisionTier",
    "DecisionTrace",
    "DeterministicRuleEngine",
    "JevDecisionCache",
    "JEVSemanticEngine",
    "LLMDecisionProvider",
    "LLMDecisionResult",
    "ModelCapability",
    "ProviderRegistry",
    "ProviderSpec",
    "RuleHealingProposal",
    "RuleHealingStatus",
    "RuleHealingValidator",
    "RuleMatch",
    "SelfHealingGuardError",
    "SystemOneAdapter",
    "detect_prompt_injection",
    "extract_json_object",
    "sanitize_untrusted_text",
    "validate_authorized_action",
    "validate_structured_decision",
    "wrap_untrusted_message",
]
