"""AI 模型与视觉配置 Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from backend.services.config_common import (
    TINY_1X1_PNG,
    _logger,
    fallback_provider_id,
)


def _effective_normalized_endpoint(
    provider: str,
    base_url: Optional[str],
    cloudflare_account_id: Optional[str],
) -> str:
    """展开 provider 默认地址或 Cloudflare 账号地址后执行规范化，供 D1 比对使用。"""
    from tg_signer.ai_protocols import DEFAULT_PROVIDER_BASE_URLS, normalize_ai_base_url

    prov = (provider or "openai").strip().lower()
    url = str(base_url or "").strip()
    if prov == "cloudflare":
        cf_id = str(cloudflare_account_id or "").strip()
        if cf_id:
            url = f"https://api.cloudflare.com/client/v4/accounts/{cf_id}/ai"
    elif not url:
        url = DEFAULT_PROVIDER_BASE_URLS.get(prov, "")
    return normalize_ai_base_url(url)


class AIConfigMixin:
    """AI 配置读写与连通性测试。"""

    def _get_ai_config_file(self) -> Path:
        """获取 AI 配置文件路径"""
        return self.workdir / ".openai_config.json"

    def get_ai_config(self) -> Optional[Dict]:
        """
        获取主 AI 配置，优先解密加密的 API Key，兼容旧版明文。

        若磁盘文件仅包含 reply_ai（不含任何主 AI 字段），返回 None。
        """
        from tg_signer.ai_tools import (
            PRIMARY_AI_CONFIG_KEYS,
            OpenAIConfigManager,
            normalize_ai_config_entry,
        )

        raw, read_err = OpenAIConfigManager(self.workdir).read_raw_file_strict()
        if read_err or not raw:
            return None
        if not any(k in raw for k in PRIMARY_AI_CONFIG_KEYS):
            return None

        usable, meta, decrypt_failed, _err = normalize_ai_config_entry(
            raw, require_encrypted=False, strip_fallbacks=False
        )
        target = usable if usable is not None else meta
        if target is None:
            return None
        if decrypt_failed:
            target = dict(target)
            target["api_key"] = None
            target["api_key_decrypt_failed"] = True
        return target

    def get_reply_ai_config(self) -> Optional[Dict]:
        """读取磁盘 reply_ai 原始段（独立解密，不受主 AI 或环境变量影响）。"""
        from tg_signer.ai_tools import (
            DEFAULT_REPLY_CLOUDFLARE_MODEL,
            OpenAIConfigManager,
            normalize_ai_config_entry,
        )

        raw, read_err = OpenAIConfigManager(self.workdir).read_raw_file_strict()
        if read_err:
            return {
                "enabled": True,
                "api_key": None,
                "api_key_decrypt_failed": False,
                "error_code": read_err,
            }
        if not raw or "reply_ai" not in raw:
            return None
        reply_raw = raw["reply_ai"]
        if (
            not isinstance(reply_raw, dict)
            or "enabled" not in reply_raw
            or type(reply_raw["enabled"]) is not bool
        ):
            return {
                "enabled": True,
                "api_key": None,
                "api_key_decrypt_failed": False,
                "error_code": "REPLY_AI_INVALID_CONFIG",
            }
        enabled_val = reply_raw["enabled"]
        usable, meta, decrypt_failed, err = normalize_ai_config_entry(
            reply_raw,
            require_encrypted=True,
            strip_fallbacks=True,
            default_cf_model=DEFAULT_REPLY_CLOUDFLARE_MODEL,
        )
        base = usable if usable is not None else (meta or {})
        result = dict(base)
        result["enabled"] = enabled_val
        result["api_key_decrypt_failed"] = decrypt_failed
        result["error_code"] = err
        return result

    def resolve_effective_reply_ai_config(
        self, *, primary_override: Optional[Dict] = None
    ):
        from tg_signer.ai_tools import OpenAIConfigManager

        return OpenAIConfigManager(self.workdir).resolve_reply_config(
            primary_override=primary_override
        )

    @staticmethod
    def _is_masked_secret_placeholder(value: Optional[str]) -> bool:
        text = (value or "").strip()
        if not text:
            return False
        return "****" in text or text.endswith("***")

    @classmethod
    def _build_reply_ai_disk_entry(
        cls,
        incoming: Dict[str, Any],
        existing_raw: Dict[str, Any],
    ) -> Dict[str, Any]:
        """校验并构造待写盘的 reply_ai 段，严格隔离于主 AI，遵循 D1 与 SSRF。"""
        from tg_signer.ai_protocols import (
            VALID_AI_PROVIDERS,
            validate_ai_endpoint_url,
        )
        from tg_signer.ai_tools import (
            DEFAULT_REPLY_CLOUDFLARE_MODEL,
            normalize_ai_config_entry,
        )
        from tg_signer.security import encrypt_secret, is_encrypted_secret

        enabled = incoming.get("enabled")
        if enabled is None:
            if (
                existing_raw
                and "enabled" in existing_raw
                and type(existing_raw["enabled"]) is bool
            ):
                enabled = existing_raw["enabled"]
            else:
                raise ValueError("reply_ai.enabled 必须显式指定为布尔值")
        elif type(enabled) is not bool:
            raise ValueError("reply_ai.enabled 必须为布尔值")

        existing_meta: Dict[str, Any] = {}
        existing_err: Optional[str] = None
        raw_existing_key = str(existing_raw.get("api_key") or "").strip()
        if existing_raw:
            _usable, meta, _dec_failed, existing_err = normalize_ai_config_entry(
                existing_raw,
                require_encrypted=True,
                strip_fallbacks=True,
                default_cf_model=DEFAULT_REPLY_CLOUDFLARE_MODEL,
            )
            if isinstance(meta, dict):
                existing_meta = meta

        existing_provider = existing_meta.get("provider") if existing_meta else None
        raw_key = str(incoming.get("api_key") or "").strip()
        normalized_key = "" if cls._is_masked_secret_placeholder(raw_key) else raw_key

        # P0 #5：原回复段存在密文但元数据无法可靠解析时，禁止绕过 D1 复用旧密文。
        if (
            raw_existing_key
            and (
                not existing_meta
                or not existing_provider
                or existing_err in {"REPLY_AI_INVALID_CONFIG", "INVALID_AI_PROVIDER"}
            )
            and not normalized_key
        ):
            raise ValueError(
                "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                "原回复专用 AI 元数据损坏，无法验证旧端点，禁止复用旧密钥，请重新填写 API Key 或删除后重建"
            )

        raw_provider = incoming.get("provider")
        target_provider = (
            str(raw_provider or existing_provider or "openai").strip().lower()
        )
        if target_provider not in VALID_AI_PROVIDERS:
            raise ValueError(
                f"不支持的回复 AI 提供商类型: {target_provider}，"
                f"仅支持 {', '.join(sorted(VALID_AI_PROVIDERS))}"
            )

        incoming_allow_private = incoming.get("allow_private_endpoints")
        if (
            incoming_allow_private is not None
            and type(incoming_allow_private) is not bool
        ):
            raise ValueError("reply_ai.allow_private_endpoints 必须为布尔值")
        effective_allow_private = (
            incoming_allow_private
            if incoming_allow_private is not None
            else bool(existing_meta.get("allow_private_endpoints", False))
        )

        target_cf_id: Optional[str] = None
        base_url: Optional[str] = None
        raw_model = incoming.get("model")
        if target_provider == "cloudflare":
            incoming_cf_id = incoming.get("cloudflare_account_id")
            if incoming_cf_id is not None:
                target_cf_id = str(incoming_cf_id).strip() or None
            elif existing_provider == "cloudflare":
                target_cf_id = existing_meta.get("cloudflare_account_id")
            if target_cf_id and not re.fullmatch(r"[a-fA-F0-9]{32}", target_cf_id):
                raise ValueError(
                    "回复专用 AI 的 Cloudflare Account ID 必须为 32 位十六进制字符串"
                )
            if enabled and not target_cf_id:
                raise ValueError(
                    "启用 Cloudflare 回复专用 AI 必须配置 32 位 Account ID"
                )
            if target_cf_id:
                base_url = (
                    f"https://api.cloudflare.com/client/v4/accounts/{target_cf_id}/ai"
                )
            model = (
                str(raw_model).strip() or None
                if raw_model is not None
                else (
                    existing_meta.get("model")
                    if existing_provider == "cloudflare"
                    else None
                )
            ) or DEFAULT_REPLY_CLOUDFLARE_MODEL
        else:
            raw_url = incoming.get("base_url")
            if raw_url is not None:
                base_url = str(raw_url).strip() or None
            elif existing_provider == target_provider:
                base_url = existing_meta.get("base_url")
            if (
                existing_provider != target_provider
                and base_url
                and "api.cloudflare.com" in base_url
            ):
                base_url = None
            model = (
                str(raw_model).strip() or None
                if raw_model is not None
                else existing_meta.get("model")
            )

        if base_url:
            validate_ai_endpoint_url(base_url, allow_private=effective_allow_private)

        # D1 守卫：无论 enabled 当前为 true 还是 false，切换 provider / 规范化端点 /
        # Cloudflare Account ID 时都必须重新提供明文 Key。
        if raw_existing_key and existing_provider:
            if existing_provider != target_provider and not normalized_key:
                raise ValueError(
                    f"切换回复专用 AI 提供商（{existing_provider} -> {target_provider}）"
                    "必须重新提供对应的 API Key/Token，禁止复用旧密钥"
                )
            old_eff = _effective_normalized_endpoint(
                existing_provider,
                existing_meta.get("base_url"),
                existing_meta.get("cloudflare_account_id"),
            )
            new_eff = _effective_normalized_endpoint(
                target_provider, base_url, target_cf_id
            )
            cf_changed = target_provider == "cloudflare" and (
                str(existing_meta.get("cloudflare_account_id") or "")
                != str(target_cf_id or "")
            )
            if (old_eff != new_eff or cf_changed) and not normalized_key:
                raise ValueError(
                    "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                    "修改回复专用 AI Base URL 或账户后必须重新填写 API Key，禁止将旧密钥发送到新端点"
                )

        encrypted_key: Optional[str] = None
        if normalized_key:
            try:
                encrypted_key = encrypt_secret(normalized_key)
            except Exception as exc:
                _logger.error("回复专用 AI API Key 加密失败，拒绝保存明文: %s", exc)
                raise ValueError(
                    "API Key 加密失败，请检查 APP_SECRET_KEY 配置"
                ) from exc
        elif raw_existing_key and is_encrypted_secret(raw_existing_key):
            encrypted_key = raw_existing_key
        elif enabled:
            raise ValueError("启用回复专用 AI 时 API Key 不能为空")

        entry: Dict[str, Any] = {
            "enabled": enabled,
            "provider": target_provider,
            "base_url": base_url,
            "model": model,
            "allow_private_endpoints": effective_allow_private,
        }
        if target_provider == "cloudflare" and target_cf_id:
            entry["cloudflare_account_id"] = target_cf_id
        if encrypted_key:
            entry["api_key"] = encrypted_key
        return entry

    def save_ai_config(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        fallback_providers: Optional[list[dict]] = None,
        provider: Optional[str] = None,
        cloudflare_account_id: Optional[str] = None,
        allow_private_endpoints: Optional[bool] = None,
        reply_ai: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        保存 AI 配置，API Key 使用 Fernet 加密存储。

        - 省略 ``reply_ai``（None）时完整保留磁盘原有 ``reply_ai`` 段。
        - 仅传入 ``reply_ai``（未传主 AI 字段）时允许纯 reply-only 保存（即便主 AI 仅来自环境变量）。
        """
        from tg_signer.ai_protocols import (
            VALID_AI_PROVIDERS,
            validate_ai_endpoint_url,
        )
        from tg_signer.ai_tools import (
            PRIMARY_AI_CONFIG_KEYS,
            normalize_ai_config_entry,
            update_ai_config_file,
        )

        if reply_ai is not None and not isinstance(reply_ai, dict):
            raise ValueError("reply_ai 必须为对象")

        has_primary_update = (reply_ai is None) or any(
            v is not None
            for v in (
                api_key,
                base_url,
                model,
                fallback_providers,
                provider,
                cloudflare_account_id,
                allow_private_endpoints,
            )
        )

        config_file = self._get_ai_config_file()

        def _updater(existing_raw: Dict[str, Any]) -> Dict[str, Any]:
            # 在跨进程文件锁内解析最新主配置快照，防止并发保存回写已轮换或已删除的 Key。
            existing: Dict[str, Any] = {}
            if any(k in existing_raw for k in PRIMARY_AI_CONFIG_KEYS):
                usable, meta, dec_failed, _err = normalize_ai_config_entry(
                    existing_raw, require_encrypted=False, strip_fallbacks=False
                )
                target = usable if usable is not None else meta
                if isinstance(target, dict):
                    existing = dict(target)
                    if dec_failed:
                        existing["api_key"] = None
                        existing["api_key_decrypt_failed"] = True

            if has_primary_update:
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
                next_base_url = base_url
                next_model = model
                if target_provider == "cloudflare":
                    if target_cf_id is not None:
                        target_cf_id = str(target_cf_id).strip()
                    if not target_cf_id:
                        target_cf_id = existing.get("cloudflare_account_id")
                    if target_cf_id and not re.fullmatch(
                        r"[a-fA-F0-9]{32}", target_cf_id
                    ):
                        raise ValueError(
                            "Cloudflare Account ID 必须为 32 位十六进制字符串"
                        )
                    if not target_cf_id:
                        raise ValueError("Cloudflare 提供商必须配置 32 位 Account ID")
                    next_base_url = f"https://api.cloudflare.com/client/v4/accounts/{target_cf_id}/ai"
                    if not next_model:
                        next_model = (
                            existing.get("model")
                            or "@cf/meta/llama-3.2-11b-vision-instruct"
                        )
                else:
                    if existing_provider != target_provider:
                        if not next_base_url or "api.cloudflare.com" in str(
                            next_base_url
                        ):
                            next_base_url = None

                if next_base_url:
                    validate_ai_endpoint_url(
                        str(next_base_url).strip(),
                        allow_private=effective_allow_private,
                    )
                for entry in fallback_providers or []:
                    entry_base = (
                        entry.get("base_url") if isinstance(entry, dict) else None
                    )
                    if entry_base and "****" not in str(entry_base):
                        validate_ai_endpoint_url(
                            str(entry_base).strip(),
                            allow_private=effective_allow_private,
                        )

                raw_api_key = (api_key or "").strip()
                normalized_api_key = (
                    ""
                    if self._is_masked_secret_placeholder(raw_api_key)
                    else raw_api_key
                )

                if (
                    existing
                    and existing.get("api_key")
                    and existing_provider != target_provider
                    and not normalized_api_key
                ):
                    raise ValueError(
                        f"切换 AI 提供商（{existing_provider} -> {target_provider}）必须重新提供对应的 API Key/Token，禁止复用旧密钥"
                    )

                if (
                    existing
                    and (
                        existing.get("api_key")
                        or existing.get("api_key_decrypt_failed")
                    )
                    and existing_provider == target_provider
                ):
                    old_eff = _effective_normalized_endpoint(
                        existing_provider,
                        existing.get("base_url"),
                        existing.get("cloudflare_account_id"),
                    )
                    new_eff = _effective_normalized_endpoint(
                        target_provider, next_base_url, target_cf_id
                    )
                    cf_changed = target_provider == "cloudflare" and (
                        str(existing.get("cloudflare_account_id") or "")
                        != str(target_cf_id or "")
                    )
                    if (old_eff != new_eff or cf_changed) and not normalized_api_key:
                        raise ValueError(
                            "AI_KEY_REQUIRED_ON_BASE_URL_CHANGE: "
                            "修改 AI Base URL 或账户后必须重新填写 API Key，禁止将旧密钥发送到新端点"
                        )

                final_api_key = normalized_api_key or (existing.get("api_key") or "")
                raw_disk_key = str(existing_raw.get("api_key") or "").strip()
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

                if not keep_ciphertext:
                    try:
                        from tg_signer.security import encrypt_secret

                        existing_raw["api_key"] = encrypt_secret(str(final_api_key))
                    except Exception as exc:
                        _logger.error("AI API Key 加密失败，拒绝保存明文: %s", exc)
                        raise ValueError(
                            "API Key 加密失败，请检查 APP_SECRET_KEY 配置"
                        ) from exc

                existing_raw["base_url"] = next_base_url if next_base_url else None
                existing_raw["model"] = next_model if next_model else None
                if fallback_providers is not None:
                    existing_raw["fallback_providers"] = (
                        self._encode_encrypted_fallbacks(
                            fallback_providers, existing_raw.get("fallback_providers")
                        )
                    )
            elif not any(k in existing_raw for k in PRIMARY_AI_CONFIG_KEYS):
                # 纯 reply-only 保存且磁盘无主配置：绝不写入空主配置字段
                pass

            if reply_ai is not None:
                old_reply_raw = (
                    existing_raw.get("reply_ai")
                    if isinstance(existing_raw.get("reply_ai"), dict)
                    else {}
                )
                existing_raw["reply_ai"] = self._build_reply_ai_disk_entry(
                    reply_ai, old_reply_raw
                )

            return existing_raw

        update_ai_config_file(config_file, _updater)
        return True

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

    def delete_ai_config(
        self, target: Literal["primary", "reply", "all"] = "primary"
    ) -> bool:
        """
        删除指定 AI 配置段，并同步失效文件缓存。

        - primary：仅删除顶层主 AI 字段，保留已配置的 reply_ai
        - reply：仅删除 reply_ai 段，保留主 AI
        - all：在锁内直接删除整个 .openai_config.json（支持清理已损坏文件）
        """
        from tg_signer.ai_tools import (
            PRIMARY_AI_CONFIG_KEYS,
            delete_ai_config_file_raw,
            update_ai_config_file,
        )

        config_file = self._get_ai_config_file()
        if not config_file.exists():
            return True
        if target == "all":
            try:
                delete_ai_config_file_raw(config_file)
                return True
            except OSError:
                _logger.warning("删除 AI 配置失败 target=%s", target, exc_info=True)
                return False
        try:

            def _updater(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                if target == "reply":
                    raw.pop("reply_ai", None)
                else:
                    for key in PRIMARY_AI_CONFIG_KEYS:
                        raw.pop(key, None)
                return raw or None

            update_ai_config_file(config_file, _updater)
            return True
        except OSError:
            _logger.warning("删除 AI 配置失败 target=%s", target, exc_info=True)
            return False

    async def _test_reply_ai_connection(self) -> Dict:
        """单节点纯文本探测当前生效的回复 AI（严禁发图片或使用备用节点）。"""
        import time

        from tg_signer.ai_failover import (
            AIProviderManager,
            AIProviderResponseError,
            ProviderConfig,
        )
        from tg_signer.ai_protocols import sanitize_ai_error, validate_ai_endpoint_url
        from tg_signer.ai_tools import (
            DEFAULT_MODEL,
            AITools,
            OpenAIConfigManager,
            is_cloudflare_vision,
            is_token_param_rejection_error,
            prefers_max_completion_tokens,
            resolve_ai_endpoint,
        )
        from tg_signer.security import is_encrypted_secret

        started_at = time.monotonic()

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started_at) * 1000))

        resolved = OpenAIConfigManager(self.workdir).resolve_reply_config()
        cfg = resolved.config
        if not cfg:
            error_messages = {
                "AI_KEY_DECRYPT_FAILED": (
                    "回复专用 AI 密钥解密失败，请检查 APP_SECRET_KEY 后重新保存"
                    if resolved.enabled
                    else "AI 密钥解密失败，请检查 APP_SECRET_KEY 后重新保存"
                ),
                "AI_CONFIG_CORRUPTED": "AI 配置文件已损坏，无法读取回复 AI 配置",
                "REPLY_AI_INVALID_CONFIG": "回复专用 AI 配置无效或不完整，请检查后重新保存",
            }
            msg = error_messages.get(resolved.error_code or "", "未配置可用的回复 AI")
            return {
                "success": False,
                "message": msg,
                "latency_ms": _elapsed_ms(),
                "error_summary": resolved.error_code or msg,
            }

        api_key = str(cfg.get("api_key") or "").strip()
        all_secrets = [api_key]

        def _sanitize_res(res: Dict[str, Any]) -> Dict[str, Any]:
            return {
                k: (
                    sanitize_ai_error(v, secrets=all_secrets, max_length=600)
                    if isinstance(v, str)
                    else v
                )
                for k, v in res.items()
            }

        if not api_key or is_encrypted_secret(api_key):
            return _sanitize_res(
                {
                    "success": False,
                    "message": "回复 AI API Key 不可用，请重新填写并保存",
                    "latency_ms": _elapsed_ms(),
                    "error_summary": "API Key 不可用",
                }
            )

        provider, model, base_url = resolve_ai_endpoint(cfg)
        model = model or DEFAULT_MODEL
        allow_private = bool(cfg.get("allow_private_endpoints", False))

        try:
            if base_url:
                validate_ai_endpoint_url(base_url, allow_private=allow_private)
            if is_cloudflare_vision(model=model, base_url=base_url, provider=provider):
                ai_tools = AITools(
                    {
                        **cfg,
                        "provider": "cloudflare",
                        "base_url": base_url,
                        "model": model,
                        "allow_private_endpoints": allow_private,
                        "fallback_providers": [],
                    }
                )
                request_url = validate_ai_endpoint_url(
                    ai_tools._cloudflare_run_url(model), allow_private=allow_private
                )
                answer = await ai_tools._cloudflare_vision_query(
                    None,
                    "Say test ok in 2 words",
                    model=model,
                    max_tokens=64,
                    request_url=request_url,
                )
                if not answer or not answer.strip():
                    return _sanitize_res(
                        {
                            "success": False,
                            "message": "连接失败: Cloudflare 响应为空",
                            "model_used": model,
                            "latency_ms": _elapsed_ms(),
                            "error_summary": "Cloudflare 响应为空",
                        }
                    )
                return _sanitize_res(
                    {
                        "success": True,
                        "message": f"连接成功！模型响应: {answer.strip()}",
                        "model_used": model,
                        "latency_ms": _elapsed_ms(),
                        "error_summary": None,
                    }
                )

            manager = AIProviderManager(total_deadline=20.0)
            provider_cfg = ProviderConfig(
                id="test-reply",
                base_url=str(base_url or ""),
                api_key=api_key,
                model=model,
                timeout=18.0,
                provider_type=provider,
                allow_private=allow_private,
            )
            token_key = (
                "max_completion_tokens"
                if prefers_max_completion_tokens(model)
                else "max_tokens"
            )
            test_tokens = 64 if token_key == "max_completion_tokens" else 16
            payload: Dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": "Say 'test ok' in 2 words"}],
                token_key: test_tokens,
            }
            try:
                result = await manager._call_single_provider(
                    provider_cfg, payload, 18.0
                )
            except AIProviderResponseError as exc:
                token_reject = is_token_param_rejection_error(exc)
                if not token_reject:
                    raise
                alt_key = (
                    "max_completion_tokens"
                    if token_reject == "max_tokens"
                    else "max_tokens"
                )
                payload.pop(token_reject, None)
                payload[alt_key] = 64 if alt_key == "max_completion_tokens" else 16
                result = await manager._call_single_provider(
                    provider_cfg, payload, 18.0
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
        except Exception as exc:
            safe_msg = sanitize_ai_error(exc, secrets=all_secrets)
            return _sanitize_res(
                {
                    "success": False,
                    "message": f"连接失败: {safe_msg}",
                    "model_used": model,
                    "latency_ms": _elapsed_ms(),
                    "error_summary": safe_msg,
                }
            )

    async def test_ai_connection(
        self, target: Literal["primary", "reply"] = "primary"
    ) -> Dict:
        """
        测试 AI 连接。

        target="primary" 保持原有主/视觉 AI 探测逻辑；
        target="reply" 探测当前生效的回复 AI（单节点纯文本，不发图片）。
        """
        if target == "reply":
            return await self._test_reply_ai_connection()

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
