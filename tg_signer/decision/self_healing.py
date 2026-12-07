"""规则自愈建议验证流程（Rule Self-Healing Validation Gate）。

核心安全红线：
- 规则自愈建议绝对不得未经验证或审批直接修改正在运行的任务配置；
- 必须严格经过 DRAFT → VALIDATED（静态路径/白名单校验）→ VERIFIED（回放/影子验证）→ APPROVED（人工确认）→ APPLIED（配置版本匹配且任务非运行态）五阶段；
- 禁止越权修改调度时间、账号、Session、凭据或任意非白名单字段。
"""

from __future__ import annotations

import copy
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

ALLOWED_HEALING_LEAVES: dict[str, tuple[str, ...]] = {
    "success_text": ("reply_success_patterns", "success_patterns"),
    "button_label": ("text",),
    "monitor_intent": ("intent",),
}

FORBIDDEN_PATCH_PREFIXES: tuple[str, ...] = (
    "/sign_at",
    "/random_seconds",
    "/sign_interval",
    "/account",
    "/session",
    "/credentials",
    "/api_id",
    "/api_hash",
)


class RuleHealingStatus(str, Enum):
    DRAFT = "draft"
    VALIDATED = "validated"
    VERIFIED = "verified"
    APPROVED = "approved"
    APPLIED = "applied"
    REJECTED = "rejected"


class SelfHealingGuardError(ValueError):
    """规则自愈门禁阻断异常。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass
class RuleHealingProposal:
    """规则自愈建议实体。"""

    proposal_id: str
    task_name: str
    account_name: str
    kind: str  # success_text / button_label / monitor_intent
    path: str  # RFC 6901 JSON Pointer under /chats/...
    old_value: Any
    proposed_value: Any
    source_config_revision: str
    evidence_trace_ids: list[str] = field(default_factory=list)
    status: RuleHealingStatus = RuleHealingStatus.DRAFT
    validation_notes: list[str] = field(default_factory=list)
    verification_passed: bool = False
    approved_by: str = ""
    rejection_reason: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @classmethod
    def create(
        cls,
        *,
        task_name: str,
        account_name: str,
        kind: str,
        path: str,
        old_value: Any,
        observed_value: str,
        source_config_revision: str,
        reviewer_intent: str | None = None,
        evidence_trace_ids: list[str] | None = None,
    ) -> RuleHealingProposal:
        if kind not in ALLOWED_HEALING_LEAVES:
            raise SelfHealingGuardError(
                "UNSUPPORTED_HEALING_KIND", f"不支持的自愈建议类型: {kind}"
            )
        if kind == "success_text":
            new_val: Any = list(old_value) if isinstance(old_value, list) else []
            escaped = re.escape(observed_value.strip())
            if not escaped:
                raise SelfHealingGuardError("EMPTY_OBSERVED_VALUE", "观测文本不可为空")
            if escaped not in new_val:
                new_val.append(escaped)
        elif kind == "button_label":
            new_val = observed_value.strip()
            if not new_val:
                raise SelfHealingGuardError("EMPTY_BUTTON_LABEL", "按钮文本不可为空")
        else:
            if not reviewer_intent or not reviewer_intent.strip():
                raise SelfHealingGuardError(
                    "REVIEWER_INTENT_REQUIRED",
                    "监听意图改写必须由审核人显式指定 reviewer_intent",
                )
            new_val = reviewer_intent.strip()

        return cls(
            proposal_id=f"heal-{uuid.uuid4().hex[:12]}",
            task_name=task_name,
            account_name=account_name,
            kind=kind,
            path=path,
            old_value=copy.deepcopy(old_value),
            proposed_value=new_val,
            source_config_revision=source_config_revision,
            evidence_trace_ids=list(evidence_trace_ids or []),
        )


def _apply_pointer_patch(
    config: dict[str, Any], path: str, value: Any
) -> dict[str, Any]:
    tokens = [
        t.replace("~1", "/").replace("~0", "~") for t in path.strip("/").split("/")
    ]
    target = copy.deepcopy(config)
    curr: Any = target
    for token in tokens[:-1]:
        if isinstance(curr, list):
            if not token.isdigit() or not (0 <= int(token) < len(curr)):
                raise SelfHealingGuardError(
                    "PATCH_TARGET_NOT_FOUND", f"列表索引非法或越界: {token}"
                )
            curr = curr[int(token)]
        elif isinstance(curr, dict):
            if token not in curr:
                raise SelfHealingGuardError(
                    "PATCH_TARGET_NOT_FOUND", f"配置路径键不存在: {token}"
                )
            curr = curr[token]
        else:
            raise SelfHealingGuardError(
                "PATCH_TARGET_NOT_FOUND", f"非容器节点无法导航: {token}"
            )
    leaf = tokens[-1]
    if not isinstance(curr, dict):
        raise SelfHealingGuardError(
            "PATCH_TARGET_NOT_FOUND", f"目标父节点不是对象: {path}"
        )
    curr[leaf] = copy.deepcopy(value)
    return target


class RuleHealingValidator:
    """规则自愈建议的静态校验、影子回放验证、人工审批与应用门禁。"""

    def validate_static(self, proposal: RuleHealingProposal) -> RuleHealingProposal:
        if proposal.status not in (
            RuleHealingStatus.DRAFT,
            RuleHealingStatus.VALIDATED,
        ):
            raise SelfHealingGuardError(
                "INVALID_PROPOSAL_STATE",
                f"当前状态 {proposal.status.value} 不可执行静态校验",
            )

        path = (proposal.path or "").strip()
        if not path.startswith("/chats/"):
            raise SelfHealingGuardError(
                "FORBIDDEN_PATCH_PATH",
                f"自愈补丁路径必须位于 /chats/ 之下，实际为 '{path}'",
            )
        if any(path.startswith(prefix) for prefix in FORBIDDEN_PATCH_PREFIXES):
            raise SelfHealingGuardError(
                "FORBIDDEN_PATCH_PATH", f"禁止修改受保护路径 '{path}'"
            )

        tokens = [
            t.replace("~1", "/").replace("~0", "~") for t in path.strip("/").split("/")
        ]
        if len(tokens) < 3:
            raise SelfHealingGuardError("INVALID_PATCH_DEPTH", f"路径深度不足: {path}")

        allowed_leaves = ALLOWED_HEALING_LEAVES.get(proposal.kind, ())
        if tokens[-1] not in allowed_leaves:
            raise SelfHealingGuardError(
                "FORBIDDEN_LEAF_FIELD",
                f"类型 '{proposal.kind}' 不允许修改字段 '{tokens[-1]}'",
            )

        proposal.status = RuleHealingStatus.VALIDATED
        proposal.validation_notes.append("static_whitelist_passed")
        return proposal

    def verify_with_replay(
        self,
        proposal: RuleHealingProposal,
        current_config: dict[str, Any],
        verifier: Callable[[dict[str, Any]], bool],
    ) -> RuleHealingProposal:
        """在不触碰生产配置的前提下，对补丁副本执行回放/影子验证。"""
        if proposal.status != RuleHealingStatus.VALIDATED:
            raise SelfHealingGuardError(
                "STATIC_VALIDATION_REQUIRED",
                "必须先通过静态白名单校验（VALIDATED）才能执行回放验证",
            )
        patched_copy = _apply_pointer_patch(
            current_config, proposal.path, proposal.proposed_value
        )
        passed = bool(verifier(patched_copy))
        proposal.verification_passed = passed
        if not passed:
            proposal.status = RuleHealingStatus.REJECTED
            proposal.rejection_reason = "replay_verification_failed"
            raise SelfHealingGuardError(
                "VERIFICATION_FAILED", "回放验证未通过，已拒绝自愈建议"
            )
        proposal.status = RuleHealingStatus.VERIFIED
        proposal.validation_notes.append("replay_verification_passed")
        return proposal

    def approve(
        self, proposal: RuleHealingProposal, *, reviewer: str
    ) -> RuleHealingProposal:
        if (
            proposal.status != RuleHealingStatus.VERIFIED
            or not proposal.verification_passed
        ):
            raise SelfHealingGuardError(
                "VERIFICATION_REQUIRED",
                "仅允许审批已通过回放验证（VERIFIED）的自愈建议",
            )
        if not reviewer or not reviewer.strip():
            raise SelfHealingGuardError("REVIEWER_REQUIRED", "审批人标识不可为空")
        proposal.approved_by = reviewer.strip()
        proposal.status = RuleHealingStatus.APPROVED
        proposal.validation_notes.append(f"approved_by:{proposal.approved_by}")
        return proposal

    def reject(
        self, proposal: RuleHealingProposal, *, reason: str
    ) -> RuleHealingProposal:
        proposal.status = RuleHealingStatus.REJECTED
        proposal.rejection_reason = reason.strip() or "rejected"
        return proposal

    def apply_to_config(
        self,
        proposal: RuleHealingProposal,
        current_config: dict[str, Any],
        *,
        current_config_revision: str,
        is_task_running: bool = False,
    ) -> dict[str, Any]:
        """受控应用自愈补丁：硬性禁止修改正在执行的任务或未经审批/版本漂移的配置。"""
        if is_task_running:
            raise SelfHealingGuardError(
                "TASK_CURRENTLY_RUNNING",
                f"任务 '{proposal.task_name}' 正在执行中，严禁直接修改运行中任务配置",
            )
        if proposal.status != RuleHealingStatus.APPROVED:
            raise SelfHealingGuardError(
                "APPROVAL_REQUIRED",
                f"自愈建议状态为 '{proposal.status.value}'，必须经验证并人工审批后方可应用",
            )
        if (
            proposal.source_config_revision
            and current_config_revision != proposal.source_config_revision
        ):
            raise SelfHealingGuardError(
                "CONFIG_REVISION_MISMATCH",
                "目标任务配置版本已变更，拒绝应用过期自愈补丁",
            )

        updated = _apply_pointer_patch(
            current_config, proposal.path, proposal.proposed_value
        )
        proposal.status = RuleHealingStatus.APPLIED
        return updated
