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


def read_redacted_ai_config() -> dict[str, Any]:
    from tg_signer.ai_tools import (
        OpenAIConfigManager,
        ai_endpoint_fingerprint,
        resolve_ai_endpoint,
    )

    config = OpenAIConfigManager.load_env_config()
    if config is None:
        config = get_config_service().get_ai_config()
    if not config:
        return {
            "has_config": False,
            "endpoint_fingerprint": ai_endpoint_fingerprint({}),
        }

    provider, model, base_url = resolve_ai_endpoint(config)

    def mask_key(key: str | None) -> str | None:
        if not key:
            return None
        if len(key) <= 8:
            return "****"
        return key[:4] + "*" * (len(key) - 8) + key[-4:]

    cf_id = config.get("cloudflare_account_id")
    masked_cf_id = None
    if cf_id:
        cfs = str(cf_id).strip()
        masked_cf_id = (
            cfs[:4] + "*" * (len(cfs) - 8) + cfs[-4:] if len(cfs) > 8 else "****"
        )

    def mask_url_account(url: Optional[str]) -> Optional[str]:
        if not url:
            return url
        masked_url = re.sub(
            r"/accounts/([a-fA-F0-9]{32})(/|$)",
            lambda m: f"/accounts/{m.group(1)[:4]}****{m.group(1)[-4:]}{m.group(2)}",
            str(url),
        )
        if cf_id and masked_cf_id:
            masked_url = masked_url.replace(str(cf_id), masked_cf_id)
        return masked_url

    fallbacks = []
    for entry in config.get("fallback_providers") or []:
        key = str(entry.get("api_key") or "").strip()
        fb_item: dict[str, Any] = {
            "id": entry.get("id")
            or fallback_provider_id(entry.get("base_url"), entry.get("model")),
            "base_url": mask_url_account(entry.get("base_url")),
            "model": entry.get("model"),
            "api_key_masked": mask_key(key),
        }
        if entry.get("provider"):
            fb_item["provider"] = str(entry.get("provider")).strip().lower()
        fallbacks.append(fb_item)

    return {
        "has_config": True,
        "endpoint_fingerprint": ai_endpoint_fingerprint(config),
        "base_url": mask_url_account(base_url),
        "model": model,
        "api_key_masked": mask_key(config.get("api_key")),
        "api_key_decrypt_failed": bool(config.get("api_key_decrypt_failed")),
        "fallback_providers": fallbacks,
        "provider": provider,
        "cloudflare_account_id_masked": masked_cf_id,
        "allow_private_endpoints": bool(config.get("allow_private_endpoints", False)),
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
