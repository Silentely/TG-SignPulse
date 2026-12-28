"""原生多协议 AI 传输层（OpenAI Responses / Anthropic Messages / Gemini Contents）。

仅依赖标准库与 httpx，不引入重型第三方 SDK：
- 统一端点 SSRF 校验（默认阻断回环、私网、链路本地与云元数据端点，支持显式允许内网 AI 网关）
- 三种原生协议的请求构造与 OpenAI 兼容响应归一化
- 思考块剥离与推理预算映射（复用全局 AI_VISION_REASONING_EFFORT）
- 截断检测与 AIResponseTruncatedError（禁止解析残缺 JSON）
- 全量密钥错误脱敏（复用 mask_secret_token）
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import uuid
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple
from urllib.parse import urlparse, urlunparse

AIProviderType = Literal[
    "openai",
    "openai_responses",
    "anthropic",
    "gemini",
    "cloudflare",
]

VALID_AI_PROVIDERS: frozenset[str] = frozenset(
    {"openai", "openai_responses", "anthropic", "gemini", "cloudflare"}
)

NATIVE_HTTP_AI_PROVIDERS: frozenset[str] = frozenset(
    {"openai_responses", "anthropic", "gemini"}
)

DEFAULT_PROVIDER_BASE_URLS: Dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "openai_responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

_GEMINI_THINKING_BUDGETS: Dict[str, int] = {
    "none": 0,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
}

_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)

_LOCAL_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)

_THINKING_BLOCK_RE = re.compile(
    r"<(?:think|thinking)\b[^>]*>[\s\S]*?</(?:think|thinking)>",
    flags=re.IGNORECASE,
)

_DATA_URI_RE = re.compile(
    r"^data:(?P<mime>[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+);base64,(?P<data>.+)$",
    flags=re.DOTALL,
)


class AIResponseTruncatedError(RuntimeError):
    """AI 响应因输出 token 预算不足被截断（禁止解析残缺 JSON）。"""


def allow_private_ai_endpoints() -> bool:
    """读取环境变量 ALLOW_PRIVATE_AI_ENDPOINTS（默认 False）。"""
    raw = (os.environ.get("ALLOW_PRIVATE_AI_ENDPOINTS") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def normalize_ai_base_url(url: Optional[str]) -> str:
    """规范化 AI Base URL（忽略首尾空白、scheme/host 大小写及尾斜杠）。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw.rstrip("/")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = (scheme == "http" and port == 80) or (
        scheme == "https" and port == 443
    )
    netloc = host_fmt if (port is None or default_port) else f"{host_fmt}:{port}"
    if parsed.username:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        netloc = f"{userinfo}@{netloc}"
    path = parsed.path.rstrip("/")
    return urlunparse((scheme, netloc, path, parsed.params, parsed.query, ""))


def append_ai_endpoint_path(base_url: str, suffix: str) -> str:
    parsed = urlparse(base_url)
    return urlunparse(parsed._replace(path=parsed.path.rstrip("/") + suffix))


def _is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool
) -> Optional[str]:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # 云元数据链路本地地址始终拒绝（不属于常规内网 AI 网关）
    if str(ip) in _METADATA_HOSTS or ip.is_link_local:
        return f"禁止访问链路本地/云元数据地址: {ip}"
    if ip.is_multicast or ip.is_unspecified:
        return f"禁止访问非法目标地址: {ip}"
    if not allow_private and (ip.is_loopback or ip.is_private or ip.is_reserved):
        return (
            f"禁止访问内网或本地回环地址 ({ip})；"
            "若需使用本地/内网 AI 网关，请显式开启“允许内网 AI 网关”"
        )
    return None


def validate_ai_endpoint_url(url: str, *, allow_private: bool = False) -> str:
    """校验 AI 端点 URL，防御 SSRF 与非法协议，返回规范化 URL。"""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("AI Base URL 不能为空")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(
            f"不支持的 AI 端点协议: {parsed.scheme or '<empty>'}（仅允许 http/https）"
        )
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("AI Base URL 缺少有效主机名")

    # 校验端口号合法性
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"AI Base URL 端口非法: {exc}") from exc

    if host in _METADATA_HOSTS:
        raise ValueError(f"禁止访问云元数据地址: {host}")

    if not allow_private and (
        host in _LOCAL_HOSTNAMES
        or host.endswith(".localhost")
        or host.endswith(".local")
    ):
        raise ValueError(
            f"禁止访问本地主机 ({host})；若需使用本地 AI 网关，请显式开启“允许内网 AI 网关”"
        )

    # 先尝试按字面量 IP 校验
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        reason = _is_blocked_ip(ip_obj, allow_private=allow_private)
        if reason:
            raise ValueError(reason)
    else:
        # 域名解析检查（离线/mock 域名无法解析时不误杀，但若解析出受限 IP 则立即拦截）
        try:
            infos = socket.getaddrinfo(
                host,
                parsed.port or (443 if scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except OSError:
            infos = []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            resolved_ip_str = sockaddr[0]
            try:
                resolved_ip = ipaddress.ip_address(resolved_ip_str)
            except ValueError:
                continue
            reason = _is_blocked_ip(resolved_ip, allow_private=allow_private)
            if reason:
                raise ValueError(f"域名 {host} 解析到受限地址: {reason}")

    return normalize_ai_base_url(raw)


def map_reasoning_effort_to_gemini_budget(effort: Optional[str]) -> Optional[int]:
    """将全局 AI_VISION_REASONING_EFFORT 映射为 Gemini thinkingBudget。"""
    if not effort:
        return None
    return _GEMINI_THINKING_BUDGETS.get(str(effort).strip().lower())


def strip_thinking_blocks(text: str) -> str:
    """剥离模型输出中的 <think>...</think> / <thinking>...</thinking> 思考块。"""
    if not text:
        return ""
    cleaned = _THINKING_BLOCK_RE.sub("", text)
    return cleaned.strip()


def sanitize_ai_error(
    exc: Exception | str,
    secrets: Sequence[str] = (),
    *,
    max_length: int = 300,
) -> str:
    """对 AI 异常文本执行全量密钥脱敏（覆盖主/备全部 API Key）并截断长度。"""
    from tg_signer.ai_tools import mask_secret_token

    text = str(exc) if exc is not None else ""
    if not text:
        return ""

    # 先按显式传入的全部密钥精确脱敏
    for secret in secrets:
        if secret and str(secret).strip():
            text = mask_secret_token(text, str(secret).strip())
    # 再做一次无特定密钥的通用脱敏（Bearer / api_key / token）
    text = mask_secret_token(text, None)

    # 补充脱敏 x-api-key / x-goog-api-key / query key=...
    text = re.sub(
        r"""((?:x-api-key|x-goog-api-key)\s*[:=]\s*['"]?)([A-Za-z0-9_\-\.]{5,})""",
        lambda m: f"{m.group(1)}{m.group(2)[:4]}***",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"""([?&]key=)([A-Za-z0-9_\-\.]{5,})""",
        lambda m: f"{m.group(1)}{m.group(2)[:4]}***",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"""(\bkey\s*=\s*['"]?)([A-Za-z0-9_\-\.]{5,})""",
        lambda m: f"{m.group(1)}{m.group(2)[:4]}***",
        text,
        flags=re.IGNORECASE,
    )

    if max_length > 0 and len(text) > max_length:
        text = text[:max_length].rstrip() + "..."
    return text


def _split_system_and_messages(
    messages: Sequence[Dict[str, Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    system_parts: List[str] = []
    conv_messages: List[Dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        txt = str(part.get("text") or "").strip()
                        if txt:
                            system_parts.append(txt)
        else:
            conv_messages.append(msg)
    return "\n\n".join(system_parts).strip(), conv_messages


def _extract_image_url(part: Dict[str, Any]) -> str:
    img_info = part.get("image_url")
    if isinstance(img_info, dict):
        return str(img_info.get("url") or "").strip()
    return str(img_info or "").strip()


def _parse_data_uri(url: str) -> Optional[Tuple[str, str]]:
    match = _DATA_URI_RE.match(url.strip())
    if not match:
        return None
    return match.group("mime"), match.group("data")


def _resolve_max_tokens(payload: Dict[str, Any], default: int = 1024) -> int:
    val = (
        payload.get("max_output_tokens")
        or payload.get("max_completion_tokens")
        or payload.get("max_tokens")
    )
    try:
        parsed = int(val)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 1. OpenAI Responses API (/responses)
# ---------------------------------------------------------------------------


def build_openai_responses_request(
    *,
    base_url: str,
    api_key: str,
    model: str,
    payload: Dict[str, Any],
    user_agent: str = "TG-SignPulse",
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    base = base_url or DEFAULT_PROVIDER_BASE_URLS["openai_responses"]
    url = (
        base
        if urlparse(base).path.rstrip("/").endswith("/responses")
        else append_ai_endpoint_path(base, "/responses")
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    system_text, conv_messages = _split_system_and_messages(
        payload.get("messages") or []
    )

    input_items: List[Dict[str, Any]] = []
    for msg in conv_messages:
        role = str(msg.get("role") or "user").strip().lower()
        text_type = "output_text" if role == "assistant" else "input_text"
        content = msg.get("content")
        blocks: List[Dict[str, Any]] = []
        if isinstance(content, str):
            if content:
                blocks.append({"type": text_type, "text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                p_type = part.get("type")
                if p_type == "text":
                    txt = str(part.get("text") or "")
                    if txt:
                        blocks.append({"type": text_type, "text": txt})
                elif p_type == "image_url":
                    img_url = _extract_image_url(part)
                    if img_url:
                        blocks.append({"type": "input_image", "image_url": img_url})
        if blocks:
            input_items.append({"role": role, "content": blocks})

    body: Dict[str, Any] = {
        "model": model or payload.get("model") or "",
        "input": input_items,
        "max_output_tokens": _resolve_max_tokens(payload, default=512),
    }
    if system_text:
        body["instructions"] = system_text
    if payload.get("temperature") is not None:
        body["temperature"] = payload["temperature"]

    reasoning_effort = payload.get("reasoning_effort")
    if isinstance(reasoning_effort, str) and reasoning_effort.strip().lower() in {
        "low",
        "medium",
        "high",
    }:
        body["reasoning"] = {"effort": reasoning_effort.strip().lower()}

    response_format = payload.get("response_format")
    if (
        isinstance(response_format, dict)
        and response_format.get("type") == "json_object"
    ):
        body["text"] = {"format": {"type": "json_object"}}

    return url, headers, body


def parse_openai_responses_response(
    raw_data: Any, *, model: str = ""
) -> Dict[str, Any]:
    if not isinstance(raw_data, dict):
        raise ValueError(f"OpenAI Responses 响应格式非法: {type(raw_data).__name__}")

    status = str(raw_data.get("status") or "").strip().lower()
    incomplete_details = raw_data.get("incomplete_details")
    incomplete_reason = (
        str(incomplete_details.get("reason") or "").strip().lower()
        if isinstance(incomplete_details, dict)
        else ""
    )
    if status == "incomplete":
        raise AIResponseTruncatedError(
            f"OpenAI Responses 输出被截断 (reason={incomplete_reason or 'incomplete'}) | model={model}"
        )

    texts: List[str] = []
    output_text = raw_data.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        texts.append(output_text.strip())
    else:
        output = raw_data.get("output")
        if isinstance(output, list):
            for item in output:
                if not isinstance(item, dict):
                    continue
                if item.get("type") != "message":
                    continue
                for block in item.get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in {"output_text", "text"}:
                        txt = block.get("text")
                        if isinstance(txt, str) and txt:
                            texts.append(txt)

    content = strip_thinking_blocks("\n".join(texts))
    usage = raw_data.get("usage") if isinstance(raw_data.get("usage"), dict) else {}
    return {
        "id": str(raw_data.get("id") or f"resp-{uuid.uuid4().hex[:8]}"),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": int(usage.get("input_tokens") or 0),
            "completion_tokens": int(usage.get("output_tokens") or 0),
        },
        "model": str(raw_data.get("model") or model),
    }


# ---------------------------------------------------------------------------
# 2. Anthropic Messages API (/v1/messages)
# ---------------------------------------------------------------------------


def build_anthropic_request(
    *,
    base_url: str,
    api_key: str,
    model: str,
    payload: Dict[str, Any],
    user_agent: str = "TG-SignPulse",
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    base = base_url or DEFAULT_PROVIDER_BASE_URLS["anthropic"]
    parsed = urlparse(base)
    if parsed.path.rstrip("/").endswith("/messages"):
        url = base
    elif parsed.path.rstrip("/") in {"", "/"}:
        url = append_ai_endpoint_path(base, "/v1/messages")
    else:
        url = append_ai_endpoint_path(base, "/messages")

    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    system_text, conv_messages = _split_system_and_messages(
        payload.get("messages") or []
    )

    anth_messages: List[Dict[str, Any]] = []
    for msg in conv_messages:
        role = str(msg.get("role") or "user").strip().lower()
        if role not in {"user", "assistant"}:
            role = "user"
        content = msg.get("content")
        blocks: List[Dict[str, Any]] = []
        if isinstance(content, str):
            if content:
                blocks.append({"type": "text", "text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                p_type = part.get("type")
                if p_type == "text":
                    txt = str(part.get("text") or "")
                    if txt:
                        blocks.append({"type": "text", "text": txt})
                elif p_type == "image_url":
                    img_url = _extract_image_url(part)
                    if not img_url:
                        continue
                    parsed_data = _parse_data_uri(img_url)
                    if parsed_data:
                        mime, b64_data = parsed_data
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": mime,
                                    "data": b64_data,
                                },
                            }
                        )
                    else:
                        blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "url", "url": img_url},
                            }
                        )
        if blocks:
            anth_messages.append({"role": role, "content": blocks})

    body: Dict[str, Any] = {
        "model": model or payload.get("model") or "",
        "messages": anth_messages,
        "max_tokens": _resolve_max_tokens(payload, default=1024),
    }
    if system_text:
        body["system"] = system_text
    if payload.get("temperature") is not None:
        body["temperature"] = payload["temperature"]

    return url, headers, body


def parse_anthropic_response(raw_data: Any, *, model: str = "") -> Dict[str, Any]:
    if not isinstance(raw_data, dict):
        raise ValueError(f"Anthropic 响应格式非法: {type(raw_data).__name__}")

    stop_reason = str(raw_data.get("stop_reason") or "").strip().lower()
    if stop_reason == "max_tokens":
        raise AIResponseTruncatedError(
            f"Anthropic 输出达到 max_tokens 上限被截断 | model={model}"
        )

    texts: List[str] = []
    content_blocks = raw_data.get("content")
    if isinstance(content_blocks, list):
        for block in content_blocks:
            if not isinstance(block, dict):
                continue
            b_type = str(block.get("type") or "").strip().lower()
            if b_type in {"thinking", "redacted_thinking"}:
                continue
            if b_type == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    texts.append(txt)

    content = strip_thinking_blocks("\n".join(texts))
    usage = raw_data.get("usage") if isinstance(raw_data.get("usage"), dict) else {}
    return {
        "id": str(raw_data.get("id") or f"msg-{uuid.uuid4().hex[:8]}"),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": int(usage.get("input_tokens") or 0),
            "completion_tokens": int(usage.get("output_tokens") or 0),
        },
        "model": str(raw_data.get("model") or model),
    }


# ---------------------------------------------------------------------------
# 3. Google Gemini Contents API (/models/{model}:generateContent)
# ---------------------------------------------------------------------------


def build_gemini_request(
    *,
    base_url: str,
    api_key: str,
    model: str,
    payload: Dict[str, Any],
    user_agent: str = "TG-SignPulse",
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    base = base_url or DEFAULT_PROVIDER_BASE_URLS["gemini"]
    target_model = (model or payload.get("model") or "").strip()
    if target_model.startswith("models/"):
        target_model = target_model[len("models/") :]
    if ":generateContent" in urlparse(base).path:
        url = base
    else:
        url = append_ai_endpoint_path(base, f"/models/{target_model}:generateContent")

    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    system_text, conv_messages = _split_system_and_messages(
        payload.get("messages") or []
    )

    contents: List[Dict[str, Any]] = []
    for msg in conv_messages:
        role = str(msg.get("role") or "user").strip().lower()
        gem_role = "model" if role == "assistant" else "user"
        content = msg.get("content")
        parts: List[Dict[str, Any]] = []
        if isinstance(content, str):
            if content:
                parts.append({"text": content})
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                p_type = part.get("type")
                if p_type == "text":
                    txt = str(part.get("text") or "")
                    if txt:
                        parts.append({"text": txt})
                elif p_type == "image_url":
                    img_url = _extract_image_url(part)
                    if not img_url:
                        continue
                    parsed_data = _parse_data_uri(img_url)
                    if parsed_data:
                        mime, b64_data = parsed_data
                        parts.append(
                            {
                                "inlineData": {
                                    "mimeType": mime,
                                    "data": b64_data,
                                }
                            }
                        )
        if parts:
            contents.append({"role": gem_role, "parts": parts})

    generation_config: Dict[str, Any] = {
        "maxOutputTokens": _resolve_max_tokens(payload, default=512),
    }
    if payload.get("temperature") is not None:
        generation_config["temperature"] = payload["temperature"]

    response_format = payload.get("response_format")
    if (
        isinstance(response_format, dict)
        and response_format.get("type") == "json_object"
    ):
        generation_config["responseMimeType"] = "application/json"

    budget = map_reasoning_effort_to_gemini_budget(payload.get("reasoning_effort"))
    if budget is not None:
        generation_config["thinkingConfig"] = {"thinkingBudget": budget}

    body: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": generation_config,
    }
    if system_text:
        body["systemInstruction"] = {"parts": [{"text": system_text}]}

    return url, headers, body


def parse_gemini_response(raw_data: Any, *, model: str = "") -> Dict[str, Any]:
    if not isinstance(raw_data, dict):
        raise ValueError(f"Gemini 响应格式非法: {type(raw_data).__name__}")

    candidates = raw_data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError(f"Gemini 响应缺少 candidates: {str(raw_data)[:200]}")

    first = candidates[0] if isinstance(candidates[0], dict) else {}
    finish_reason = str(first.get("finishReason") or "").strip().upper()
    if finish_reason == "MAX_TOKENS":
        raise AIResponseTruncatedError(
            f"Gemini 输出达到 MAX_TOKENS 上限被截断 | model={model}"
        )

    texts: List[str] = []
    content_obj = first.get("content")
    if isinstance(content_obj, dict):
        for part in content_obj.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                texts.append(txt)

    content = strip_thinking_blocks("\n".join(texts))
    usage = (
        raw_data.get("usageMetadata")
        if isinstance(raw_data.get("usageMetadata"), dict)
        else {}
    )
    return {
        "id": f"gem-{uuid.uuid4().hex[:8]}",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": int(usage.get("promptTokenCount") or 0),
            "completion_tokens": int(usage.get("candidatesTokenCount") or 0),
        },
        "model": model,
    }
