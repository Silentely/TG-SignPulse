"""L0 确定性规则引擎（DeterministicRuleEngine）。

在调用 JEV (L1) 或 LLM (L2) 前优先执行零延迟、零费用的确定性规则匹配。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from tg_signer.decision.models import DecisionInput


@dataclass(frozen=True)
class RuleMatch:
    """确定性规则命中结果。"""

    rule_name: str
    selected: str
    confidence: float = 1.0
    reason_code: str = "deterministic_rule_match"


RuleMatcher = Callable[[DecisionInput], RuleMatch | None]


@dataclass
class RegisteredRule:
    name: str
    matcher: RuleMatcher
    kinds: tuple[str, ...] = ()
    priority: int = 100


class DeterministicRuleEngine:
    """L0 确定性规则引擎：按优先级执行规则，首个命中即返回。"""

    def __init__(self) -> None:
        self._rules: list[RegisteredRule] = []

    def register(
        self,
        name: str,
        matcher: RuleMatcher,
        *,
        kinds: tuple[str, ...] = (),
        priority: int = 100,
    ) -> None:
        self._rules = [r for r in self._rules if r.name != name]
        self._rules.append(
            RegisteredRule(name=name, matcher=matcher, kinds=kinds, priority=priority)
        )
        self._rules.sort(key=lambda r: (r.priority, r.name))

    def unregister(self, name: str) -> bool:
        before = len(self._rules)
        self._rules = [r for r in self._rules if r.name != name]
        return len(self._rules) < before

    def register_regex_rule(
        self,
        name: str,
        *,
        pattern: str,
        selected: str,
        field_name: str = "message_text",
        kinds: tuple[str, ...] = (),
        priority: int = 100,
        flags: int = re.IGNORECASE,
    ) -> None:
        """便捷注册基于正则的文本匹配规则。"""
        compiled = re.compile(pattern, flags)

        def _matcher(inp: DecisionInput) -> RuleMatch | None:
            if selected not in inp.choices:
                return None
            raw = inp.state.get(field_name)
            if not isinstance(raw, str) or not raw:
                return None
            if compiled.search(raw):
                return RuleMatch(
                    rule_name=name,
                    selected=selected,
                    confidence=1.0,
                    reason_code="regex_match",
                )
            return None

        self.register(name, _matcher, kinds=kinds, priority=priority)

    def evaluate(self, inp: DecisionInput) -> RuleMatch | None:
        for rule in self._rules:
            if rule.kinds and inp.kind not in rule.kinds:
                continue
            match = rule.matcher(inp)
            if match is not None:
                return match
        return None

    def list_rules(self) -> list[str]:
        return [r.name for r in self._rules]
