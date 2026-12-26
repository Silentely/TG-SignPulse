from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DecisionRequest:
    kind: str
    scope: str
    state: dict[str, Any]
    choices: dict[str, str]
    instructions: str
    request_key: str
    config_revision: str
    truncated: bool = False


@dataclass(frozen=True)
class Decision:
    status: str
    selected: str = "unknown"
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float = 0.0
    model: str = ""
    elapsed_ms: float = 0.0
    input_tokens: int = 0
    reason_code: str = ""
    http_status: int | None = None
    error_message: str = ""
    attempts: int = 1
    breaker: str = "closed"
    cache_hit: bool = False
    truncated: bool = False

    @property
    def latency_ms(self) -> float:
        return self.elapsed_ms


@dataclass(frozen=True)
class SemanticResultPolicy:
    mode: str = "off"
    goal: str = ""
    min_probability: float = 0.93
    min_margin: float = 0.25


@dataclass(frozen=True)
class SemanticButtonPolicy:
    mode: str = "off"
    goal: str = ""
    min_probability: float = 0.98
    min_margin: float = 0.30


@dataclass(frozen=True)
class SemanticTriagePolicy:
    mode: str = "off"
    min_probability: float = 0.97
    min_margin: float = 0.25


@dataclass(frozen=True)
class MonitorPolicy:
    mode: str = "off"
    source: str = "keyword_refine"
    intent: str = ""
    min_probability: float = 0.90
    min_margin: float = 0.20


class SemanticReviewRequired(RuntimeError):
    """语义判定需人工复核，整流程受控停止"""

    non_retryable: bool = True
    failure_code: str = "semantic_review_required"
    semantic_disposition: str = "review"


class SemanticStopRequested(RuntimeError):
    """语义判定要求终止执行，整流程受控停止"""

    non_retryable: bool = True
    failure_code: str = "semantic_stop_requested"
    semantic_disposition: str = "stop"


TriagePolicy = SemanticTriagePolicy
ResultPolicy = SemanticResultPolicy
ButtonPolicy = SemanticButtonPolicy

# 业务权威配置修订的单一未知常量。
# 约定：config_revision(config) 计算的 SHA-256 字符串是业务权威修订；
# ORM SignTaskModel.revision 整型列仅用于镜像行并发乐观锁（CAS），并非业务修订。
CONFIG_REVISION_UNKNOWN: str = ""
_LEGACY_UNKNOWN_CONFIG_REVISIONS: frozenset[str] = frozenset({"v0"})
VOLATILE_CONFIG_KEYS: frozenset[str] = frozenset(
    {"last_run", "revision", "last_run_account_name"}
)


def normalize_config_revision(raw: Any) -> str:
    """归一化业务配置修订值。

    - ``config_revision`` SHA-256 字符串为业务权威修订（ORM 整型 ``revision`` 仅用于镜像行 CAS）。
    - ``None``、空白字符串以及历史占位符（如 ``'v0'``）统一归一为 ``CONFIG_REVISION_UNKNOWN``。
    - 其余值去首尾空白后原样返回。
    """
    value = str(raw or "").strip()
    if not value or value in _LEGACY_UNKNOWN_CONFIG_REVISIONS:
        return CONFIG_REVISION_UNKNOWN
    return value


def config_revision(config: dict[str, Any]) -> str:
    """计算任务配置的确定性业务权威 SHA-256 修订哈希。

    排除顶层派生/运行时易变字段（``VOLATILE_CONFIG_KEYS``：``last_run``、``revision``、
    ``last_run_account_name``），确保同一业务配置无论是否携带视图派生字段均产生稳定哈希。
    ORM ``SignTaskModel.revision`` 整型列仅用于镜像行并发 CAS，与本函数返回值无关。
    """
    business = {
        key: value for key, value in config.items() if key not in VOLATILE_CONFIG_KEYS
    }
    raw = json.dumps(
        business,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
