from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class ErrorCategory(str, Enum):
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    FLOOD_WAIT = "flood_wait"
    SESSION_INVALID = "session_invalid"
    PERMISSION_DENIED = "permission_denied"
    TRANSIENT_NETWORK = "transient_network"
    UNCERTAIN_SIDE_EFFECT = "uncertain_side_effect"
    NON_RETRYABLE_BUSINESS = "non_retryable_business"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ErrorClassification:
    category: ErrorCategory
    failure_code: str
    retryable: bool
    retry_after_seconds: Optional[float] = None
    message: str = ""


_FLOOD_WAIT_RE = re.compile(
    r"(?:flood[_\s-]*wait|wait of|retry after)\D*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

_SESSION_INVALID_MARKERS = (
    "auth_key_unregistered",
    "auth_key_invalid",
    "auth_key_duplicated",
    "session_revoked",
    "session_expired",
    "user_deactivated",
    "unauthorized",
    "session invalid",
)

_PERMISSION_MARKERS = (
    "chat_write_forbidden",
    "user_banned_in_channel",
    "channel_private",
    "forbidden",
    "permission denied",
    "not authorized",
)

_TRANSIENT_NETWORK_MARKERS = (
    "connection reset",
    "connection refused",
    "broken pipe",
    "network is unreachable",
    "temporary failure in name resolution",
    "timed out",
    "timeout",
    "database is locked",
    "sqlite_busy",
)


def is_retry_blocked(exc: BaseException | None) -> bool:
    """网关已接管重试，或异常明确要求停止重试。"""
    return bool(
        getattr(exc, "gateway_retried", False) or getattr(exc, "non_retryable", False)
    )


class ErrorClassifier:
    """Centralized exception classifier for Automation Runtime."""

    def classify(self, exc: BaseException) -> ErrorClassification:
        exc_name = type(exc).__name__
        exc_name_lower = exc_name.lower()
        msg = str(exc) or exc_name
        msg_lower = msg.lower()
        failure_code_attr = getattr(exc, "failure_code", None)
        retryable = not getattr(exc, "non_retryable", False)

        if isinstance(exc, asyncio.CancelledError):
            return ErrorClassification(
                category=ErrorCategory.CANCELLED,
                failure_code="runtime_cancelled",
                retryable=False,
                message=msg,
            )

        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return ErrorClassification(
                category=ErrorCategory.TIMEOUT,
                failure_code="runtime_timeout",
                retryable=retryable,
                message=msg,
            )

        if (
            "floodwait" in exc_name_lower
            or "flood_wait" in msg_lower
            or (
                getattr(exc, "VALUE_NAME", None) == "seconds"
                and any(base.__name__ == "Flood" for base in type(exc).__mro__)
            )
        ):
            retry_after = self._extract_flood_wait_seconds(exc, msg)
            return ErrorClassification(
                category=ErrorCategory.FLOOD_WAIT,
                failure_code="telegram_flood_wait",
                retryable=retryable,
                retry_after_seconds=retry_after,
                message=msg,
            )

        if (
            "unauthorized" in exc_name_lower
            or "authkey" in exc_name_lower
            or "sessionrevoked" in exc_name_lower
            or "sessionexpired" in exc_name_lower
            or any(m in msg_lower for m in _SESSION_INVALID_MARKERS)
        ):
            return ErrorClassification(
                category=ErrorCategory.SESSION_INVALID,
                failure_code="telegram_session_invalid",
                retryable=False,
                message=msg,
            )

        if (
            "forbidden" in exc_name_lower
            or isinstance(exc, PermissionError)
            or any(m in msg_lower for m in _PERMISSION_MARKERS)
        ):
            return ErrorClassification(
                category=ErrorCategory.PERMISSION_DENIED,
                failure_code="permission_denied",
                retryable=False,
                message=msg,
            )

        if (
            "uncertain" in exc_name_lower
            or "uncertain" in msg_lower
            or "unknownoperation" in exc_name_lower
            or failure_code_attr in {"operation_unknown", "uncertain_side_effect"}
        ):
            return ErrorClassification(
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                failure_code=str(failure_code_attr or "uncertain_side_effect"),
                retryable=False,
                message=msg,
            )

        if isinstance(exc, (ConnectionError, OSError)) or any(
            m in msg_lower for m in _TRANSIENT_NETWORK_MARKERS
        ):
            return ErrorClassification(
                category=ErrorCategory.TRANSIENT_NETWORK,
                failure_code="transient_network",
                retryable=retryable,
                message=msg,
            )

        if (
            isinstance(exc, (ValueError, KeyError, TypeError))
            or getattr(exc, "non_retryable", False) is True
        ):
            return ErrorClassification(
                category=ErrorCategory.NON_RETRYABLE_BUSINESS,
                failure_code=str(failure_code_attr or f"invalid_{exc_name_lower}"),
                retryable=False,
                message=msg,
            )

        # 领域异常可显式声明重试语义（如运行时停机/队列容量暂满）。务必放在
        # FloodWait/超时/会话/权限等已知分类之后，避免泛化的 retryable 掩蔽
        # 真实错误类别或丢失 retry_after_seconds。
        explicit_retryable = getattr(exc, "retryable", None)
        if isinstance(explicit_retryable, bool):
            return ErrorClassification(
                category=ErrorCategory.UNKNOWN,
                failure_code=str(failure_code_attr or f"unknown_{exc_name_lower}"),
                retryable=explicit_retryable,
                message=msg,
            )

        return ErrorClassification(
            category=ErrorCategory.UNKNOWN,
            failure_code=f"unknown_{exc_name_lower}",
            retryable=False,
            message=msg,
        )

    @staticmethod
    def _extract_flood_wait_seconds(exc: BaseException, msg: str) -> Optional[float]:
        val = getattr(exc, "value", None)
        if isinstance(val, (int, float)) and val >= 0:
            return float(val)
        match = _FLOOD_WAIT_RE.search(msg)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
        return None
