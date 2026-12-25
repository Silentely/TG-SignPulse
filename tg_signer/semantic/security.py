from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import urllib.parse
from typing import Any

from tg_signer.semantic.models import DecisionRequest

# 超长截断阈值（字节/字符）
MAX_STATE_CHARS: int = 4096
MAX_FIELD_CHARS: int = 2048

OFFICIAL_WHITELIST_HOSTS = frozenset(
    {"api.typesafe.ai", "api.example.com", "example.com"}
)


def is_ip_private_or_restricted(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def validate_ssrf_and_host(
    url: str,
    *,
    is_saved_key: bool = False,
    custom_allowed_hosts: set[str] | None = None,
    enforce_whitelist: bool = False,
) -> tuple[bool, str]:
    """校验目标 URL 是否存在 SSRF 风险，以及是否允许发送已保存密钥。

    安全策略：
    1. 必须使用 http 或 https 协议；
    2. 禁止向内网/保留 IP（127.0.0.1, 10.x, 172.16.x, 192.168.x, 169.254.x, ::1 等）发送请求；
    3. 禁止向云厂商元数据主机（如 169.254.169.254, metadata.google.internal, instance-data）发送请求；
    4. 禁止向 localhost 及 *.localhost 发送请求；
    5. 凭据外送面管控：默认与视觉 Base URL 策略对齐，允许合法公网主机；仅在显式声明 enforce_whitelist 或
       配置 JEV_ENFORCE_HOST_WHITELIST 时，才强制执行域名白名单约束。
    """
    if not url or not isinstance(url, str):
        return False, "SSRF_BLOCKED: Empty or invalid URL"

    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception as e:
        return False, f"SSRF_BLOCKED: Malformed URL: {e}"

    if parsed.scheme.lower() not in ("http", "https"):
        return (
            False,
            f"SSRF_BLOCKED: Unsupported scheme '{parsed.scheme}'; only http and https are allowed",
        )

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        return False, "SSRF_BLOCKED: Missing host in URL"

    # 检测常见回环与元数据主机名
    if hostname in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or hostname.endswith(
        ".localhost"
    ):
        return (
            False,
            f"SSRF_BLOCKED: Requests to localhost or loopback '{hostname}' are forbidden",
        )

    if hostname in ("metadata.google.internal", "instance-data", "169.254.169.254"):
        return (
            False,
            f"SSRF_BLOCKED: Requests to cloud metadata endpoint '{hostname}' are forbidden",
        )

    # 如果 host 是 IP 地址，检查是否为私有/受限地址
    if is_ip_private_or_restricted(hostname):
        return (
            False,
            f"SSRF_BLOCKED: Target IP address '{hostname}' is in a private or restricted network range",
        )

    # 凭据外送面管控：默认放开合法公网域名（与视觉 Base URL 一致）；
    # 仅在显式声明 enforce_whitelist 或配置 JEV_ENFORCE_HOST_WHITELIST 时强制限定白名单
    env_enforce = os.getenv("JEV_ENFORCE_HOST_WHITELIST", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if is_saved_key and (enforce_whitelist or env_enforce):
        whitelist = set(OFFICIAL_WHITELIST_HOSTS)
        if custom_allowed_hosts:
            whitelist.update(h.lower() for h in custom_allowed_hosts)
        env_allowed = os.getenv("JEV_ALLOWED_HOSTS", "").strip()
        if env_allowed:
            whitelist.update(
                h.strip().lower() for h in env_allowed.split(",") if h.strip()
            )

        if "*" not in whitelist and hostname not in whitelist:
            return (
                False,
                f"UNTRUSTED_HOST: Saved API key cannot be forwarded to non-whitelisted host '{hostname}'. "
                f"Allowed hosts: {sorted(whitelist)}",
            )

    return True, ""


_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_TG_BOT_URL_RE = re.compile(
    r"(https?://api\.telegram\.org/bot)([^/\s?]+)", re.IGNORECASE
)
_TG_BOT_TOKEN_RE = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{25,}")
_BARK_URL_RE = re.compile(r"(https?://api\.day\.app/)([^/\s?]+)", re.IGNORECASE)
_DISCORD_WEBHOOK_RE = re.compile(
    r"(https?://(?:discord(?:app)?\.com)/api/webhooks/)([^/\s?]+)/([^/\s?]+)",
    re.IGNORECASE,
)
_SLACK_WEBHOOK_RE = re.compile(
    r"(https?://hooks\.slack\.com/services/)([^\s?#]+)", re.IGNORECASE
)
_FEISHU_WEBHOOK_RE = re.compile(
    r"(https?://open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/)([^/\s?#]+)",
    re.IGNORECASE,
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:access_token|token|secret_token|sendkey|key|api_key|apikey|secret|password|passwd|auth)=)([^&\s#]+)",
    re.IGNORECASE,
)
_SESSION_STRING_ASSIGN_RE = re.compile(
    r"(?i)(\bsession[_-]?string\s*[:=]\s*['\"]?)([A-Za-z0-9+/=_-]{16,})"
)
_COOKIE_HEADER_RE = re.compile(r"(?i)(\b(?:set-cookie|cookie)\s*[:=]\s*)([^\r\n]+)")
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\b(?:proxy-authorization|authorization)\s*[:=]\s*(?:(?:Bearer|Basic|Token|Digest)\s+)?)([^\s'\"\\,;{}]+)"
)

SENSITIVE_KEY_PATTERN = re.compile(
    r"secret|token|password|passwd|session|api[_-]?key|api[_-]?hash|credential|authorization|cookie|proxy|webhook|bark_url|apprise_url",
    re.IGNORECASE,
)


def redact_sensitive_text(text: str, key: str | None = None) -> str:
    """统一中心文本脱敏：覆盖密钥、Token、URL userinfo、Webhook、Bot Token、Session、Authorization/Cookie。"""
    if not text:
        return ""
    result = str(text)
    # 精确匹配传入的 api_key 及其 Base64 / URL-Safe 变体
    if key and len(key.strip()) >= 4:
        clean_k = key.strip()
        result = result.replace(clean_k, "[REDACTED]")
        try:
            b64_k = base64.b64encode(clean_k.encode()).decode()
            if b64_k in result:
                result = result.replace(b64_k, "[REDACTED]")
            url_b64_k = base64.urlsafe_b64encode(clean_k.encode()).decode().rstrip("=")
            if url_b64_k and url_b64_k in result:
                result = result.replace(url_b64_k, "[REDACTED]")
        except Exception:
            pass

    # 1. URL userinfo 与 Webhook / Bot URL 路径及查询参数凭据
    result = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", result)
    result = _TG_BOT_URL_RE.sub(r"\1[REDACTED]", result)
    result = _BARK_URL_RE.sub(r"\1[REDACTED]", result)
    result = _DISCORD_WEBHOOK_RE.sub(r"\1[REDACTED]/[REDACTED]", result)
    result = _SLACK_WEBHOOK_RE.sub(r"\1[REDACTED]", result)
    result = _FEISHU_WEBHOOK_RE.sub(r"\1[REDACTED]", result)
    result = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", result)

    # 2. 独立 Telegram Bot Token 与 Session String 赋值
    result = _TG_BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", result)
    result = _SESSION_STRING_ASSIGN_RE.sub(r"\1[REDACTED]", result)

    # 3. Authorization / Cookie 头、Bearer tokens 与 sk-* 密钥
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = re.sub(
        r"(Bearer\s+)[A-Za-z0-9_\-\.]{6,}",
        r"\1[REDACTED]",
        result,
        flags=re.IGNORECASE,
    )
    result = _COOKIE_HEADER_RE.sub(
        lambda m: f"{m.group(1)}[REDACTED]" if "=" in m.group(2) else m.group(0),
        result,
    )
    result = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "[REDACTED]", result)

    # 4. JSON/Dict 结构脱敏：支持普通引号与转义引号 ({\"password\": \"secret\"})
    def _redact_quoted(match: re.Match) -> str:
        prefix = match.group(1)
        val = match.group(2)
        if "<TOKEN_REDACTED>" in val or "[REDACTED" in val:
            return match.group(0)
        m_quote = re.match(r'^(?:\\*["\'])', val)
        quote = m_quote.group(0) if m_quote else '"'
        return f"{prefix}{quote}[REDACTED]{quote}"

    result = re.sub(
        r'(?i)((?:\\*["\'])?(?:api[_-]?key|apiKey|api[_-]?hash|password|passwd|secret[_-]?token|bot[_-]?token|auth[_-]?token|token|secret|access[_-]?token|accessToken|client[_-]?secret|clientSecret|session[_-]?string|cookie|authorization)(?:\\*["\'])?\s*[:=]\s*)((?:\\*["\'])[^"\'\\]*(?:\\*["\']))',
        _redact_quoted,
        result,
    )

    # 5. 赋值结构脱敏（支持 = 与 :，支持无引号值如 password: hunter2 或 secret_token=opaque）
    result = re.sub(
        r'(?i)(\b(?:api[_-]?key|apiKey|api[_-]?hash|password|passwd|secret[_-]?token|bot[_-]?token|auth[_-]?token|token|secret|access[_-]?token|accessToken|client[_-]?secret|clientSecret|session[_-]?string)\s*[:=]\s*)([^\s"\'\\,;{}]+)',
        r"\1[REDACTED]",
        result,
    )
    return result


def redact_sensitive_mapping(
    value: Any,
    *,
    replacement: str = "[REDACTED]",
    preserve_empty: bool = False,
    max_list_items: int | None = None,
    max_str_chars: int | None = None,
    unserializable_placeholder: str | None = None,
) -> Any:
    """递归脱敏任意 dict/list/str 结构：按敏感 key 整值替换，其余字符串过中心文本脱敏。"""
    import copy
    from collections.abc import Mapping
    from enum import Enum

    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if SENSITIVE_KEY_PATTERN.search(key_str):
                if preserve_empty and v in (None, ""):
                    cleaned[key_str] = v
                else:
                    cleaned[key_str] = replacement
            else:
                cleaned[key_str] = redact_sensitive_mapping(
                    v,
                    replacement=replacement,
                    preserve_empty=preserve_empty,
                    max_list_items=max_list_items,
                    max_str_chars=max_str_chars,
                    unserializable_placeholder=unserializable_placeholder,
                )
        return cleaned
    if isinstance(value, (list, tuple)):
        items = value[:max_list_items] if max_list_items is not None else value
        return [
            redact_sensitive_mapping(
                item,
                replacement=replacement,
                preserve_empty=preserve_empty,
                max_list_items=max_list_items,
                max_str_chars=max_str_chars,
                unserializable_placeholder=unserializable_placeholder,
            )
            for item in items
        ]
    if isinstance(value, Enum):
        if unserializable_placeholder is not None:
            return (
                redact_sensitive_text(
                    value.value[:max_str_chars] if max_str_chars else value.value
                )
                if isinstance(value.value, str)
                else value.value
            )
        return value
    if isinstance(value, str):
        text = value[:max_str_chars] if max_str_chars is not None else value
        return redact_sensitive_text(text)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if unserializable_placeholder is not None:
        return unserializable_placeholder
    return copy.deepcopy(value)


def truncate_state_if_needed(
    state: dict[str, Any],
    max_state_chars: int = MAX_STATE_CHARS,
    max_field_chars: int = MAX_FIELD_CHARS,
) -> tuple[dict[str, Any], bool]:
    """检查并截断过长的 state 字段。

    若字段发生截断，返回 (新 state, True)，否则 (原 state, False)。
    """
    is_truncated = False

    def _truncate_val(val: Any) -> Any:
        nonlocal is_truncated
        if isinstance(val, str):
            if len(val) > max_field_chars:
                is_truncated = True
                return val[:max_field_chars] + "... [TRUNCATED]"
            return val
        elif isinstance(val, dict):
            return {k: _truncate_val(v) for k, v in val.items()}
        elif isinstance(val, list):
            return [_truncate_val(item) for item in val]
        return val

    truncated_state = _truncate_val(state)

    try:
        serialized = json.dumps(truncated_state, ensure_ascii=False)
        if len(serialized) > max_state_chars:
            is_truncated = True
    except Exception:
        pass

    return truncated_state, is_truncated


def sanitize_request(request: DecisionRequest) -> DecisionRequest:
    """对 DecisionRequest 进行超长截断与安全性标记。

    若超长则截断并标注 truncated=True。
    """
    new_state, truncated = truncate_state_if_needed(request.state)
    is_truncated = bool(request.truncated or truncated)
    if is_truncated != request.truncated or new_state != request.state:
        from dataclasses import replace

        return replace(request, state=new_state, truncated=is_truncated)
    return request
