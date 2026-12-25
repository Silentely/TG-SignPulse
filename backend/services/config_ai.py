"""AI 模型与视觉配置 Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional

from backend.services.config_common import (
    TINY_1X1_PNG,
    _logger,
    fallback_provider_id,
)


class AIConfigMixin:
    """AI 配置读写与连通性测试。"""

    def _get_ai_config_file(self) -> Path:
        """获取 AI 配置文件路径"""
        return self.workdir / ".openai_config.json"

    def get_ai_config(self) -> Optional[Dict]:
        """
        获取 AI 配置，优先解密加密的 API Key，兼容旧版明文。

        返回值约定：
        - 整体 None：配置文件不存在或为空
        - api_key 非空字符串：解密后的明文（或旧版明文）
        - api_key 为 None 且 api_key_decrypt_failed=True：磁盘有密文但
          APP_SECRET_KEY 不匹配/损坏，业务路径视为「密钥不可用」
        - 磁盘上仍以 Fernet 密文存储

        Returns:
            配置字典，如果不存在则返回 None
        """
        config_file = self._get_ai_config_file()
        raw = self._read_json_file(config_file)
        if not raw:
            return None

        api_key = raw.get("api_key", "") or ""
        decrypt_failed = False
        if api_key:
            try:
                from tg_signer.security import decrypt_secret

                api_key = decrypt_secret(api_key) or ""
            except Exception as exc:
                _logger.warning(
                    "AI API Key 解密失败（可能 APP_SECRET_KEY 不匹配），"
                    "密钥不可用于外发；仅更新 model/base_url 时将保留磁盘密文: %s",
                    exc,
                )
                api_key = None
                decrypt_failed = True

        fallback_raw = raw.get("fallback_providers")
        fallback_providers: list[dict] = []
        if isinstance(fallback_raw, list):
            from tg_signer.security import decrypt_secret as _decrypt_secret

            for entry in fallback_raw:
                if not isinstance(entry, dict):
                    continue
                entry = dict(entry)
                enc_key = entry.get("api_key")
                if enc_key:
                    try:
                        entry["api_key"] = _decrypt_secret(enc_key) or ""
                    except Exception as exc:
                        # 单个备用密钥损坏不应拖垮整份配置
                        _logger.warning(
                            "备用 AI 节点密钥解密失败，跳过该节点 (%s): %s",
                            entry.get("base_url"),
                            exc,
                        )
                        continue
                fallback_providers.append(entry)

        provider = raw.get("provider")
        cf_account_id = raw.get("cloudflare_account_id")
        base_url = raw.get("base_url")
        model = raw.get("model")

        # 存量配置自适应识别（读时识别 CF URL / 模型自动转新格式，旧配置不失效）
        if not provider:
            if base_url:
                cf_match = re.search(
                    r"^https://api\.cloudflare\.com/client/v4/accounts/([a-fA-F0-9]{32})/ai(?:/|$)",
                    str(base_url).strip(),
                )
                if cf_match:
                    provider = "cloudflare"
                    if not cf_account_id:
                        cf_account_id = cf_match.group(1)
            if not provider and model and str(model).strip().startswith("@cf/"):
                provider = "cloudflare"
            if not provider:
                provider = "openai"

        if provider == "cloudflare" and not base_url and cf_account_id:
            base_url = (
                f"https://api.cloudflare.com/client/v4/accounts/{cf_account_id}/ai"
            )

        return {
            "api_key": api_key,
            "base_url": base_url,
            "model": model,
            "api_key_decrypt_failed": decrypt_failed,
            "fallback_providers": fallback_providers,
            "provider": provider,
            "cloudflare_account_id": cf_account_id,
            "allow_private_endpoints": bool(raw.get("allow_private_endpoints", False)),
        }

    @staticmethod
    def _is_masked_secret_placeholder(value: Optional[str]) -> bool:
        text = (value or "").strip()
        if not text:
            return False
        return "****" in text or text.endswith("***")

    def save_ai_config(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        fallback_providers: Optional[list[dict]] = None,
        provider: Optional[str] = None,
        cloudflare_account_id: Optional[str] = None,
        allow_private_endpoints: Optional[bool] = None,
    ) -> bool:
        """
        保存 AI 配置，API Key 使用 Fernet 加密存储

        Args:
            api_key: API Key / Token
            base_url: API Base URL（可选）
            model: 模型名称（可选）
            fallback_providers: 备用节点列表（可选）
            provider: 提供商类型（openai / openai_responses / anthropic / gemini / cloudflare）
            cloudflare_account_id: Cloudflare Account ID（32 位 hex）
            allow_private_endpoints: 是否允许内网/本地 AI 网关（默认 False）

        Returns:
            是否成功保存
        """
        from tg_signer.ai_protocols import (
            VALID_AI_PROVIDERS,
            normalize_ai_base_url,
            validate_ai_endpoint_url,
        )

        existing = self.get_ai_config() or {}
        existing_provider = existing.get("provider") or "openai"
        target_provider = (provider or existing_provider).strip().lower()

        if target_provider not in VALID_AI_PROVIDERS:
            raise ValueError(
                f"不支持的 AI 提供商类型: {target_provider}，"
                f"仅支持 {', '.join(sorted(VALID_AI_PROVIDERS))}"
            )

        effective_allow_private = (
            bool(allow_private_endpoints)
            if allow_private_endpoints is not None
            else bool(existing.get("allow_private_endpoints", False))
        )

        target_cf_id = cloudflare_account_id
        if target_provider == "cloudflare":
            if target_cf_id is not None:
                target_cf_id = str(target_cf_id).strip()
            if not target_cf_id:
                target_cf_id = existing.get("cloudflare_account_id")
            if target_cf_id and not re.fullmatch(r"[a-fA-F0-9]{32}", target_cf_id):
                raise ValueError("Cloudflare Account ID 必须为 32 位十六进制字符串")
            if not target_cf_id:
                raise ValueError("Cloudflare 提供商必须配置 32 位 Account ID")
            # P1: 目标为 cloudflare 时，必须严格以 target_cf_id 为准重建 base_url，
            # 丢弃外部残留的旧端点（如旧 OpenAI URL），防止 Token 错发
            base_url = (
                f"https://api.cloudflare.com/client/v4/accounts/{target_cf_id}/ai"
            )
            if not model:
                model = (
                    existing.get("model") or "@cf/meta/llama-3.2-11b-vision-instruct"
                )
        else:
            if existing_provider != target_provider:
                # 切换非 Cloudflare 提供商时，若残留为 CF 端点则置空
                if not base_url or "api.cloudflare.com" in str(base_url):
                    base_url = None

        if base_url:
            validate_ai_endpoint_url(
                str(base_url).strip(), allow_private=effective_allow_private
            )
        for entry in fallback_providers or []:
            entry_base = entry.get("base_url") if isinstance(entry, dict) else None
            if entry_base and "****" not in str(entry_base):
                validate_ai_endpoint_url(
                    str(entry_base).strip(), allow_private=effective_allow_private
                )

        raw_api_key = (api_key or "").strip()
        normalized_api_key = (
            "" if self._is_masked_secret_placeholder(raw_api_key) else raw_api_key
        )

        # D1 校验：切换 provider 时强制要求重新提供 key，禁止静默复用旧 provider 密钥
        if (
            existing
            and existing.get("api_key")
            and existing_provider != target_provider
            and not normalized_api_key
        ):
            raise ValueError(
                f"切换 AI 提供商（{existing_provider} -> {target_provider}）必须重新提供对应的 API Key/Token，禁止复用旧密钥"
            )

        # D1 扩展守卫：同 provider 内修改规范化后的 base_url 且未提供新 api_key 时拒绝沿用旧密钥
        if (
            existing
            and (existing.get("api_key") or existing.get("api_key_decrypt_failed"))
            and existing_provider == target_provider
            and target_provider != "cloudflare"
        ):
            old_norm_url = normalize_ai_base_url(existing.get("base_url"))
            new_norm_url = normalize_ai_base_url(base_url)
            if old_norm_url != new_norm_url and not normalized_api_key:
                raise ValueError(
                    "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                    "修改 AI Base URL 后必须重新填写 API Key，禁止将旧密钥发送到新端点"
                )

        final_api_key = normalized_api_key or (existing.get("api_key") or "")

        config_file = self._get_ai_config_file()
        existing_raw = self._read_json_file(config_file) or {}
        raw_disk_key = str(existing_raw.get("api_key") or "").strip()

        # 解密失败且本次未提供新 key：仅在 provider 未变更时保留磁盘密文
        keep_ciphertext = (
            existing_provider == target_provider
            and not normalized_api_key
            and not final_api_key
            and bool(existing.get("api_key_decrypt_failed"))
            and bool(raw_disk_key)
        )
        if not final_api_key and not keep_ciphertext:
            raise ValueError("API Key 不能为空")

        existing_raw["provider"] = target_provider
        existing_raw["allow_private_endpoints"] = effective_allow_private
        if target_provider == "cloudflare":
            if target_cf_id:
                existing_raw["cloudflare_account_id"] = target_cf_id
        else:
            existing_raw.pop("cloudflare_account_id", None)

        if keep_ciphertext:
            # 密文保持不动，仅写元数据字段
            existing_raw["base_url"] = base_url if base_url else None
            existing_raw["model"] = model if model else None
            if fallback_providers is not None:
                existing_raw["fallback_providers"] = self._encode_encrypted_fallbacks(
                    fallback_providers, existing_raw.get("fallback_providers")
                )
            return self._write_json_file(config_file, existing_raw)

        # 使用 Fernet 加密，但存储为 api_key 字段以兼容 OpenAIConfigManager
        try:
            from tg_signer.security import encrypt_secret

            existing_raw["api_key"] = encrypt_secret(str(final_api_key))
        except Exception as exc:
            _logger.error("AI API Key 加密失败，拒绝保存明文: %s", exc)
            raise ValueError("API Key 加密失败，请检查 APP_SECRET_KEY 配置") from exc

        existing_raw["base_url"] = base_url if base_url else None
        existing_raw["model"] = model if model else None
        if fallback_providers is not None:
            existing_raw["fallback_providers"] = self._encode_encrypted_fallbacks(
                fallback_providers, existing_raw.get("fallback_providers")
            )

        return self._write_json_file(config_file, existing_raw)

    @staticmethod
    def _encode_encrypted_fallbacks(
        fallback_providers: Optional[list[dict]],
        existing_raw: Optional[list[dict]] = None,
    ) -> Optional[list[dict]]:
        """把备用节点明文密钥加密为 Fernet 密文；空列表表示清空。

        api_key 留空时按 (base_url, model) 复用磁盘上已有的密文，
        以支持前端"留空表示不修改该节点密钥"的编辑体验。
        """
        if not fallback_providers:
            return None
        from tg_signer.ai_protocols import normalize_ai_base_url
        from tg_signer.security import encrypt_secret

        reused: dict[tuple, str] = {}
        reused_by_id: dict[str, dict] = {}
        for old in existing_raw or []:
            if not isinstance(old, dict):
                continue
            norm_old_url = normalize_ai_base_url(old.get("base_url"))
            key = (norm_old_url, old.get("model"))
            if old.get("api_key"):
                reused[key] = old["api_key"]
                reused_by_id[
                    old.get("id")
                    or fallback_provider_id(old.get("base_url"), old.get("model"))
                ] = old

        encoded: list[dict] = []
        for entry in fallback_providers:
            if not isinstance(entry, dict):
                continue
            raw_key = str(entry.get("api_key") or "").strip()
            api_key = (
                "" if AIConfigMixin._is_masked_secret_placeholder(raw_key) else raw_key
            )
            if api_key:
                ciphertext = encrypt_secret(api_key)
                old = reused_by_id.get(str(entry.get("id") or ""))
            else:
                old = reused_by_id.get(str(entry.get("id") or ""))
                incoming_url = str(entry.get("base_url") or "")
                old_norm_url = normalize_ai_base_url(old.get("base_url")) if old else ""
                inc_norm_url = normalize_ai_base_url(incoming_url)
                if old and ("****" in incoming_url or inc_norm_url == old_norm_url):
                    entry = {
                        **entry,
                        "base_url": old.get("base_url"),
                    }
                    ciphertext = old.get("api_key")
                elif old:
                    raise ValueError(
                        "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                        "备用 AI 节点 URL 已修改，请重新填写该节点的 API Key"
                    )
                else:
                    ciphertext = reused.get((inc_norm_url, entry.get("model")))
            if not ciphertext:
                continue
            encoded_item: dict[str, Any] = {
                "id": entry.get("id")
                or fallback_provider_id(entry.get("base_url"), entry.get("model")),
                "base_url": entry.get("base_url"),
                "model": entry.get("model"),
                "api_key": ciphertext,
            }
            resolved_provider = entry.get("provider") or (
                old.get("provider") if isinstance(old, dict) else None
            )
            if resolved_provider:
                encoded_item["provider"] = str(resolved_provider).strip().lower()
            encoded.append(encoded_item)
        return encoded

    def delete_ai_config(self) -> bool:
        """
        删除 AI 配置

        Returns:
            是否成功删除
        """
        config_file = self._get_ai_config_file()

        if not config_file.exists():
            return True

        try:
            config_file.unlink()
            return True
        except OSError:
            return False

    async def test_ai_connection(self) -> Dict:
        """
        测试 AI 连接。

        使用 get_ai_config() 拿到的明文 API Key 发起请求；
        不得把磁盘上的 Fernet 密文直接传给 OpenAI。
        """
        import time

        started_at = time.monotonic()
        config = self.get_ai_config()

        if not config:
            return {
                "success": False,
                "message": "未配置 AI API Key",
                "latency_ms": 0,
                "error_summary": "未配置 AI API Key",
            }

        api_key = (config.get("api_key") or "").strip()
        base_url = config.get("base_url")
        provider = (config.get("provider") or "openai").strip().lower()
        allow_private = bool(config.get("allow_private_endpoints", False))
        all_secrets = [api_key] + [
            str(p.get("api_key") or "").strip()
            for p in (config.get("fallback_providers") or [])
            if isinstance(p, dict) and p.get("api_key")
        ]
        from tg_signer.ai_protocols import (
            NATIVE_HTTP_AI_PROVIDERS,
            sanitize_ai_error,
            validate_ai_endpoint_url,
        )
        from tg_signer.ai_tools import (
            DEFAULT_MODEL,
            is_token_param_rejection_error,
            prefers_max_completion_tokens,
        )

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started_at) * 1000))

        def _sanitize_res(res: Dict[str, Any]) -> Dict[str, Any]:
            if not isinstance(res, dict):
                return res
            sanitized: Dict[str, Any] = {}
            for k, v in res.items():
                if isinstance(v, str):
                    sanitized[k] = sanitize_ai_error(
                        v, secrets=all_secrets, max_length=600
                    )
                elif isinstance(v, dict):
                    sanitized[k] = _sanitize_res(v)
                elif isinstance(v, list):
                    sanitized[k] = [
                        sanitize_ai_error(x, secrets=all_secrets, max_length=600)
                        if isinstance(x, str)
                        else x
                        for x in v
                    ]
                else:
                    sanitized[k] = v
            return sanitized

        model = config.get("model") or DEFAULT_MODEL

        if not api_key:
            return _sanitize_res(
                {
                    "success": False,
                    "message": "API Key 为空或解密失败",
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "API Key 为空或解密失败",
                }
            )

        # 防御：若仍是密文格式，说明解密链路异常，拒绝外发
        from tg_signer.security import is_encrypted_secret

        if is_encrypted_secret(api_key):
            return _sanitize_res(
                {
                    "success": False,
                    "message": "API Key 解密失败，请检查 APP_SECRET_KEY 后重新保存",
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "API Key 解密失败",
                }
            )

        if base_url:
            try:
                validate_ai_endpoint_url(
                    str(base_url).strip(), allow_private=allow_private
                )
            except ValueError as ve:
                safe_err = sanitize_ai_error(ve, secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"AI Base URL 不安全或格式无效: {safe_err}",
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_err,
                    }
                )

        if provider in NATIVE_HTTP_AI_PROVIDERS:
            try:
                from tg_signer.ai_failover import AIProviderManager, ProviderConfig

                manager = AIProviderManager(total_deadline=20.0)
                provider_cfg = ProviderConfig(
                    id=f"test-{provider}",
                    base_url=str(base_url or ""),
                    api_key=api_key,
                    model=model,
                    timeout=18.0,
                    provider_type=provider,
                    allow_private=allow_private,
                )
                result = await manager.dispatch_request(
                    payload={
                        "model": model,
                        "messages": [
                            {"role": "user", "content": "Say 'test ok' in 2 words"}
                        ],
                        "max_tokens": 64,
                    },
                    providers=[provider_cfg],
                    abort_on_config_error=True,
                )
                content = (
                    result.get("choices", [{}])[0].get("message", {}).get("content", "")
                )
                return _sanitize_res(
                    {
                        "success": True,
                        "message": f"连接成功！模型响应: {content}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": None,
                    }
                )
            except Exception as e:
                safe_msg = sanitize_ai_error(e, secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"连接失败: {safe_msg}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_msg,
                    }
                )

        from tg_signer.ai_tools import is_cloudflare_vision

        if is_cloudflare_vision(model=model, base_url=base_url, provider=provider):
            try:
                from tg_signer.ai_tools import AITools

                ai_tools = AITools(
                    {"api_key": api_key, "base_url": base_url, "model": model}
                )
                # 连通性探测必须走和生产完全同一条视觉请求代码路径（使用合法 1x1 PNG）
                answer = await ai_tools._cloudflare_vision_query(
                    TINY_1X1_PNG,
                    "Say test ok in 2 words",
                    model=model,
                    max_tokens=64,
                )
                if not answer or not isinstance(answer, str) or not answer.strip():
                    return _sanitize_res(
                        {
                            "success": False,
                            "message": "连接失败: Cloudflare 响应中未包含有效 answer",
                            "model_used": model,
                            "latency_ms": _elapsed_ms(),
                            "error_summary": "Cloudflare 响应中未包含有效 answer",
                        }
                    )
                return _sanitize_res(
                    {
                        "success": True,
                        "message": f"连接成功！Cloudflare 响应: {answer.strip()}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": None,
                    }
                )
            except Exception as e:
                err_parts = [str(e)]
                curr = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
                while curr is not None:
                    if str(curr):
                        err_parts.append(str(curr))
                    curr = getattr(curr, "__cause__", None) or getattr(
                        curr, "__context__", None
                    )
                safe_msg = sanitize_ai_error(" | ".join(err_parts), secrets=all_secrets)
                return _sanitize_res(
                    {
                        "success": False,
                        "message": f"连接失败: {safe_msg}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": safe_msg,
                    }
                )

        try:
            from openai import AsyncOpenAI

            from tg_signer.version import get_user_agent

            client = AsyncOpenAI(
                api_key=api_key,
                base_url=base_url,
                default_headers={"User-Agent": get_user_agent("SettingsTest")},
            )

            # 发送测试请求，自适应兼容新模型（如 gpt-5 / o 系列废弃 max_tokens 改用 max_completion_tokens）
            token_key = (
                "max_completion_tokens"
                if prefers_max_completion_tokens(model)
                else "max_tokens"
            )
            # 推理模型的 max_completion_tokens 包含 reasoning tokens，给 64 以免被思考过程耗尽产生空响应
            test_tokens = 64 if token_key == "max_completion_tokens" else 10
            request_kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": "Say 'test ok' in 2 words"}],
                token_key: test_tokens,
            }

            try:
                response = await client.chat.completions.create(**request_kwargs)
            except Exception as e:
                token_reject = is_token_param_rejection_error(e)
                if token_reject:
                    alt_token_key = (
                        "max_completion_tokens"
                        if token_reject == "max_tokens"
                        else "max_tokens"
                    )
                    request_kwargs.pop(token_reject, None)
                    request_kwargs[alt_token_key] = (
                        64 if alt_token_key == "max_completion_tokens" else 10
                    )
                    response = await client.chat.completions.create(**request_kwargs)
                else:
                    raise

            return _sanitize_res(
                {
                    "success": True,
                    "message": f"连接成功！模型响应: {response.choices[0].message.content}",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": None,
                }
            )

        except ImportError:
            return _sanitize_res(
                {
                    "success": False,
                    "message": "未安装 openai 库，请运行: pip install openai",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "未安装 openai 库",
                }
            )
        except Exception as e:
            err_parts = [str(e)]
            curr = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
            while curr is not None:
                if str(curr):
                    err_parts.append(str(curr))
                curr = getattr(curr, "__cause__", None) or getattr(
                    curr, "__context__", None
                )
            safe_msg = sanitize_ai_error(" | ".join(err_parts), secrets=all_secrets)
            return _sanitize_res(
                {
                    "success": False,
                    "message": f"连接失败: {safe_msg}",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": safe_msg,
                }
            )
