"""多节点 AI 调用故障转移引擎（仅依赖 httpx，供 CLI、后端与决策域共用）。

同一份逻辑既服务后端的 AI 节点容灾，也服务 CLI 侧的多节点回退。实现位于
``tg_signer/ai_failover.py``，不再置于 ``tg_signer.core`` 下，避免导入时连带
执行核心包的插件目录扫描；``tg_signer.core.ai_failover`` 仅通过 ``sys.modules``
别名指向本模块，保持旧导入路径兼容。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

from tg_signer.ai_protocols import (
    DEFAULT_PROVIDER_BASE_URLS,
    AIResponseTruncatedError,
    append_ai_endpoint_path,
    build_anthropic_request,
    build_gemini_request,
    build_openai_responses_request,
    parse_anthropic_response,
    parse_gemini_response,
    parse_openai_responses_response,
    sanitize_ai_error,
    validate_ai_endpoint_url,
)

logger = logging.getLogger("tg_signer.ai_failover")


class AIAllProvidersFailedError(Exception):
    """所有可用 AI 节点均失败或预算耗尽"""


class AIProviderConfigError(ValueError):
    """节点配置类错误（认证失败 / 模型不存在）。

    刻意继承 ValueError：默认的 dispatch_request 对此类错误选择中断容灾，
    因为同一套配置下继续尝试后续节点通常只会重复失败。备用节点场景可通过
    abort_on_config_error=False 改为继续尝试所有候选。
    """

    def __init__(self, message: str = "", *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AIProviderResponseError(Exception):
    """单节点瞬时故障（如 200 但响应体非 JSON）。

    不继承 ValueError，确保 dispatch_request 会降级到下一候选节点，
    而不是被当作配置异常直接中断整条容灾链。
    """

    def __init__(self, message: str = "", *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _cloudflare_content_text(value: Any) -> str:
    """把 message.content 统一成文本（字符串或多模态片段列表）。"""
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, list):
        return ""
    parts: List[str] = []
    for item in value:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            text = item.get("text") or item.get("content")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts).strip()


def _cloudflare_choice_text(result: Any, *, reasoning: bool = False) -> str:
    """兼容 Workers AI 新版 OpenAI 风格的 choices 响应。

    新模型（如 @cf/qwen/qwen3.8-27b）在 /ai/run 下返回
    {"result": {"choices": [{"message": {"content": ...}}]}}，
    而旧视觉模型返回 {"result": {"response": ...}}。
    """
    if not isinstance(result, dict):
        return ""
    choices = result.get("choices")
    if not isinstance(choices, list):
        return ""
    keys = ("reasoning_content", "reasoning") if reasoning else ("content",)
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if isinstance(message, dict):
            for key in keys:
                text = _cloudflare_content_text(message.get(key))
                if text:
                    return text
        if not reasoning:
            text = _cloudflare_content_text(choice.get("text"))
            if text:
                return text
    return ""


def normalize_ai_response(
    raw_data: Any,
    provider_type: str = "openai",
    model: str = "",
    *,
    allow_reasoning_fallback: bool = False,
) -> Dict[str, Any]:
    """核心传输层统一响应归一化。

    allow_reasoning_fallback：请求已显式关闭思考模式时启用。部分 Workers AI
    推理模型会把答案放进 reasoning_content，同时 content 为 null。
    """
    if not isinstance(raw_data, dict):
        raise AIProviderResponseError(
            f"AI 响应格式非法: 期望 dict，实际为 {type(raw_data).__name__}"
        )

    if provider_type == "cloudflare":
        if raw_data.get("success") is False:
            errors = raw_data.get("errors") or raw_data.get("messages") or raw_data
            raise AIProviderResponseError(f"Cloudflare 业务执行失败: {errors}")

        result = raw_data.get("result", raw_data)
        if isinstance(result, dict) and "result" in result:
            result = result.get("result")

        answer: Optional[str] = None
        if isinstance(result, dict):
            raw_answer = result.get("answer")
            if isinstance(raw_answer, str) and raw_answer.strip():
                answer = raw_answer.strip()
            elif isinstance(result.get("response"), str) and result["response"].strip():
                answer = result["response"].strip()
            elif "description" in result:
                desc = result.get("description")
                if (
                    isinstance(desc, list)
                    and desc
                    and isinstance(desc[0], str)
                    and desc[0].strip()
                ):
                    answer = desc[0].strip()
            if not answer:
                answer = _cloudflare_choice_text(result) or None
            if not answer and allow_reasoning_fallback:
                answer = _cloudflare_choice_text(result, reasoning=True) or None
        elif isinstance(result, str) and result.strip():
            # 少数模型直接返回纯文本 result
            answer = result.strip()

        # CF 返回 200 但 body 不合法（空 body / result:{} / 空 answer）必须判失败
        if not answer:
            raise AIProviderResponseError(
                f"Cloudflare 响应内容无效（空结果或缺少 answer）: {str(raw_data)[:200]}"
            )

        return {
            "id": f"cf-{uuid.uuid4().hex[:8]}",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"answer": answer}),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            "model": model,
        }

    if provider_type == "openai_responses":
        try:
            return parse_openai_responses_response(raw_data, model=model)
        except AIResponseTruncatedError:
            raise
        except ValueError as exc:
            raise AIProviderResponseError(str(exc)) from exc

    if provider_type == "anthropic":
        try:
            return parse_anthropic_response(raw_data, model=model)
        except AIResponseTruncatedError:
            raise
        except ValueError as exc:
            raise AIProviderResponseError(str(exc)) from exc

    if provider_type == "gemini":
        try:
            return parse_gemini_response(raw_data, model=model)
        except AIResponseTruncatedError:
            raise
        except ValueError as exc:
            raise AIProviderResponseError(str(exc)) from exc

    choices = raw_data.get("choices")
    if not isinstance(choices, list) or not choices:
        if "choices" not in raw_data:
            return raw_data
        raise AIProviderResponseError(
            f"OpenAI 兼容响应缺少 choices: {str(raw_data)[:200]}"
        )

    return raw_data


@dataclass
class ProviderConfig:
    id: str
    base_url: str
    api_key: str
    model: str
    timeout: float = 15.0
    provider_type: str = "openai"
    allow_private: bool = False


class AIProviderManager:
    def __init__(self, total_deadline: float = 35.0):
        self.total_deadline = total_deadline

    async def _call_single_provider(
        self, provider: ProviderConfig, payload: Dict[str, Any], timeout: float
    ) -> Dict[str, Any]:
        from tg_signer.version import get_user_agent

        provider_type = (
            (getattr(provider, "provider_type", None) or "openai").strip().lower()
        )
        raw_base = (provider.base_url or "").strip() or DEFAULT_PROVIDER_BASE_URLS.get(
            provider_type, ""
        )
        try:
            validated_base = validate_ai_endpoint_url(
                raw_base,
                allow_private=bool(getattr(provider, "allow_private", False)),
            )
        except ValueError as exc:
            raise AIProviderConfigError(
                sanitize_ai_error(exc, secrets=[provider.api_key])
            ) from exc

        ua = get_user_agent("AIFailover")
        thinking_disabled = False
        if provider_type == "openai_responses":
            url, headers, req_body = build_openai_responses_request(
                base_url=validated_base,
                api_key=provider.api_key,
                model=provider.model,
                payload=payload,
                user_agent=ua,
            )
        elif provider_type == "anthropic":
            url, headers, req_body = build_anthropic_request(
                base_url=validated_base,
                api_key=provider.api_key,
                model=provider.model,
                payload=payload,
                user_agent=ua,
            )
        elif provider_type == "gemini":
            url, headers, req_body = build_gemini_request(
                base_url=validated_base,
                api_key=provider.api_key,
                model=provider.model,
                payload=payload,
                user_agent=ua,
            )
        elif provider_type == "cloudflare":
            from tg_signer.ai_tools import (
                _build_cloudflare_run_url,
                disables_cloudflare_thinking,
            )

            headers = {
                "Authorization": f"Bearer {provider.api_key}",
                "Content-Type": "application/json",
                "User-Agent": ua,
            }
            url = _build_cloudflare_run_url(validated_base, provider.model)
            req_body = {k: v for k, v in payload.items() if k != "model"}
            req_body.setdefault("stream", False)
            thinking_disabled = disables_cloudflare_thinking(provider.model)
            if thinking_disabled and "chat_template_kwargs" not in req_body:
                req_body["chat_template_kwargs"] = {"enable_thinking": False}
        else:
            headers = {
                "Authorization": f"Bearer {provider.api_key}",
                "Content-Type": "application/json",
                "User-Agent": ua,
            }
            url = append_ai_endpoint_path(validated_base, "/chat/completions")
            req_body = payload

        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            headers={"User-Agent": ua},
        ) as client:
            resp = await client.post(url, headers=headers, json=req_body)
            if 300 <= resp.status_code < 400:
                raise AIProviderConfigError(
                    f"AI 端点返回重定向 (HTTP {resp.status_code})，已出于 SSRF 防护拒绝自动跟随",
                    status_code=resp.status_code,
                )
            if resp.status_code in {401, 403}:
                raise AIProviderConfigError(
                    f"HTTP {resp.status_code} Unauthorized: "
                    f"{sanitize_ai_error(resp.text, secrets=[provider.api_key])}",
                    status_code=resp.status_code,
                )
            if resp.status_code == 404:
                raise AIProviderConfigError(
                    f"HTTP 404 Model Not Found: "
                    f"{sanitize_ai_error(resp.text, secrets=[provider.api_key])}",
                    status_code=resp.status_code,
                )
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise AIProviderResponseError(
                    f"HTTP {resp.status_code}: "
                    f"{sanitize_ai_error(resp.text or str(exc), secrets=[provider.api_key])}",
                    status_code=resp.status_code,
                ) from exc
            try:
                data = resp.json()
            except json.JSONDecodeError as exc:
                # 200 但响应体不是 JSON：属于该节点瞬时故障，交由上层故障转移，
                # 不能让 JSONDecodeError（ValueError 子类）误入配置异常分支中断容灾。
                raise AIProviderResponseError(
                    f"HTTP 200 响应体非 JSON: {sanitize_ai_error(resp.text, secrets=[provider.api_key], max_length=200)}"
                ) from exc
            return normalize_ai_response(
                data,
                provider_type=provider_type,
                model=provider.model,
                allow_reasoning_fallback=thinking_disabled,
            )

    async def dispatch_request(
        self,
        payload: Dict[str, Any],
        providers: List[ProviderConfig],
        *,
        abort_on_config_error: bool = True,
    ) -> Dict[str, Any]:
        """按顺序尝试各节点；返回首个成功响应。

        abort_on_config_error=True（默认）：认证/模型等配置类错误立即中断，
        因为同一份配置下后续节点通常同样不可用。
        abort_on_config_error=False：配置类错误也仅记录并继续下一节点，
        适用于"备用节点列表"场景——不该因某个备用节点密钥失效而放弃其余节点。
        """
        start_time = time.monotonic()
        errors: List[str] = []
        from tg_signer.runtime import get_runtime_context
        from tg_signer.runtime.diagnostics import Latency

        telemetry = get_runtime_context().telemetry

        if not providers:
            raise AIAllProvidersFailedError("未配置任何 AI 提供方")

        for provider in providers:
            elapsed = time.monotonic() - start_time
            remaining_time = self.total_deadline - elapsed
            if remaining_time <= 0.2:
                logger.warning(
                    "AI 请求剩余全局预算耗尽 (%.2fs)，终止故障转移", remaining_time
                )
                break

            # 子预算必须严格不超过剩余全局预算，避免单个慢节点拖穿总期限
            sub_budget = min(provider.timeout, max(0.1, remaining_time - 0.2))
            logger.info(
                "正在尝试 AI 节点 %s (子预算 %.1fs, 剩余 %.1fs)",
                provider.id,
                sub_budget,
                remaining_time,
            )

            # 让提供方配置的模型名参与请求，避免按节点选模型成为空操作
            call_payload = dict(payload)
            if provider.model:
                call_payload.setdefault("model", provider.model)

            started_attempt = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    self._call_single_provider(
                        provider, call_payload, timeout=sub_budget
                    ),
                    timeout=sub_budget,
                )
                return result
            except AIResponseTruncatedError:
                # 输出截断必须直接向上抛出，交由调用方翻倍 max_tokens 重试或中止当前步骤，
                # 禁止吞掉截断错误去解析残缺 JSON。
                raise
            except (TimeoutError, asyncio.TimeoutError) as e:
                logger.warning("AI 节点 %s 响应超时: %s", provider.id, e)
                errors.append(f"{provider.id}: timeout")
            except AIProviderConfigError as e:
                if abort_on_config_error:
                    logger.error("AI 节点 %s 配置异常，中断容灾: %s", provider.id, e)
                    raise
                logger.warning(
                    "AI 节点 %s 配置异常，跳过并尝试下一节点: %s", provider.id, e
                )
                errors.append(f"{provider.id}: config error")
            except ValueError as e:
                # 兼容直接抛 ValueError 的旧调用方
                if abort_on_config_error:
                    logger.error("AI 节点 %s 配置异常，中断容灾: %s", provider.id, e)
                    raise
                logger.warning("AI 节点 %s 配置异常，跳过: %s", provider.id, e)
                errors.append(f"{provider.id}: config error")
            except Exception as e:
                logger.warning(
                    "AI 节点 %s 临时服务故障，进入下一候选: %s", provider.id, e
                )
                errors.append(f"{provider.id}: {str(e)}")
            finally:
                telemetry.observe(
                    Latency.AI, (time.monotonic() - started_attempt) * 1000
                )

        raise AIAllProvidersFailedError(
            f"全部 AI 提供方均调用失败: {'; '.join(errors)}"
        )


def as_attribute_object(value: Any) -> Any:
    """把 OpenAI 兼容响应的嵌套 dict 递归转换为属性可访问对象。

    ai_tools 现有代码以 `completion.choices[0].message.content` 的属性形式
    消费响应；原生 httpx 返回的是 dict，这里做一次等价适配，避免改动调用方。
    """
    from types import SimpleNamespace

    if isinstance(value, dict):
        return SimpleNamespace(**{k: as_attribute_object(v) for k, v in value.items()})
    if isinstance(value, list):
        return [as_attribute_object(v) for v in value]
    return value


def build_provider_configs(
    entries: List[Dict[str, Any]],
    *,
    default_model: Optional[str] = None,
    timeout: float = 15.0,
    allow_private: bool = False,
) -> List[ProviderConfig]:
    """把配置字典列表（base_url/api_key/model/provider）转换为 ProviderConfig 列表。"""
    providers: List[ProviderConfig] = []
    for index, entry in enumerate(entries or []):
        api_key = str(entry.get("api_key") or "").strip()
        if not api_key:
            continue
        provider_type = (
            str(entry.get("provider") or entry.get("provider_type") or "openai")
            .strip()
            .lower()
            or "openai"
        )
        providers.append(
            ProviderConfig(
                id=str(entry.get("id") or f"provider-{index + 1}"),
                base_url=str(entry.get("base_url") or "").strip(),
                api_key=api_key,
                model=str(entry.get("model") or default_model or "").strip(),
                timeout=timeout,
                provider_type=provider_type,
                allow_private=bool(entry.get("allow_private", allow_private)),
            )
        )
    return providers
