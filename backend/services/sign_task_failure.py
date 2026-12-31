"""
签到任务失败分类与判定

从 SignTaskService 抽离的纯逻辑，便于单测与复用，避免与执行流程耦合。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Optional, Union

from tg_signer.reply_settings import is_daily_terminal_failure


class FailureCategory(str, Enum):
    """任务失败类别，供日志/诊断/通知使用。"""

    NONE = "none"
    SESSION_INVALID = "session_invalid"
    FLOOD_WAIT = "flood_wait"
    AI_TIMEOUT = "ai_timeout"
    AI_ERROR = "ai_error"
    BUTTON_NOT_FOUND = "button_not_found"
    MESSAGE_NOT_MODIFIED = "message_not_modified"
    TARGET_NOT_FOUND = "target_not_found"
    NETWORK_PROXY = "network_proxy"
    TIMEOUT = "timeout"
    REPLY_TIMEOUT = "reply_timeout"
    RETRY_EXHAUSTED = "retry_exhausted"
    OTHER = "other"
    STRONG_FAILURE = "strong_failure"
    TASK_LOOP_EXCEEDED = "task_loop_exceeded"
    SEMANTIC_REVIEW_REQUIRED = "semantic_review_required"
    SEMANTIC_STOP_REQUESTED = "semantic_stop_requested"
    UNKNOWN = "unknown"


FAILURE_CATEGORY_TASK_LOOP_EXCEEDED = FailureCategory.TASK_LOOP_EXCEEDED.value


_NEGATION_PATTERN = re.compile(r"(没有|未|无|并非|不是).{0,3}(失败|异常|超时)")

_STRONG_FAILURE_PATTERNS = (
    # 中文常以 "动词 + 其他描述 + 失败/异常/超时" 出现，允许中间最多 6 个任意字符
    re.compile(
        r"(签到|任务|执行|操作|请求|发送|点击|处理|删除|回退|检查|刷新|查找|获取|更新|写入|读取|解析|转换|初始化|加载|同步|上传|下载|打包|清理).{0,6}(失败|异常|超时)"
    ),
    re.compile(r"(未找到|找不到).*(按钮|消息|会话|聊天|目标)"),
    re.compile(r"(账号|会话|session).*(失效|无效|invalid)"),
    re.compile(
        r"\b(failed|failure|timed out|timeout|not found|invalid session|error)\b",
        re.IGNORECASE,
    ),
)

_SUCCESS_MARKERS = (
    "签到成功",
    "已签到",
    "任务完成",
    "执行完成",
    "操作完成",
    "success",
    "successful",
    "done",
    "completed",
)

_CATEGORY_RULES: tuple[tuple[FailureCategory, tuple[str, ...]], ...] = (
    (
        FailureCategory.SEMANTIC_REVIEW_REQUIRED,
        (
            "semantic_review_required",
            "semantic review required",
            "需人工介入复核",
            "人工复核",
        ),
    ),
    (
        FailureCategory.SEMANTIC_STOP_REQUESTED,
        ("semantic_stop_requested", "semantic stop requested", "语义分流终止"),
    ),
    (
        FailureCategory.SESSION_INVALID,
        (
            "invalid session",
            "auth key",
            "authkeyunregistered",
            "authkeyduplicated",
            "auth_key_duplicated",
            "session_expired",
            "sessionexpired",
            "session 失效",
            "会话失效",
            "账号失效",
            "登录失效",
            "登录已失效",
            "unauthorized",
            "user deactivated",
            "session_revoked",
            "sessionrevoked",
            "auth_key_unregistered",
            "user_deactivated",
            "needs_relogin",
            "需要重新登录",
        ),
    ),
    (
        FailureCategory.FLOOD_WAIT,
        ("floodwait", "flood wait", "flood_wait", "太频繁", "slowmode"),
    ),
    (
        FailureCategory.AI_TIMEOUT,
        (
            "ai timeout",
            "vision timeout",
            "openai timeout",
            "ai 超时",
            "识图超时",
            "ai_timeout",
            "ai_budget_exhausted",
        ),
    ),
    (
        FailureCategory.AI_ERROR,
        (
            "openai",
            "ai error",
            "ai_error",
            "vision error",
            "api key",
            "quota",
            "rate limit",
            "insufficient_quota",
            "model_not_found",
            "ai 调用失败",
            "ai 错误",
            "ai 未返回",
            "识图失败",
            "ocr 失败",
        ),
    ),
    (
        FailureCategory.BUTTON_NOT_FOUND,
        (
            "未找到按钮",
            "找不到按钮",
            "button not found",
            "no button",
            "no matching button",
            "按钮查找失败",
            "未找到可供点击的按钮",
        ),
    ),
    (
        FailureCategory.MESSAGE_NOT_MODIFIED,
        (
            # Telegram 对「以相同内容编辑消息」返回的良性状态，而非按钮缺失。
            # 同时覆盖 RPC 错误 ID（下划线）与 pyrogram 的英文描述（"was not modified"）。
            "message_not_modified",
            "not modified",
            "未修改",
        ),
    ),
    (
        FailureCategory.TARGET_NOT_FOUND,
        (
            "未找到消息",
            "找不到消息",
            "消息未找到",
            "未找到会话",
            "找不到聊天",
            "会话未找到",
            "聊天未找到",
            "chat not found",
            "peer id invalid",
            "peer_id_invalid",
            "username not occupied",
            "channel_invalid",
            "channel_private",
            "chat_admin_required",
            "user_banned_in_channel",
            "chat_write_forbidden",
            "target not found",
            "目标未找到",
        ),
    ),
    (
        FailureCategory.NETWORK_PROXY,
        (
            "proxy",
            "proxyerror",
            "connection reset",
            "connection refused",
            "connection aborted",
            "remote end closed connection",
            "network is unreachable",
            "network down",
            "host unreachable",
            "timed out connecting",
            "socks",
            "ssl",
            "connecterror",
            "clientconnectorerror",
            "name or service not known",
            "temporary failure in name resolution",
            "gaierror",
            "nodename nor servname provided",
            "remoteprotocolerror",
            "connection closed",
            "server disconnected",
            "连接失败",
            "拒绝连接",
            "网络不可达",
            "名称或服务未知",
            "名称解析失败",
            "连接超时",
        ),
    ),
    (
        FailureCategory.TASK_LOOP_EXCEEDED,
        (
            "flow step limit exceeded",
            "flowlooplimitexceedederror",
            "node loop limit exceeded",
            "loop limit exceeded",
            "loop not allowed",
            "node loop not allowed",
            "workflowloopexceedederror",
            "超过允许上限",
            "执行已达最大步数硬上限",
            "未允许的环路",
            "任务步骤循环熔断",
        ),
    ),
    (
        FailureCategory.RETRY_EXHAUSTED,
        (
            "retry_exhausted",
            "关键词要求重试",
            "重试耗尽",
            "已达重试上限",
        ),
    ),
    (
        FailureCategory.REPLY_TIMEOUT,
        (
            "reply_timeout",
            "等待回复超时",
            "等待机器人回复确认超时",
            "等待机器人确认超时",
        ),
    ),
    (
        FailureCategory.TIMEOUT,
        (
            "timeout",
            "timed out",
            "超时",
            "asyncio.timeouterror",
            "timeouterror",
            "readtimeout",
            "connecttimeout",
            "operation timed out",
            "deadline exceeded",
        ),
    ),
)


def message_indicates_strong_failure(text: str) -> bool:
    """目标消息文本是否呈现强失败语义（排除成功标记与否定式成功表述）。"""
    normalized = str(text or "").strip().lower()
    if not normalized:
        return False
    if any(marker in normalized for marker in _SUCCESS_MARKERS):
        return False
    # 否定式成功表述（如"签到没有失败"）不应判为强失败
    if _NEGATION_PATTERN.search(normalized):
        return False
    return any(pattern.search(normalized) for pattern in _STRONG_FAILURE_PATTERNS)


def classify_failure(
    error: Optional[Union[str, BaseException]] = None,
    output: Optional[str] = None,
    *,
    success: Optional[bool] = None,
) -> FailureCategory:
    """
    根据错误信息与输出文本对失败原因分类。

    success=True 时返回 NONE；无文本时返回 UNKNOWN。
    """
    if success is True:
        return FailureCategory.NONE

    if isinstance(error, BaseException):
        exc_type_name = type(error).__name__
        if exc_type_name in {"FlowLoopLimitExceededError", "WorkflowLoopExceededError"}:
            return FailureCategory.TASK_LOOP_EXCEEDED
        error_str = f"{exc_type_name}: {error}"
    else:
        error_str = str(error or "")

    if is_daily_terminal_failure(error_str):
        return FailureCategory.STRONG_FAILURE

    err_lower = error_str.lower()
    for kw in (
        "flow step limit exceeded",
        "flowlooplimitexceedederror",
        "node loop limit exceeded",
        "loop limit exceeded",
        "loop not allowed",
        "node loop not allowed",
        "workflowloopexceedederror",
        "超过允许上限",
        "执行已达最大步数硬上限",
        "未允许的环路",
        "任务步骤循环熔断",
    ):
        if kw in err_lower:
            return FailureCategory.TASK_LOOP_EXCEEDED

    # 成功响应和中间尝试不能替代最终失败原因，例如主节点超时、备用成功后按钮消失。
    diagnostic_lines = [
        line.partition(" | attempts=")[0]
        for line in (output or "").splitlines()
        if not line.lstrip().startswith(("AI 请求 |", "AI 响应 |"))
    ]
    blob = (
        "\n".join([error_str.partition(" | attempts=")[0], *diagnostic_lines])
        .strip()
        .lower()
    )
    if not blob:
        return FailureCategory.UNKNOWN if success is False else FailureCategory.NONE

    for category, keywords in _CATEGORY_RULES:
        if any(k in blob for k in keywords):
            return category

    if message_indicates_strong_failure(blob):
        return FailureCategory.STRONG_FAILURE

    return FailureCategory.UNKNOWN if success is False else FailureCategory.NONE


# 失败分类中文短标签：面板历史、失败通知、前端徽标共用的唯一定义，
# 修改时同步前端 locales 的 dashboard.failCat.*
_FAILURE_CATEGORY_LABELS = {
    FailureCategory.NONE: "正常",
    FailureCategory.SESSION_INVALID: "会话失效",
    FailureCategory.FLOOD_WAIT: "频率限制",
    FailureCategory.AI_TIMEOUT: "AI 超时",
    FailureCategory.AI_ERROR: "AI 错误",
    FailureCategory.BUTTON_NOT_FOUND: "按钮未找到",
    FailureCategory.MESSAGE_NOT_MODIFIED: "消息内容未变化",
    FailureCategory.TARGET_NOT_FOUND: "目标未找到",
    FailureCategory.NETWORK_PROXY: "网络/代理",
    FailureCategory.TIMEOUT: "超时",
    FailureCategory.REPLY_TIMEOUT: "等待回复超时",
    FailureCategory.RETRY_EXHAUSTED: "关键词重试耗尽",
    FailureCategory.OTHER: "其他",
    FailureCategory.STRONG_FAILURE: "业务失败",
    FailureCategory.TASK_LOOP_EXCEEDED: "工作流循环熔断",
    FailureCategory.SEMANTIC_REVIEW_REQUIRED: "语义人工审查",
    FailureCategory.SEMANTIC_STOP_REQUESTED: "语义终止请求",
    FailureCategory.UNKNOWN: "未知失败",
}


def failure_category_label(category: FailureCategory | str) -> str:
    """中文短标签，用于面板展示。"""
    if isinstance(category, FailureCategory):
        return _FAILURE_CATEGORY_LABELS.get(category, category.value)
    if isinstance(category, str):
        try:
            return _FAILURE_CATEGORY_LABELS.get(FailureCategory(category), category)
        except ValueError:
            return category
    return getattr(category, "value", str(category))


def failure_category_label_by_value(value: Optional[str]) -> str:
    """按字符串分类值取中文短标签（通知等以 string 传递的场景）。

    none/空值返回空串（通知中不展示该字段）；未识别的值原样返回。
    """
    normalized = (value or "").strip()
    if not normalized or normalized == FailureCategory.NONE.value:
        return ""
    try:
        return failure_category_label(FailureCategory(normalized))
    except ValueError:
        return normalized
