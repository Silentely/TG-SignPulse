"""Account profile changes and their Telegram, scheduler and monitor effects."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from backend.services.account_lifecycle import assert_account_idle

if TYPE_CHECKING:
    from backend.services.telegram import TelegramService

logger = logging.getLogger(__name__)


class AccountProfileNotFound(LookupError):
    """The requested account has no stored profile."""


class AccountProfileBusy(RuntimeError):
    """Active account work prevents changes to connection settings."""


def find_account_by_name(
    accounts: Sequence[dict[str, Any]], account_name: str
) -> dict[str, Any] | None:
    """Find the account by its case-insensitive name."""
    want = str(account_name or "").strip().lower()
    if not want:
        return None
    for account in accounts:
        if (
            isinstance(account, dict)
            and str(account.get("name") or "").strip().lower() == want
        ):
            return account
    return None


def resolve_account_rename_target(
    current_name: str, new_account_name: str | None
) -> tuple[str, bool]:
    """Resolve the change target and whether the stored name differs."""
    actual = str(current_name or "").strip()
    target = (
        new_account_name.strip()
        if isinstance(new_account_name, str) and new_account_name.strip()
        else actual
    )
    return target, target != actual


def resolve_profile_account_name(telegram: TelegramService, account_name: str) -> str:
    """Use the stored spelling so profile and session writes address one account."""
    current = find_account_by_name(
        telegram.list_accounts(force_refresh=True), account_name
    )
    if not current:
        raise AccountProfileNotFound(f"Account {account_name} not found")
    return str(current.get("name") or account_name).strip()


async def update_account_profile(
    telegram: TelegramService,
    actual_name: str,
    *,
    new_account_name: str | None = None,
    remark: str | None = None,
    proxy: str | None = None,
    tags: list[str] | None = None,
    device_family: str | None = None,
    device_profile: Mapping[str, Any] | None = None,
    api_id: int | str | None = None,
    api_hash: str | None = None,
    fields_set: Collection[str] = (),
) -> dict[str, Any]:
    """Update the account and refresh its scheduler and monitor consumers."""
    from backend.services.sign_tasks import get_sign_task_service
    from backend.services.telegram.credentials import apply_account_credential_update
    from backend.services.telegram.device_profiles import (
        get_random_profile,
        validate_device_profile,
    )
    from backend.utils.tg_session import set_account_profile
    from tg_signer.core import close_client_by_name, is_account_client_active

    credentials_touched = bool({"api_id", "api_hash"}.intersection(fields_set))
    if credentials_touched or device_family is not None or device_profile is not None:
        if is_account_client_active(
            actual_name, getattr(telegram, "session_dir", None)
        ):
            raise AccountProfileBusy("ACCOUNT_BUSY")
    if credentials_touched:
        try:
            assert_account_idle(get_sign_task_service(), actual_name)
        except ValueError as exc:
            raise AccountProfileBusy("ACCOUNT_BUSY") from exc

    profile_to_save = None
    if device_profile is not None:
        profile = dict(device_profile)
        if device_family is not None:
            profile["device_family"] = device_family
        profile_to_save = validate_device_profile(profile)
        device_family = profile_to_save.get("device_family") or device_family
    elif device_family is not None:
        profile_to_save = get_random_profile(device_family)

    if credentials_touched:
        apply_account_credential_update(
            actual_name, api_id=api_id, api_hash=api_hash, fields_set=set(fields_set)
        )
        # Both file and in-memory clients may still hold the previous credentials.
        try:
            await close_client_by_name(actual_name, workdir=telegram.session_dir)
        except Exception as exc:
            logger.warning("账号凭据更新后关闭旧客户端失败 %s: %s", actual_name, exc)

    target_name, renamed = resolve_account_rename_target(actual_name, new_account_name)
    if renamed:
        target_name = await telegram.rename_account(actual_name, target_name)

    set_account_profile(
        target_name,
        remark=remark,
        proxy=proxy,
        tags=tags,
        device_family=device_family,
        device_profile=profile_to_save,
    )

    if renamed:
        from backend.scheduler import sync_jobs

        try:
            await sync_jobs()
        except Exception as exc:
            logger.warning("账号改名后同步调度任务失败: %s", exc)

    try:
        from backend.services.keyword_monitor import get_keyword_monitor_service

        await get_keyword_monitor_service().restart_from_tasks()
    except Exception as exc:
        logger.warning("账号更新后重启关键词监控失败: %s", exc)

    updated = find_account_by_name(
        telegram.list_accounts(force_refresh=True), target_name
    )
    if not updated:
        raise ValueError("账号信息更新后未找到对应账号")
    return updated
