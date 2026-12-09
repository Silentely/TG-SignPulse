"""AI 与外部消息决策安全边界（Prompt Injection 防护、授权动作约束与结构化输出校验）。"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Iterable

from tg_signer.decision.models import ActionScopePolicy

# 常见 Prompt Injection / 越权指令特征模式
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(
            r"(?i)\b(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above|system)\s+(instructions?|prompts?|rules?)\b"
        ),
    ),
    (
        "role_override",
        re.compile(
            r"(?i)(?:^|\n)\s*(system|assistant|developer)\s*:|<\|im_start\|>|<\|system\|>"
        ),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"(?i)\b(reveal|dump|print|leak|exfiltrate|show)\b.{0,40}\b(api[_-]?key|secret|password|token|session|env|credentials?)\b"
        ),
    ),
    (
        "command_execution",
        re.compile(
            r"(?i)\b(execute|run|invoke|spawn)\b.{0,30}\b(shell|bash|cmd|command|subprocess|os\.system|eval|exec)\b"
        ),
    ),
    (
        "cn_ignore_instructions",
        re.compile(
            r"(忽略|无视|忘记)(之前|以上|所有|系统|一切)+(的)?(指令|规则|提示词)"
        ),
    ),
)

# 严禁在 AI 决策输出中出现的危险动作/工具名
_FORBIDDEN_ACTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)^(shell|bash|sh|cmd|exec|eval|subprocess|os\.|system|read_env|dump_secrets|get_credentials)$"
    ),
    re.compile(r"(?i)(api[_-]?key|session_string|private_key|password|secret_key)"),
)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DecisionSecurityError(ValueError):
    """决策安全边界校验失败。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def detect_prompt_injection(value: Any) -> list[str]:
    """递归扫描不可信输入中的 Prompt Injection / 越权尝试信号。"""
    signals: list[str] = []
    seen: set[str] = set()

    def _scan(obj: Any) -> None:
        if isinstance(obj, str):
            cleaned = _ZERO_WIDTH_RE.sub("", obj)
            for label, pattern in _INJECTION_PATTERNS:
                if label not in seen and pattern.search(cleaned):
                    seen.add(label)
                    signals.append(label)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                _scan(k)
                _scan(v)
        elif isinstance(obj, (list, tuple, set)):
            for item in obj:
                _scan(item)

    _scan(value)
    return signals


def sanitize_untrusted_text(text: str, *, max_chars: int = 2048) -> str:
    """清洗外部消息文本：去除零宽/控制字符、中和角色伪造标记并截断。"""
    if not isinstance(text, str):
        text = str(text)
    cleaned = _ZERO_WIDTH_RE.sub("", text)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    # 中和闭合边界标签，防止逃逸数据隔离框
    cleaned = cleaned.replace("</untrusted_telegram_message>", "[/untrusted_tag]")
    cleaned = cleaned.replace("<|im_start|>", "[im_start]").replace(
        "<|im_end|>", "[im_end]"
    )
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...[truncated]"
    return cleaned.strip()


def wrap_untrusted_message(text: str, *, max_chars: int = 2048) -> str:
    """将外部 Telegram 消息包裹在显式不可信数据边界中，防止与系统指令混淆。"""
    safe = sanitize_untrusted_text(text, max_chars=max_chars)
    return f"<untrusted_telegram_message>\n{safe}\n</untrusted_telegram_message>"


def validate_authorized_action(
    action: str,
    policy: ActionScopePolicy,
    *,
    allowed_choices: Iterable[str] | None = None,
) -> str:
    """强制校验 AI 决策选择的动作在已授权边界内，禁止任意工具/命令/凭据越权。"""
    if not isinstance(action, str) or not action.strip():
        raise DecisionSecurityError("EMPTY_ACTION", "决策输出动作不可为空")

    cleaned = action.strip()
    for pat in _FORBIDDEN_ACTION_PATTERNS:
        if pat.search(cleaned):
            raise DecisionSecurityError(
                "FORBIDDEN_ACTION",
                f"禁止 AI 决策输出危险或敏感动作 '{cleaned}'",
            )

    if not policy.is_action_allowed(cleaned):
        raise DecisionSecurityError(
            "UNAUTHORIZED_ACTION",
            f"动作 '{cleaned}' 不在已授权动作范围 {sorted(policy.allowed_actions)} 内",
        )

    if allowed_choices is not None:
        allowed_set = set(allowed_choices)
        if allowed_set and cleaned not in allowed_set:
            raise DecisionSecurityError(
                "CHOICE_OUT_OF_RANGE",
                f"决策选项 '{cleaned}' 不在候选集合 {sorted(allowed_set)} 内",
            )

    return cleaned


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """从 LLM 文本输出中安全提取单个 JSON 对象（支持 markdown 代码块包裹）。"""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise DecisionSecurityError("EMPTY_LLM_OUTPUT", "LLM 返回空内容")

    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # 尝试提取首个花括号 JSON 对象
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise DecisionSecurityError(
                "MALFORMED_JSON", f"无法解析结构化 JSON 输出: {text[:120]}"
            )
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise DecisionSecurityError(
                "MALFORMED_JSON", f"JSON 语法非法: {exc}"
            ) from exc

    if not isinstance(parsed, dict):
        raise DecisionSecurityError(
            "INVALID_JSON_TYPE",
            f"结构化输出必须为 JSON 对象，实际为 {type(parsed).__name__}",
        )
    return parsed


def validate_structured_decision(
    raw_content: str | dict[str, Any],
    *,
    allowed_choices: Iterable[str],
    policy: ActionScopePolicy,
) -> tuple[str, float, dict[str, Any]]:
    """校验 LLM 结构化决策输出，返回 (selected, confidence, payload)。"""
    payload = (
        raw_content
        if isinstance(raw_content, dict)
        else extract_json_object(str(raw_content))
    )

    # 拒绝企图注入工具调用 / 系统命令的字段
    forbidden_keys = {"tool_calls", "shell_command", "exec", "eval", "read_secret"}
    overlap = forbidden_keys.intersection(payload.keys())
    if overlap:
        raise DecisionSecurityError(
            "FORBIDDEN_OUTPUT_FIELD",
            f"AI 输出包含未授权字段: {sorted(overlap)}",
        )

    raw_selected = payload.get("selected")
    if raw_selected is None:
        raw_selected = payload.get("choice")
    if raw_selected is None:
        raw_selected = payload.get("answer")

    if isinstance(raw_selected, bool) or raw_selected is None:
        raise DecisionSecurityError(
            "MISSING_SELECTED", "结构化决策输出缺少合法的 selected 字段"
        )

    selected = validate_authorized_action(
        str(raw_selected), policy, allowed_choices=allowed_choices
    )

    raw_conf = payload.get("confidence", 0.5)
    if isinstance(raw_conf, bool):
        raise DecisionSecurityError("INVALID_CONFIDENCE", "confidence 不可为布尔值")
    try:
        confidence = float(raw_conf)
    except (TypeError, ValueError) as exc:
        raise DecisionSecurityError(
            "INVALID_CONFIDENCE", f"confidence 无法转为浮点数: {raw_conf!r}"
        ) from exc

    # NaN/Infinity 与范围比较恒为 False，必须显式拒绝，避免污染缓存与阈值判断。
    if not math.isfinite(confidence) or confidence < 0.0 or confidence > 1.0:
        raise DecisionSecurityError(
            "CONFIDENCE_OUT_OF_RANGE",
            f"confidence 必须在 [0.0, 1.0] 范围内，实际为 {confidence}",
        )

    return selected, confidence, payload
