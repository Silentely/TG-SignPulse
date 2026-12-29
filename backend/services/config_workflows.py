"""Configuration use cases that coordinate persistence and runtime components."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

from backend.core.config import get_settings
from backend.services import sync_helpers
from backend.services.config import get_config_service
from backend.services.config_mixins import fallback_provider_id
from backend.utils.storage import is_writable_dir

logger = logging.getLogger("backend.config_api")

_SCHEDULER_SETTINGS = frozenset(
    {"timezone", "auto_backup_enabled", "auto_backup_interval_hours"}
)
_SECRET_SETTINGS = (
    "webdav_password",
    "telegram_bot_token",
    "global_proxy",
    "wecom_webhook_url",
    "feishu_webhook_url",
    "dingtalk_webhook_url",
    "discord_webhook_url",
    "server_chan_send_key",
    "bark_url",
    "custom_url",
    "apprise_urls",
)
_IMPORT_COUNTS = {
    "signs_imported": "sign tasks imported",
    "signs_skipped": "sign tasks skipped",
    "monitors_imported": "monitor tasks imported",
    "monitors_skipped": "monitor tasks skipped",
    "settings_imported": "settings imported",
    "settings_skipped": "settings skipped",
}


class ConfigDirectoryNotWritableError(Exception):
    """The destination directory is unavailable for configuration writes."""


def _invalidate_sign_task_cache() -> None:
    try:
        from backend.services.sign_tasks import get_sign_task_service

        get_sign_task_service().invalidate_tasks_cache()
    except Exception as exc:
        logger.debug("清除签到任务缓存失败: %s", exc)


def import_sign_task(
    config_json: str, task_name: Optional[str], account_name: Optional[str]
) -> str:
    service = get_config_service()
    if not is_writable_dir(service.signs_dir):
        logger.warning("数据目录不可写: %s", service.signs_dir)
        raise ConfigDirectoryNotWritableError
    if not config_json or not config_json.strip():
        raise ValueError("CONFIG_JSON_EMPTY")
    imported_name = service.import_named_sign_task(
        config_json, task_name, account_name, _invalidate_cache=False
    )
    if imported_name is None:
        raise ValueError("TASK_CONFIG_INVALID")
    _invalidate_sign_task_cache()
    return imported_name


async def sync_after_sign_import() -> None:
    await sync_helpers.sync_jobs_and_restart_monitors(context="导入")


async def import_all_configs(config_json: str, overwrite: bool) -> dict[str, Any]:
    from backend.scheduler import sync_jobs

    result = get_config_service().import_all_configs(
        config_json, overwrite, _invalidate_cache=False
    )
    _invalidate_sign_task_cache()
    await sync_jobs()
    await sync_helpers.restart_keyword_monitors(context="导入")

    counts = {key: int(result.get(key, 0)) for key in _IMPORT_COUNTS}
    lines = [
        f"{label}: {counts[key]}"
        for key, label in _IMPORT_COUNTS.items()
        if counts[key] > 0
    ]
    errors = [str(item) for item in result.get("errors", [])]
    warnings = [str(item) for item in result.get("warnings", [])]
    if warnings:
        lines.append(f"warnings: {len(warnings)}")
    if not errors:
        lines.append("scheduler synced")

    return {
        **counts,
        "errors": errors,
        "warnings": warnings,
        "message": "; ".join(lines) or "No config imported",
    }


async def delete_sign_config(task_name: str, account_name: Optional[str]) -> bool:
    from backend.scheduler import sync_jobs

    if not get_config_service().delete_sign_config(
        task_name, account_name=account_name, _invalidate_cache=False
    ):
        return False
    _invalidate_sign_task_cache()
    await sync_jobs()
    return True


def read_redacted_global_settings() -> dict[str, Any]:
    settings = dict(get_config_service().get_global_settings())
    settings.setdefault("timezone", get_settings().timezone)
    for field in _SECRET_SETTINGS:
        value = settings.get(field)
        settings[f"{field}_set"] = value is not None and bool(str(value).strip())
        settings[field] = None
    return settings


def save_global_settings(settings: dict[str, Any]) -> bool:
    if not get_config_service().save_global_settings(settings):
        return False
    if _SCHEDULER_SETTINGS.intersection(settings):
        asyncio.ensure_future(_sync_scheduler_after_settings_change())
    return True


async def _sync_scheduler_after_settings_change() -> None:
    from backend.scheduler import sync_jobs

    try:
        await sync_jobs()
    except Exception as exc:
        logger.warning("设置变更调度同步失败: %s", exc)


def _mask_secret_key(key: str | None) -> str | None:
    if not key:
        return None
    if len(key) <= 8:
        return "****"
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _mask_cf_account_id(cf_id: str | None) -> str | None:
    if not cf_id:
        return None
    cfs = str(cf_id).strip()
    return cfs[:4] + "*" * (len(cfs) - 8) + cfs[-4:] if len(cfs) > 8 else "****"


_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|key|token|access[_-]?token|secret)=)([^&#]*)",
    re.IGNORECASE,
)


def _mask_ai_url(
    url: Optional[str],
    cf_id: Optional[str] = None,
    masked_cf_id: Optional[str] = None,
) -> Optional[str]:
    if not url:
        return url
    masked_url = re.sub(
        r"(https?://)([^/@\s]+@)",
        r"\1****@",
        str(url),
    )
    masked_url = _SENSITIVE_QUERY_RE.sub(r"\1****", masked_url)
    masked_url = re.sub(
        r"/accounts/([a-fA-F0-9]{32})(/|$)",
        lambda m: f"/accounts/{m.group(1)[:4]}****{m.group(1)[-4:]}{m.group(2)}",
        masked_url,
    )
    if cf_id and masked_cf_id:
        masked_url = masked_url.replace(str(cf_id), masked_cf_id)
    return masked_url


def read_redacted_ai_config() -> dict[str, Any]:
    from tg_signer.ai_tools import (
        OpenAIConfigManager,
        ai_endpoint_fingerprint,
        resolve_ai_endpoint,
    )

    service = get_config_service()
    env_config = OpenAIConfigManager.load_env_config()
    if env_config is not None:
        config = dict(env_config)
        primary_source = "env"
    else:
        config = service.get_ai_config()
        primary_source = "file" if config else "none"

    disk_reply = service.get_reply_ai_config()
    if disk_reply is None:
        reply_ai_summary: dict[str, Any] = {
            "enabled": False,
            "has_config": False,
            "endpoint_fingerprint": "",
            "provider": "openai",
            "base_url": None,
            "model": None,
            "api_key_masked": None,
            "api_key_decrypt_failed": False,
            "cloudflare_account_id_masked": None,
            "allow_private_endpoints": False,
            "error_code": None,
        }
    else:
        r_enabled = bool(disk_reply.get("enabled"))
        r_err = disk_reply.get("error_code")
        r_decrypt_failed = bool(disk_reply.get("api_key_decrypt_failed"))
        r_has_usable = bool(
            disk_reply.get("api_key") and not r_decrypt_failed and not r_err
        )
        r_cf_id = disk_reply.get("cloudflare_account_id")
        r_masked_cf = _mask_cf_account_id(r_cf_id)
        r_provider, r_model, r_base_url = resolve_ai_endpoint(disk_reply)
        reply_ai_summary = {
            "enabled": r_enabled,
            "has_config": r_has_usable,
            "endpoint_fingerprint": (
                ai_endpoint_fingerprint(disk_reply) if r_has_usable else ""
            ),
            "provider": r_provider,
            "base_url": _mask_ai_url(r_base_url, r_cf_id, r_masked_cf),
            "model": r_model if disk_reply.get("model") else None,
            "api_key_masked": _mask_secret_key(disk_reply.get("api_key")),
            "api_key_decrypt_failed": r_decrypt_failed,
            "cloudflare_account_id_masked": r_masked_cf,
            "allow_private_endpoints": bool(
                disk_reply.get("allow_private_endpoints", False)
            ),
            "error_code": r_err,
        }

    resolved_reply = OpenAIConfigManager(service.workdir).resolve_reply_config(
        primary_override=config
    )
    eff_usable = bool(
        resolved_reply.config and not resolved_reply.api_key_decrypt_failed
    )
    eff_src = resolved_reply.config if eff_usable else resolved_reply.raw_config
    if eff_src:
        e_cf_id = eff_src.get("cloudflare_account_id")
        e_masked_cf = _mask_cf_account_id(e_cf_id)
        e_provider, e_model, e_base_url = resolve_ai_endpoint(eff_src)
        effective_reply_summary: dict[str, Any] = {
            "source": resolved_reply.source,
            "has_config": eff_usable,
            "endpoint_fingerprint": (
                ai_endpoint_fingerprint(resolved_reply.config) if eff_usable else ""
            ),
            "provider": e_provider,
            "base_url": _mask_ai_url(e_base_url, e_cf_id, e_masked_cf),
            "model": e_model,
            "api_key_decrypt_failed": resolved_reply.api_key_decrypt_failed,
            "error_code": resolved_reply.error_code,
        }
    else:
        effective_reply_summary = {
            "source": resolved_reply.source,
            "has_config": False,
            "endpoint_fingerprint": "",
            "provider": None,
            "base_url": None,
            "model": None,
            "api_key_decrypt_failed": resolved_reply.api_key_decrypt_failed,
            "error_code": resolved_reply.error_code,
        }

    if not config:
        return {
            "has_config": False,
            "primary_source": "none",
            "endpoint_fingerprint": ai_endpoint_fingerprint({}),
            "reply_ai": reply_ai_summary,
            "effective_reply_ai": effective_reply_summary,
        }

    provider, model, base_url = resolve_ai_endpoint(config)
    cf_id = config.get("cloudflare_account_id")
    masked_cf_id = _mask_cf_account_id(cf_id)

    fallbacks = []
    for entry in config.get("fallback_providers") or []:
        key = str(entry.get("api_key") or "").strip()
        fb_item: dict[str, Any] = {
            "id": entry.get("id")
            or fallback_provider_id(entry.get("base_url"), entry.get("model")),
            "base_url": _mask_ai_url(entry.get("base_url"), cf_id, masked_cf_id),
            "model": entry.get("model"),
            "api_key_masked": _mask_secret_key(key),
        }
        if entry.get("provider"):
            fb_item["provider"] = str(entry.get("provider")).strip().lower()
        fallbacks.append(fb_item)

    return {
        "has_config": True,
        "primary_source": primary_source,
        "endpoint_fingerprint": ai_endpoint_fingerprint(config),
        "base_url": _mask_ai_url(base_url, cf_id, masked_cf_id),
        "model": model,
        "api_key_masked": _mask_secret_key(config.get("api_key")),
        "api_key_decrypt_failed": bool(config.get("api_key_decrypt_failed")),
        "fallback_providers": fallbacks,
        "provider": provider,
        "cloudflare_account_id_masked": masked_cf_id,
        "allow_private_endpoints": bool(config.get("allow_private_endpoints", False)),
        "reply_ai": reply_ai_summary,
        "effective_reply_ai": effective_reply_summary,
    }


async def send_bot_test_notification(message: Optional[str]) -> tuple[bool, str]:
    cfg = get_config_service().get_global_settings()
    bot_token = (cfg.get("telegram_bot_token") or "").strip()
    chat_id = (cfg.get("telegram_bot_chat_id") or "").strip()
    if not bot_token or not chat_id:
        return False, "未配置 Bot Token 或 Chat ID"
    text = (message or "").strip() or "TG-SignPulse 通知测试：连接正常"
    try:
        from backend.services.push_notifications import send_telegram_bot_message

        thread_id = cfg.get("telegram_bot_message_thread_id")
        try:
            thread_id = int(thread_id) if thread_id not in (None, "") else None
        except (TypeError, ValueError):
            thread_id = None
        await send_telegram_bot_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=text[:3900],
            message_thread_id=thread_id,
        )
        return True, "测试消息已发送"
    except Exception as exc:
        # 仅返回异常类型，避免正文带出令牌或内部网络信息。
        return False, f"发送失败: {type(exc).__name__}"


def read_redacted_telegram_config() -> dict[str, Any]:
    from backend.services.telegram.credentials import mask_api_hash

    service = get_config_service()
    config = service.get_telegram_config()
    raw_hash = config.get("api_hash")
    return {
        "api_id": config.get("api_id", "") or "",
        "api_hash": mask_api_hash(raw_hash) or "",
        "has_api_hash": bool(raw_hash),
        "is_custom": bool(config.get("is_custom", False)),
        "default_api_id": service.DEFAULT_TG_API_ID,
        "default_api_hash": mask_api_hash(service.DEFAULT_TG_API_HASH) or "",
    }


def save_telegram_config(api_id: str, api_hash: Optional[str]) -> bool:
    from backend.services.telegram.credentials import (
        ApiCredentialsPairRequired,
        ApiCredentialsUnavailable,
        parse_credential_pair,
    )

    service = get_config_service()
    raw_hash = str(api_hash or "").strip()
    if not raw_hash or raw_hash.upper() == "KEEP" or "****" in raw_hash:
        existing = service.get_telegram_config()
        if not (existing.get("is_custom") and existing.get("configured_api_hash")):
            raise ApiCredentialsPairRequired("API_CREDENTIALS_PAIR_REQUIRED")
        raw_hash = str(existing["configured_api_hash"])

    pair = parse_credential_pair(api_id, raw_hash, source="panel")
    if pair is None:
        raise ApiCredentialsUnavailable("API_CREDENTIALS_REQUIRED")
    return service.save_telegram_config(api_id=str(pair.api_id), api_hash=pair.api_hash)
