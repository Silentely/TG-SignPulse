"""
后端签到执行适配层：日志 Handler 与非交互 UserSigner。
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Callable, List, Optional, Tuple

from backend.utils.atomic_io import read_json_safe
from backend.utils.task_logs import normalize_log_line
from tg_signer.core import UserSigner

_logger = logging.getLogger("backend.sign_task_backend")

current_run_context: contextvars.ContextVar[Optional[Tuple[str, str, str]]] = (
    contextvars.ContextVar("current_run_context", default=None)
)


class TaskLogHandler(logging.Handler):
    """将日志实时写入内存列表，供 WebSocket / 轮询读取。

    传入 sink 时改为单一路径回调（由 SignTaskService._append_active_log 统一
    落库并发布到 TaskLogBroadcaster），避免执行日志绕过广播器只进本地列表。
    """

    def __init__(
        self,
        log_list: List[str],
        max_lines: int = 2000,
        sink: Optional[Callable[[str], None]] = None,
        target_run_key: Optional[Tuple[str, str, str]] = None,
    ):
        super().__init__()
        self.log_list = log_list
        self.max_lines = max_lines
        self._sink = sink
        self.target_run_key = target_run_key

    def emit(self, record):
        try:
            run_key = getattr(record, "run_key", None) or current_run_context.get()
            if run_key is None and self.target_run_key:
                # 等价兜底键：检查 record 中是否显式附加了任务/账号标识
                rec_task_key = getattr(record, "task_key", None)
                rec_acc = getattr(record, "account_name", None)
                rec_task = getattr(record, "task_name", None)
                rec_run_id = getattr(record, "run_id", None)
                if rec_task_key == (self.target_run_key[0], self.target_run_key[1]):
                    if not rec_run_id or rec_run_id == self.target_run_key[2]:
                        run_key = self.target_run_key
                elif (
                    rec_acc == self.target_run_key[0]
                    and rec_task == self.target_run_key[1]
                ):
                    if not rec_run_id or rec_run_id == self.target_run_key[2]:
                        run_key = self.target_run_key

            if self.target_run_key is not None:
                if run_key is None or run_key != self.target_run_key:
                    return

            msg = normalize_log_line(self.format(record)) or record.getMessage()
            if self._sink is not None:
                # 统一发布入口：落库 + 广播，裁剪由 _append_active_log 负责
                self._sink(msg)
                return
            self.log_list.append(msg)
            # 批量删除头部，避免每行日志 O(n) 的 pop(0)
            overflow = len(self.log_list) - self.max_lines
            if overflow > 0:
                del self.log_list[:overflow]
        except Exception:
            self.handleError(record)


class BackendUserSigner(UserSigner):
    """
    后端专用 UserSigner：适配 signs_dir/account/task 目录结构，禁止交互式输入。
    """

    use_task_config_snapshot = False

    async def _queue_group_reply_unknown_notification(
        self, chat_id: int, reason: str, snapshot: dict | None
    ) -> None:
        from backend.services.group_reply_notifications import (
            deliver_group_reply_notifications,
        )
        from backend.services.notification_channels import normalize_channel_ids
        from tg_signer.core.ai_group_reply import queue_pending_reply_notification

        account = getattr(self, "_storage_account_id", None) or self._account
        try:
            config = getattr(self, "raw_task_config", None)
            if not isinstance(config, dict):
                config = await asyncio.to_thread(read_json_safe, self.config_file)
            await asyncio.to_thread(
                queue_pending_reply_notification,
                self.workdir,
                account,
                chat_id,
                snapshot,
                {
                    "account": self._account,
                    "task": self.task_name,
                    "reason": reason,
                    "channels": normalize_channel_ids(config.get("notify_channel_ids"))
                    or None,
                },
            )
            await deliver_group_reply_notifications(self.workdir, account, chat_id)
        except Exception as exc:
            self.log(f"群聊待确认通知处理失败：{type(exc).__name__}", level="WARNING")

    async def _notify_group_reply_unsent(self, chat_id: int, reason: str) -> None:
        from backend.services.config import get_config_service
        from backend.services.notification_channels import normalize_channel_ids
        from backend.services.push_notifications import dispatch_matrix_notification

        try:
            settings = await asyncio.to_thread(get_config_service().get_global_settings)
            config = getattr(self, "raw_task_config", None)
            if not isinstance(config, dict):
                config = await asyncio.to_thread(read_json_safe, self.config_file)
            delivered = await dispatch_matrix_notification(
                settings,
                title="AI 群聊回复未确认发送",
                fields=[
                    ("账号", self._account),
                    ("任务", self.task_name),
                    ("群", str(chat_id)),
                    ("原因", reason),
                ],
                channel_ids=normalize_channel_ids(config.get("notify_channel_ids"))
                or None,
            )
            if not delivered:
                self.log(
                    "群聊回复通知未送达，请检查静默时段和通知渠道", level="WARNING"
                )
        except Exception as exc:
            self.log(f"群聊回复通知失败：{type(exc).__name__}", level="WARNING")

    def load_config(self, cfg_cls=None):
        if not self.use_task_config_snapshot:
            return super().load_config(cfg_cls)
        cfg_cls = cfg_cls or self.cfg_cls
        raw_config = self.raw_task_config
        loaded = cfg_cls.load(raw_config) if isinstance(raw_config, dict) else None
        if loaded is None:
            _logger.warning("任务 %s 的配置快照无效，回读磁盘 JSON", self.task_name)
            raw_config = read_json_safe(self.config_file)
            loaded = cfg_cls.load(raw_config) if isinstance(raw_config, dict) else None
            if loaded is None:
                raise ValueError(
                    f"任务 {self.task_name} 的磁盘 JSON 配置无效或无法读取"
                )
        config, _ = loaded
        self.config = config
        return config

    @property
    def task_dir(self):
        account = str(getattr(self, "_account", "") or "").strip()
        if account:
            account_task_dir = self.tasks_dir / account / self.task_name
            if (account_task_dir / "config.json").exists():
                return account_task_dir
        legacy_task_dir = self.tasks_dir / self.task_name
        if (legacy_task_dir / "config.json").exists():
            return legacy_task_dir
        return self.tasks_dir / account / self.task_name if account else legacy_task_dir

    def ask_for_config(self):
        raise ValueError(
            f"任务配置文件不存在: {self.config_file}，且后端模式下禁止交互式输入。"
        )

    def reconfig(self):
        raise ValueError(
            f"任务配置文件不存在: {self.config_file}，且后端模式下禁止交互式输入。"
        )

    def ask_one(self):
        raise ValueError("后端模式下禁止交互式输入")
