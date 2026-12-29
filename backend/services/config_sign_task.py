"""签到/监控任务配置文件 CRUD Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.services.config_common import (
    _EXPORT_MASK,
    _drop_masked_secret_fields,
    _scrub_export_secrets,
)
from backend.services.sign_task_config_inspect import validate_chats_regex_safety
from backend.utils.names import validate_storage_name

_logger = logging.getLogger("backend.services.config_sign_task")

_GROUP_REPLY_CONFIRM_KEYS = (
    "confirmed_provider",
    "confirmed_model",
    "confirmed_endpoint_fingerprint",
    "confirmed_chat_id",
)


def strip_group_reply_confirmations(config: Any) -> Any:
    """业务导入签到任务时清除群聊 AI 外发确认字段，要求目标实例重新确认。"""
    if not isinstance(config, dict):
        return config
    chats = config.get("chats")
    if not isinstance(chats, list):
        return config
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        actions = chat.get("actions")
        if isinstance(actions, list):
            for action in actions:
                if isinstance(action, dict) and action.get("action") in (
                    12,
                    "AI_GROUP_REPLY",
                ):
                    for key in _GROUP_REPLY_CONFIRM_KEYS:
                        action.pop(key, None)
        flow = chat.get("flow")
        steps = flow.get("steps") if isinstance(flow, dict) else None
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                if step.get("action_type") == "AI_GROUP_REPLY" and isinstance(
                    step.get("params"), dict
                ):
                    for key in _GROUP_REPLY_CONFIRM_KEYS:
                        step["params"].pop(key, None)
    return config


class SignTaskConfigMixin:
    """签到/监控任务配置文件 CRUD 与导入导出。"""

    def list_monitor_tasks(self) -> List[str]:
        """获取所有监控任务名称列表"""
        tasks = []

        if self.monitors_dir.exists():
            for task_dir in self.monitors_dir.iterdir():
                if task_dir.is_dir():
                    config_file = task_dir / "config.json"
                    if config_file.exists():
                        tasks.append(task_dir.name)

        return sorted(tasks)

    def _find_sign_task_dirs(self, task_name: str) -> List[Path]:
        matches = []
        if not self.signs_dir.exists():
            return matches

        # 1. 旧版结构: signs/task
        direct_dir = self.signs_dir / task_name
        if (direct_dir / "config.json").exists():
            matches.append(direct_dir)

        # 2. 新版结构: signs/account/task
        for acc_dir in self.signs_dir.iterdir():
            if acc_dir.is_dir():
                nested_task_dir = acc_dir / task_name
                if (nested_task_dir / "config.json").exists():
                    matches.append(nested_task_dir)

        return matches

    def get_sign_config(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Optional[Dict]:
        """
        获取签到任务配置

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            配置字典，如果不存在则返回 None
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            task_dir = self.signs_dir / account_name / task_name
            config_file = task_dir / "config.json"
            if not config_file.exists():
                return None
        else:
            matches = self._find_sign_task_dirs(task_name)
            if not matches:
                return None
            if len(matches) > 1:
                raise ValueError(
                    f"任务 {task_name} 存在于多个账号中，请指定 account_name"
                )
            task_dir = matches[0]
            config_file = task_dir / "config.json"

        return self._read_json_file(config_file)

    @staticmethod
    def _clear_wildcard_tombstone_best_effort(
        account_name: str, task_name: str
    ) -> None:
        if not account_name or not task_name:
            return
        try:
            from backend.services.sign_tasks import get_sign_task_service

            get_sign_task_service().clear_wildcard_removed(account_name, task_name)
        except Exception as exc:
            _logger.warning(
                "保存配置后清除通配墓碑失败 (%s/%s): %s",
                account_name,
                task_name,
                exc,
            )

    @staticmethod
    def _record_wildcard_tombstone_best_effort(
        account_name: str, task_name: str
    ) -> None:
        if not account_name or not task_name:
            return
        try:
            from backend.services.sign_tasks import get_sign_task_service

            get_sign_task_service().record_wildcard_removed(account_name, task_name)
        except Exception as exc:
            _logger.warning(
                "删除配置前写入通配墓碑失败 (%s/%s): %s",
                account_name,
                task_name,
                exc,
            )

    @staticmethod
    def _sync_task_mirror_best_effort(
        account_name: str, task_name: str, config: Dict[str, Any], config_file: Path
    ) -> None:
        if not account_name or not task_name:
            return
        try:
            from backend.infrastructure.persistence import get_persistence_bridge

            get_persistence_bridge().sync_task_config(
                account_name, task_name, config, source_path=config_file
            )
        except Exception as exc:
            _logger.warning(
                "保存配置后同步任务镜像失败 (%s/%s): %s",
                account_name,
                task_name,
                exc,
            )

    @staticmethod
    def _delete_task_mirror_best_effort(account_name: str, task_name: str) -> None:
        if not account_name or not task_name:
            return
        try:
            from backend.infrastructure.persistence import get_persistence_bridge

            get_persistence_bridge().delete_task_config(account_name, task_name)
        except Exception as exc:
            _logger.warning(
                "删除配置后移除任务镜像失败 (%s/%s): %s",
                account_name,
                task_name,
                exc,
            )

    @staticmethod
    def _invalidate_sign_task_cache_best_effort(
        account_name: Optional[str] = None,
    ) -> None:
        try:
            from backend.services.sign_tasks import get_sign_task_service

            svc = get_sign_task_service()
            if account_name:
                svc.invalidate_tasks_cache(account_name=account_name)
            else:
                svc.invalidate_tasks_cache()
        except Exception as exc:
            _logger.debug("失效签到任务缓存失败: %s", exc)

    def save_sign_config(
        self, task_name: str, config: Dict, *, _invalidate_cache: bool = True
    ) -> bool:
        """
        保存签到任务配置

        Args:
            task_name: 任务名称
            config: 配置字典

        Returns:
            是否成功保存
        """
        from backend.services.task_config_io import (
            deletion_intent_path,
            locked_task_paths,
            task_group_write_lock,
        )

        task_name = validate_storage_name(task_name, field_name="task_name")
        account_name = str(config.get("account_name") or "").strip()

        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            # 使用新版结构: signs/account/task
            task_dir = self.signs_dir / account_name / task_name
        else:
            # 兼容旧版或无账号: signs/task
            task_dir = self.signs_dir / task_name

        config_file = task_dir / "config.json"

        with task_group_write_lock(self.signs_dir, task_name):
            if deletion_intent_path(self.signs_dir, task_name).exists():
                return False
            with locked_task_paths([config_file]):
                task_dir.mkdir(parents=True, exist_ok=True)
                if not self._write_json_file(config_file, config):
                    return False
                if account_name:
                    self._clear_wildcard_tombstone_best_effort(account_name, task_name)
                    self._sync_task_mirror_best_effort(
                        account_name, task_name, config, config_file
                    )

        if _invalidate_cache:
            self._invalidate_sign_task_cache_best_effort(account_name or None)
        return True

    def delete_sign_config(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        *,
        _invalidate_cache: bool = True,
    ) -> bool:
        """
        删除签到任务配置

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            是否成功删除
        """
        from backend.services.task_config_io import (
            locked_task_paths,
            task_group_write_lock,
        )

        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )

        resolved_account = account_name or ""
        with task_group_write_lock(self.signs_dir, task_name):
            if account_name:
                task_dir = self.signs_dir / account_name / task_name
                if not task_dir.exists():
                    return False
            else:
                matches = self._find_sign_task_dirs(task_name)
                if not matches:
                    return False
                if len(matches) > 1:
                    raise ValueError(
                        f"任务 {task_name} 存在于多个账号中，请指定 account_name"
                    )
                task_dir = matches[0]
                if task_dir.parent != self.signs_dir:
                    resolved_account = task_dir.parent.name

            config_file = task_dir / "config.json"
            with locked_task_paths([config_file]):
                if not resolved_account and config_file.exists():
                    existing_cfg = self._read_json_file(config_file)
                    if isinstance(existing_cfg, dict):
                        resolved_account = str(
                            existing_cfg.get("account_name") or ""
                        ).strip()

                if resolved_account:
                    # 墓碑先于目录删除写入，防止通配刷新复活已删任务
                    self._record_wildcard_tombstone_best_effort(
                        resolved_account, task_name
                    )

                try:
                    # 删除配置文件
                    if config_file.exists():
                        config_file.unlink()

                    # 删除签到记录文件
                    record_file = task_dir / "sign_record.json"
                    if record_file.exists():
                        record_file.unlink()

                    # 删除目录
                    shutil.rmtree(task_dir)
                except OSError:
                    return False

                if resolved_account:
                    self._delete_task_mirror_best_effort(resolved_account, task_name)

        if _invalidate_cache:
            self._invalidate_sign_task_cache_best_effort(resolved_account or None)
        return True

    def export_sign_task(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Optional[str]:
        """
        导出签到任务配置为 JSON 字符串

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            JSON 字符串，如果任务不存在则返回 None
        """
        config = self.get_sign_config(task_name, account_name=account_name)

        if config is None:
            return None

        config = dict(config)
        config.pop("last_run", None)
        # Keep exported payload account-agnostic for cross-account imports.
        config.pop("account_name", None)

        # 添加元数据
        export_data = {
            "task_name": task_name,
            "task_type": "sign",
            "config": config,
        }

        # 递归脱敏：任务配置内的推送凭据（Bark 密钥 / 自定义 URL 内嵌凭据）同样
        # 不得随导出外泄；与全量导出口径一致
        return json.dumps(
            _scrub_export_secrets(export_data), ensure_ascii=False, indent=2
        )

    def import_sign_task(
        self,
        json_str: str,
        task_name: Optional[str] = None,
        account_name: Optional[str] = None,
    ) -> bool:
        """
        导入签到任务配置

        Args:
            json_str: JSON 字符串
            task_name: 新任务名称（可选，如果不提供则使用原名称）
            account_name: 新账号名称（可选，如果不提供则使用原名称）

        Returns:
            是否成功导入
        """
        return (
            self.import_named_sign_task(json_str, task_name, account_name) is not None
        )

    def import_named_sign_task(
        self,
        json_str: str,
        task_name: Optional[str] = None,
        account_name: Optional[str] = None,
        *,
        _invalidate_cache: bool = True,
    ) -> Optional[str]:
        """导入签到任务，返回规范化后的落盘名称或 None。"""
        try:
            data = json.loads(json_str)

            # 验证数据格式
            if "config" not in data:
                return None

            # 确定任务名称
            final_task_name = validate_storage_name(
                task_name or data.get("task_name", "imported_task"),
                field_name="task_name",
            )

            config = data["config"]
            if account_name:
                account_name = validate_storage_name(
                    account_name, field_name="account_name"
                )
                config["account_name"] = account_name

            # 脱敏占位不得作为真实凭据落盘：见到 ***MASKED*** 即丢弃该字段
            config = _drop_masked_secret_fields(config)
            config = strip_group_reply_confirmations(config)

            # 导入同样要过正则安全判据，避免把灾难性回溯正则从导出文件带回
            chats = config.get("chats")
            if isinstance(chats, list):
                validate_chats_regex_safety(chats)

            saved = self.save_sign_config(
                final_task_name, config, _invalidate_cache=_invalidate_cache
            )
            return final_task_name if saved else None

        # ValueError（非法任务名 / 账号名 / 高风险正则）不在此处吞掉，
        # 向上抛给路由层转成带具体原因的 400
        except (json.JSONDecodeError, KeyError):
            return None

    # 导出脱敏占位；导入时若见到则跳过密钥写入，避免覆盖真实密钥
    AI_KEY_MASK = _EXPORT_MASK
    SECRET_MASKS = frozenset({AI_KEY_MASK, "***", "MASKED", "REDACTED", "***MASKED***"})
