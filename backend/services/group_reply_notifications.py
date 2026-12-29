"""投递 AI 群聊回复的待确认通知，静默期间保留待发记录。"""

import asyncio
import logging
from pathlib import Path

from filelock import FileLock, Timeout

from backend.services.config import get_config_service
from backend.services.push_notifications import (
    dispatch_matrix_notification,
    is_in_quiet_hours,
)
from tg_signer.core.ai_group_reply import (
    finish_pending_reply_notification,
    read_group_reply_state,
)

logger = logging.getLogger(__name__)


def _queued_groups(workdir: Path):
    import json

    for path in (workdir / "ai_group_reply").glob("*/*.json"):
        try:
            with path.open(encoding="utf-8") as stream:
                state = json.load(stream)
            if state.get("reply_notifications"):
                yield state["account"], state["chat_id"]
        except (OSError, ValueError, AttributeError, KeyError) as exc:
            logger.warning("无法读取群聊待发通知状态：%s", type(exc).__name__)


async def deliver_group_reply_notifications(
    workdir: Path, account: str, chat_id: int, *, settings: dict | None = None
) -> None:
    from tg_signer.core.ai_group_reply import _state_path

    if settings is None:
        settings = await asyncio.to_thread(get_config_service().get_global_settings)
    if is_in_quiet_hours(settings):
        return

    path = _state_path(workdir, account, chat_id)
    lock = FileLock(f"{path}.notification.lock", timeout=0, mode=0o600)
    try:
        with lock:
            state = await asyncio.to_thread(
                read_group_reply_state, workdir, account, chat_id
            )
            for notice_id, notice in state.get("reply_notifications", {}).items():
                delivered = await dispatch_matrix_notification(
                    settings,
                    title="AI 群聊回复未确认发送",
                    fields=[
                        ("账号", notice["account"]),
                        ("任务", notice["task"]),
                        ("群", str(chat_id)),
                        ("原因", notice["reason"]),
                    ],
                    channel_ids=notice["channels"],
                )
                if delivered:
                    await asyncio.to_thread(
                        finish_pending_reply_notification,
                        workdir,
                        account,
                        chat_id,
                        notice_id,
                    )
    except Timeout:
        # 同一群的任务和后台补发可能同时触发，以持锁方为准。
        return


async def flush_group_reply_notifications(workdir: Path) -> None:
    settings = await asyncio.to_thread(get_config_service().get_global_settings)
    if is_in_quiet_hours(settings):
        return
    groups = await asyncio.to_thread(lambda: list(_queued_groups(workdir)))
    for account, chat_id in groups:
        try:
            await deliver_group_reply_notifications(
                workdir, account, chat_id, settings=settings
            )
        except Exception as exc:
            logger.warning("群聊待确认通知补发失败：%s", type(exc).__name__)
