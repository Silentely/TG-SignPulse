"""签到/监控任务配置文件 CRUD Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from backend.services.config_common import (
    _EXPORT_MASK,
    _drop_masked_secret_fields,
    _scrub_export_secrets,
)
from backend.services.sign_task_config_inspect import validate_chats_regex_safety
from backend.utils.names import validate_storage_name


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

    def save_sign_config(self, task_name: str, config: Dict) -> bool:
        """
        保存签到任务配置

        Args:
            task_name: 任务名称
            config: 配置字典

        Returns:
            是否成功保存
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        account_name = config.get("account_name", "")

        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            # 使用新版结构: signs/account/task
            task_dir = self.signs_dir / account_name / task_name
        else:
            # 兼容旧版或无账号: signs/task
            task_dir = self.signs_dir / task_name

        task_dir.mkdir(parents=True, exist_ok=True)
        config_file = task_dir / "config.json"

        return self._write_json_file(config_file, config)

    def delete_sign_config(
        self, task_name: str, account_name: Optional[str] = None
    ) -> bool:
        """
        删除签到任务配置

        Args:
            task_name: 任务名称
            account_name: 账号名称（可选）

        Returns:
            是否成功删除
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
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

        try:
            # 删除配置文件
            config_file = task_dir / "config.json"
            if config_file.exists():
                config_file.unlink()

            # 删除签到记录文件
            record_file = task_dir / "sign_record.json"
            if record_file.exists():
                record_file.unlink()

            # 删除目录
            # 注意：如果是嵌套结构，这里只删除了任务目录，没有删除可能变空的账号目录
            # 这通常是可以接受的，或者我们可以检查父目录是否为空并删除
            import shutil

            shutil.rmtree(task_dir)

            return True
        except OSError:
            return False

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

            # 导入同样要过正则安全判据，避免把灾难性回溯正则从导出文件带回
            chats = config.get("chats")
            if isinstance(chats, list):
                validate_chats_regex_safety(chats)

            saved = self.save_sign_config(final_task_name, config)
            return final_task_name if saved else None

        # ValueError（非法任务名 / 账号名 / 高风险正则）不在此处吞掉，
        # 向上抛给路由层转成带具体原因的 400
        except (json.JSONDecodeError, KeyError):
            return None

    # 导出脱敏占位；导入时若见到则跳过密钥写入，避免覆盖真实密钥
    AI_KEY_MASK = _EXPORT_MASK
    SECRET_MASKS = frozenset({AI_KEY_MASK, "***", "MASKED", "REDACTED", "***MASKED***"})
