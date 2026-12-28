"""原生多协议 AI 传输层、SSRF 校验、错误脱敏与 AIProviderManager 集成测试。"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from tg_signer.ai_failover import (
    AIProviderConfigError,
    AIProviderManager,
    ProviderConfig,
)
from tg_signer.ai_protocols import (
    AIResponseTruncatedError,
    build_anthropic_request,
    build_gemini_request,
    build_openai_responses_request,
    map_reasoning_effort_to_gemini_budget,
    parse_anthropic_response,
    parse_gemini_response,
    parse_openai_responses_response,
    sanitize_ai_error,
    strip_thinking_blocks,
    validate_ai_endpoint_url,
)
from tg_signer.ai_tools import AITools


def test_openai_responses_parses_output_and_raises_truncated_on_incomplete():
    payload = {
        "model": "gpt-5-mini",
        "messages": [
            {"role": "system", "content": "Return JSON only."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Pick one"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,AAAA"},
                    },
                ],
            },
        ],
        "max_completion_tokens": 256,
        "reasoning_effort": "low",
        "response_format": {"type": "json_object"},
    }
    url, headers, body = build_openai_responses_request(
        base_url="https://api.openai.com/v1",
        api_key="sk-resp-test-1234",
        model="gpt-5-mini",
        payload=payload,
    )
    assert url == "https://api.openai.com/v1/responses"
    assert headers["Authorization"] == "Bearer sk-resp-test-1234"
    assert body["instructions"] == "Return JSON only."
    assert body["max_output_tokens"] == 256
    assert body["reasoning"] == {"effort": "low"}
    assert body["text"] == {"format": {"type": "json_object"}}
    assert body["input"][0]["content"][1]["type"] == "input_image"

    parsed = parse_openai_responses_response(
        {
            "id": "resp_123",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"option": 2}'}],
                }
            ],
            "usage": {"input_tokens": 12, "output_tokens": 5},
        },
        model="gpt-5-mini",
    )
    assert parsed["choices"][0]["message"]["content"] == '{"option": 2}'
    assert parsed["usage"]["prompt_tokens"] == 12
    assert parsed["usage"]["completion_tokens"] == 5

    with pytest.raises(AIResponseTruncatedError):
        parse_openai_responses_response(
            {
                "id": "resp_trunc",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": '{"opt'}],
                    }
                ],
            },
            model="gpt-5-mini",
        )


def test_anthropic_messages_strips_thinking_blocks_and_raises_truncated_on_max_tokens():
    payload = {
        "model": "claude-sonnet-4-20250514",
        "messages": [
            {"role": "system", "content": "Solve captcha"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64,BBBB"},
                    },
                ],
            },
        ],
        "max_tokens": 512,
        "temperature": 0.1,
    }
    url, headers, body = build_anthropic_request(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test-9999",
        model="claude-sonnet-4-20250514",
        payload=payload,
    )
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "sk-ant-test-9999"
    assert headers["anthropic-version"] == "2023-06-01"
    assert body["system"] == "Solve captcha"
    assert body["max_tokens"] == 512
    assert body["messages"][0]["content"][1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"},
    }

    parsed = parse_anthropic_response(
        {
            "id": "msg_1",
            "stop_reason": "end_turn",
            "content": [
                {"type": "thinking", "thinking": "internal chain of thought"},
                {
                    "type": "text",
                    "text": '<think>secret reasoning</think>\n{"option": 3}',
                },
            ],
            "usage": {"input_tokens": 20, "output_tokens": 8},
        },
        model="claude-sonnet-4-20250514",
    )
    assert parsed["choices"][0]["message"]["content"] == '{"option": 3}'
    assert strip_thinking_blocks("<thinking>abc</thinking>42") == "42"

    with pytest.raises(AIResponseTruncatedError):
        parse_anthropic_response(
            {
                "id": "msg_trunc",
                "stop_reason": "max_tokens",
                "content": [{"type": "text", "text": '{"option":'}],
            },
            model="claude-sonnet-4-20250514",
        )


def test_gemini_contents_maps_reasoning_budget_and_raises_truncated_on_max_tokens():
    assert map_reasoning_effort_to_gemini_budget(None) is None
    assert map_reasoning_effort_to_gemini_budget("none") == 0
    assert map_reasoning_effort_to_gemini_budget("low") == 1024
    assert map_reasoning_effort_to_gemini_budget("medium") == 4096
    assert map_reasoning_effort_to_gemini_budget("high") == 8192

    payload = {
        "model": "gemini-2.5-flash",
        "messages": [
            {"role": "system", "content": "Answer in JSON"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Identify"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,CCCC"},
                    },
                ],
            },
        ],
        "max_tokens": 300,
        "reasoning_effort": "none",
        "response_format": {"type": "json_object"},
    }
    url, headers, body = build_gemini_request(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIza-test-secret-key",
        model="gemini-2.5-flash",
        payload=payload,
    )
    assert (
        url
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    assert headers["x-goog-api-key"] == "AIza-test-secret-key"
    assert "AIza-test-secret-key" not in url
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["contents"][0]["parts"][1] == {
        "inlineData": {"mimeType": "image/png", "data": "CCCC"}
    }

    parsed = parse_gemini_response(
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "role": "model",
                        "parts": [
                            {"text": "hidden thought", "thought": True},
                            {"text": '{"option": 1}'},
                        ],
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 4},
        },
        model="gemini-2.5-flash",
    )
    assert parsed["choices"][0]["message"]["content"] == '{"option": 1}'
    assert parsed["usage"]["prompt_tokens"] == 15
    assert parsed["usage"]["completion_tokens"] == 4

    with pytest.raises(AIResponseTruncatedError):
        parse_gemini_response(
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": '{"opt'}]},
                    }
                ]
            },
            model="gemini-2.5-flash",
        )


def test_validate_ai_endpoint_url_blocks_loopback_metadata_and_allows_private_when_opted_in():
    assert (
        validate_ai_endpoint_url("HTTPS://Api.OpenAI.com/v1/")
        == "https://api.openai.com/v1"
    )

    for blocked in (
        "http://127.0.0.1:8000/v1",
        "http://localhost:11434/v1",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5:8080/v1",
        "http://192.168.1.20:8080/v1",
        "http://[::1]:8000/v1",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_ai_endpoint_url(blocked, allow_private=False)

    # 显式开启 allow_private 允许本地/内网 AI 网关
    assert (
        validate_ai_endpoint_url("http://127.0.0.1:11434/v1/", allow_private=True)
        == "http://127.0.0.1:11434/v1"
    )
    assert (
        validate_ai_endpoint_url("http://192.168.1.20:8080/v1", allow_private=True)
        == "http://192.168.1.20:8080/v1"
    )
    # 元数据服务地址即使开启内网网关仍拒绝
    with pytest.raises(ValueError):
        validate_ai_endpoint_url(
            "http://169.254.169.254/latest/meta-data", allow_private=True
        )


def test_sanitize_ai_error_masks_primary_and_fallback_keys():
    primary_key = "sk-primary-secret-987654"
    fallback_key = "sk-fallback-secret-123456"
    exc = RuntimeError(
        f"Upstream error: Bearer {primary_key}, x-api-key={fallback_key}, "
        f"key={fallback_key} " + ("x" * 500)
    )
    sanitized = sanitize_ai_error(exc, secrets=[primary_key, fallback_key])
    assert primary_key not in sanitized
    assert fallback_key not in sanitized
    assert "sk-p***" in sanitized
    assert "sk-f***" in sanitized
    assert len(sanitized) <= 320


@pytest.mark.asyncio
async def test_ai_provider_manager_failover_across_native_protocols_and_preserves_cloudflare():
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        url = str(request.url)
        if "/responses" in url:
            return httpx.Response(503, text="responses temporarily down")
        if "/v1/messages" in url:
            return httpx.Response(
                200,
                json={
                    "id": "msg_ok",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": '{"option": 2}'}],
                    "usage": {"input_tokens": 10, "output_tokens": 3},
                },
            )
        if "/ai/run/" in url:
            return httpx.Response(
                200,
                json={"success": True, "result": {"response": "cat"}},
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def make_mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return orig_async_client(*args, **kwargs)

    manager = AIProviderManager(total_deadline=20.0)
    providers = [
        ProviderConfig(
            id="p-resp",
            base_url="https://api.openai.com/v1",
            api_key="sk-resp-key",
            model="gpt-5-mini",
            provider_type="openai_responses",
        ),
        ProviderConfig(
            id="p-anth",
            base_url="https://api.anthropic.com",
            api_key="sk-anth-key",
            model="claude-sonnet-4-20250514",
            provider_type="anthropic",
        ),
    ]

    with patch("tg_signer.ai_failover.httpx.AsyncClient", side_effect=make_mock_client):
        result = await manager.dispatch_request(
            payload={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 64},
            providers=providers,
            abort_on_config_error=False,
        )

    assert result["choices"][0]["message"]["content"] == '{"option": 2}'
    assert len(calls) == 2
    assert calls[0][1].endswith("/responses")
    assert calls[1][1].endswith("/v1/messages")

    # 确认 Cloudflare Vision 路径在 AITools 中保持原样可用
    cf_tools = AITools(
        {
            "api_key": "cf-token",
            "provider": "cloudflare",
            "cloudflare_account_id": "0123456789abcdef0123456789abcdef",
            "model": "@cf/llava-hf/llava-1.5-7b-hf",
        }
    )
    assert cf_tools._is_cloudflare_vision() is True
    assert cf_tools.client is None
    with patch.object(
        cf_tools,
        "_call_cloudflare_vision_with_retries",
        new=AsyncMock(return_value="2"),
    ) as mock_cf:
        comp = await cf_tools._run_visual_completion_with_client(
            client=None,
            model="@cf/llava-hf/llava-1.5-7b-hf",
            messages=[{"role": "user", "content": "pick"}],
            temperature=0.1,
            max_tokens=64,
            expect_json=True,
        )
        assert mock_cf.await_count == 1
        assert json.loads(comp.choices[0].message.content) == {"answer": "2"}

    # 确认 SSRF 校验在 AIProviderManager 中生效（默认拒绝内网端点）
    with pytest.raises(AIProviderConfigError):
        await manager.dispatch_request(
            payload={"messages": [{"role": "user", "content": "hi"}]},
            providers=[
                ProviderConfig(
                    id="p-ssrf",
                    base_url="http://127.0.0.1:8080/v1",
                    api_key="sk-local",
                    model="local",
                    provider_type="openai_responses",
                )
            ],
            abort_on_config_error=True,
        )


@pytest.mark.parametrize(
    ("build_request", "path"),
    [
        (build_openai_responses_request, "/v1/responses"),
        (build_anthropic_request, "/v1/messages"),
        (build_gemini_request, "/v1/models/test:generateContent"),
    ],
)
def test_provider_path_is_added_before_query(build_request, path):
    url, _, _ = build_request(
        base_url="https://example.test/v1/?tenant=original",
        api_key="fake",
        model="test",
        payload={"messages": [{"role": "user", "content": "test"}]},
    )
    assert url == f"https://example.test{path}?tenant=original"
