"""检查签到任务配置的群聊活跃提醒。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from backend.services.notification_channels import (
    NOTIFY_CHANNELS,
    normalize_channel_ids,
    resolve_channel_webhook,
)
from backend.services.push_notifications import (
    dispatch_matrix_notification,
    is_in_quiet_hours,
)
from backend.services.sign_task_config_inspect import iter_group_reply_actions
from backend.utils.tg_session import get_account_storage_id
from backend.utils.time import utc_now
from tg_signer.config import AiGroupReplyAction
from tg_signer.core.ai_group_reply import edit_group_reply_state, read_group_reply_state

logger = logging.getLogger(__name__)


def _reminder_days(chat: dict[str, Any]) -> int | None:
    thresholds = []
    for item in iter_group_reply_actions(chat):
        if isinstance(item, AiGroupReplyAction):
            days = item.remind_after_days
        elif isinstance(item, dict):
            days = item.get("remind_after_days")
            for source in (item.get("config"), item.get("params")):
                if isinstance(source, dict):
                    days = source.get("remind_after_days", days)
            try:
                days = AiGroupReplyAction(remind_after_days=days).remind_after_days
            except ValueError:
                continue
        else:
            continue
        if days is not None:
            thresholds.append(days)
    return min(thresholds, default=None)


def _reserve_reminder(
    workdir: Path,
    account: str,
    chat_id: int,
    task_name: str,
    last_success_at: str,
    now: datetime,
) -> bool:
    with edit_group_reply_state(workdir, account, chat_id) as state:
        if state["last_success_at"] != last_success_at or (
            state["reminders"].get(task_name, {}).get("last_success_at")
            == last_success_at
        ):
            return False
        state["reminders"][task_name] = {
            "last_success_at": last_success_at,
            "reminded_at": now.isoformat(),
        }
        return True


def _finish_reminder(
    workdir: Path,
    account: str,
    chat_id: int,
    task_name: str,
    last_success_at: str,
    now: datetime,
    delivered: bool,
) -> None:
    with edit_group_reply_state(workdir, account, chat_id) as state:
        reservation = {
            "last_success_at": last_success_at,
            "reminded_at": now.isoformat(),
        }
        if state["reminders"].get(task_name) == reservation and (
            not delivered or state["last_success_at"] != last_success_at
        ):
            del state["reminders"][task_name]


async def check_ai_group_reply_reminders(
    workdir: Path,
    tasks: Iterable[dict[str, Any]],
    settings: dict[str, Any],
    *,
    now: datetime | None = None,
) -> None:
    """按账号、任务和群记录已提醒的成功发言周期。"""
    now = now or utc_now()
    if is_in_quiet_hours(settings, now):
        return
    available_channels = {
        channel_id
        for channel_id in NOTIFY_CHANNELS
        if resolve_channel_webhook(settings, channel_id)
    }
    if not available_channels:
        return

    for task in tasks:
        account = task.get("account_name")
        task_name = task.get("name")
        chats = task.get("chats")
        if (
            not account
            or account == "*"
            or not task_name
            or not task.get("enabled", True)
            or not isinstance(chats, list)
        ):
            continue
        channel_ids = normalize_channel_ids(task.get("notify_channel_ids")) or None
        if channel_ids and available_channels.isdisjoint(channel_ids):
            continue

        for chat in chats:
            if not isinstance(chat, dict):
                continue
            try:
                days = _reminder_days(chat)
                if days is None or chat.get("message_thread_id") is not None:
                    continue
                chat_id = int(chat["chat_id"])
                storage_id = get_account_storage_id(account)
                state = await asyncio.to_thread(
                    read_group_reply_state, workdir, storage_id, chat_id
                )
                last_success_at = state["last_success_at"]
                if not last_success_at:
                    continue
                if (
                    state["reminders"].get(task_name, {}).get("last_success_at")
                    == last_success_at
                ):
                    continue
                last_success = datetime.fromisoformat(
                    last_success_at.replace("Z", "+00:00")
                )
                if now - last_success < timedelta(days=days):
                    continue
                reserved = await asyncio.to_thread(
                    _reserve_reminder,
                    workdir,
                    storage_id,
                    chat_id,
                    task_name,
                    last_success_at,
                    now,
                )
                if not reserved:
                    continue
                try:
                    delivered = await dispatch_matrix_notification(
                        settings,
                        title="⏰ 群聊活跃提醒",
                        fields=[
                            ("账号", account),
                            ("任务", task_name),
                            ("群", str(chat_id)),
                            ("上次成功发言 (UTC)", last_success_at),
                            ("提示", f"距上次成功发言已满 {days} 天，请手动参与群聊。"),
                        ],
                        channel_ids=channel_ids,
                    )
                except Exception:
                    await asyncio.to_thread(
                        _finish_reminder,
                        workdir,
                        storage_id,
                        chat_id,
                        task_name,
                        last_success_at,
                        now,
                        False,
                    )
                    raise
                await asyncio.to_thread(
                    _finish_reminder,
                    workdir,
                    storage_id,
                    chat_id,
                    task_name,
                    last_success_at,
                    now,
                    bool(delivered),
                )
            except Exception as exc:
                logger.warning("群聊活跃提醒检查失败 (%s)", type(exc).__name__)
