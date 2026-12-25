"""全局设置 Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.services.config_common import (
    GLOBAL_SETTINGS_CACHE_TTL,
    _coerce_community_gate,
    _env_allow_community_plugins,
    _is_masked_secret_value,
    _logger,
    apply_global_settings_to_env,
    normalize_global_settings,
)
from backend.services.global_settings_secrets import (
    GLOBAL_SETTINGS_SECRET_FIELDS,
    build_global_settings_disk_payload,
    decrypt_global_settings_fields,
    encrypt_plaintext_global_settings_fields,
)
from backend.utils.atomic_io import path_write_lock
from backend.utils.cache import TTLCache
from backend.utils.storage import (
    clear_data_dir_override,
    is_writable_dir,
    load_data_dir_override,
    save_data_dir_override,
)


class GlobalSettingsMixin:
    """全局设置读写与导入预览。"""

    def _global_settings_cache(self) -> TTLCache:
        """全局设置 TTL 缓存（惰性初始化，避免 Mixin 无 __init__ 时失效）。"""
        cache = getattr(self, "_gs_cache", None)
        if cache is None:
            cache = TTLCache(maxsize=2, ttl=GLOBAL_SETTINGS_CACHE_TTL)
            self._gs_cache = cache
        return cache

    def invalidate_global_settings_cache(self) -> None:
        """丢弃全局设置读取缓存，供需要读取磁盘最新值的调用方使用。"""
        self._global_settings_cache().delete(str(self._get_global_settings_file()))

    def _get_global_settings_file(self) -> Path:
        """获取全局设置文件路径"""
        return self.workdir / ".global_settings.json"

    def get_global_settings(self) -> Dict:
        """
        获取全局设置（敏感字段返回解密后的明文）。

        Returns:
            设置字典
        """
        config_file = self._get_global_settings_file()
        cached = self._global_settings_cache().get(str(config_file))
        if cached is not None:
            return cached

        raw_file = self._read_json_file(config_file)
        if not isinstance(raw_file, dict):
            raw_file = {}
        settings, needs_migration = self._build_global_settings(raw_file)
        self._global_settings_cache().set(str(config_file), settings)
        if needs_migration:
            # 旧明文敏感字段透明迁移为密文；写失败不影响本次读取
            self._migrate_global_settings_file(config_file)
        return settings

    def _build_global_settings(
        self, raw_file: Dict[str, Any]
    ) -> tuple[Dict[str, Any], bool]:
        """根据磁盘原始 JSON 构造内存设置（敏感字段解密为明文）。"""
        override_data_dir = load_data_dir_override()
        default_settings = {
            "sign_interval": None,  # None 表示使用随机 1-120 秒
            "log_retention_days": 7,
            "data_dir": str(override_data_dir) if override_data_dir else None,
            "global_proxy": None,
            "tg_global_concurrency": None,  # None 表示使用动态默认 min(cpu_count, 5)
            "device_keepalive_enabled": True,
            "device_keepalive_interval_days": 30,
            "telegram_bot_notify_enabled": False,
            "telegram_bot_login_notify_enabled": False,
            "telegram_bot_task_failure_enabled": True,
            "telegram_bot_task_success_enabled": False,
            "telegram_bot_quiet_hours_enabled": False,
            "telegram_bot_quiet_hours_start": "23:00",
            "telegram_bot_quiet_hours_end": "07:00",
            "telegram_bot_token": None,
            "telegram_bot_chat_id": None,
            "telegram_bot_message_thread_id": None,
            # ChatOps 默认关闭：开启需显式配置管理员 chat_id 与发送者 user_id 白名单
            "telegram_bot_chatops_enabled": False,
            "telegram_bot_admin_user_ids": None,
            "sign_task_execution_timeout": None,
            "sign_task_reply_timeout": None,
            "sign_task_retry_keywords": None,
            "sign_task_retry_interval": None,
            "sign_task_retry_max_attempts": None,
            "sign_task_account_cooldown": None,
            "sign_task_flow_retry_attempts": None,
            "sign_task_history_max_age_days": None,
            "ai_vision_timeout": None,
            "ai_vision_retry_attempts": None,
            "ai_vision_reasoning_effort": None,
            "auto_backup_enabled": False,
            "auto_backup_interval_hours": 24,
            "auto_backup_keep": 3,
            "webdav_url": None,
            "webdav_username": None,
            "webdav_password": None,
            "webdav_remote_dir": "tg-signpulse-backups",
            "webdav_skip_ssl_verify": False,
            "webdav_allow_private": False,
            "require_proxy_for_telegram": False,
            "backup_target": "auto",
            "allow_community_plugins": False,
        }

        file_settings, needs_migration, _ = decrypt_global_settings_fields(raw_file)
        settings = dict(default_settings)
        settings.update(file_settings)
        # 彻底移除遗留废弃的 s3_* 历史字段
        for s3_k in [k for k in list(settings.keys()) if k.startswith("s3_")]:
            settings.pop(s3_k, None)
        # 社区插件开关优先级：设置文件显式键 > 环境变量 > 默认 false。
        # source 仅用于观测，不落盘（save_global_settings 会剔除）。
        if "allow_community_plugins" in file_settings:
            settings["allow_community_plugins"] = _coerce_community_gate(
                file_settings["allow_community_plugins"]
            )
            settings["allow_community_plugins_source"] = "file"
        else:
            env_gate = _env_allow_community_plugins()
            if env_gate is None:
                settings["allow_community_plugins"] = False
                settings["allow_community_plugins_source"] = "default"
            else:
                settings["allow_community_plugins"] = env_gate
                settings["allow_community_plugins_source"] = "env"
        # 时区：文件值优先，否则回退环境/核心配置（静默时段等依赖）
        if not settings.get("timezone"):
            try:
                settings["timezone"] = get_settings().timezone
            except Exception:
                settings.setdefault("timezone", "Asia/Hong_Kong")
        return settings, needs_migration

    def _migrate_global_settings_file(self, config_file: Path) -> None:
        """将旧明文敏感字段原子迁移为密文（0600）；失败仅告警不阻塞读取。"""
        try:
            with path_write_lock(config_file):
                latest = self._read_json_file(config_file)
                if not isinstance(latest, dict):
                    return
                encrypted = encrypt_plaintext_global_settings_fields(latest)
                if encrypted == latest:
                    return
                if not self._write_json_file(config_file, encrypted):
                    _logger.warning(
                        "全局设置明文敏感字段迁移加密写盘失败，将在下次读取重试"
                    )
        except Exception as exc:
            _logger.warning(
                "全局设置明文敏感字段迁移加密失败（不影响读取）: %s",
                type(exc).__name__,
            )

    def get_global_proxy(self) -> Optional[str]:
        """读取全局代理（global_proxy），未配置返回 None。

        统一入口：各模块需要"账号代理优先、全局兜底"时先取此值，
        避免直接散落 ``get_global_settings().get("global_proxy")`` 魔法键。
        """
        return self.get_global_settings().get("global_proxy")

    def require_proxy_for_telegram(self) -> bool:
        """是否要求 Telegram 连接必须使用代理（全局硬熔断）。"""
        return bool(self.get_global_settings().get("require_proxy_for_telegram", False))

    def save_global_settings(self, settings: Dict) -> bool:
        """
        保存全局设置

        Args:
            settings: 设置字典

        Returns:
            是否成功保存
        """
        settings = normalize_global_settings(settings)
        # 来源字段是只读观测值，任何调用方（含配置导入）都不得把它写回磁盘
        settings.pop("allow_community_plugins_source", None)
        # 掩码占位表示保持现有凭据：不得把占位符当真实密钥加密落盘
        for secret_field in GLOBAL_SETTINGS_SECRET_FIELDS:
            if secret_field in settings and _is_masked_secret_value(
                settings[secret_field]
            ):
                settings.pop(secret_field)
        config_file = self._get_global_settings_file()
        # 保存前丢弃读取缓存并直接读取磁盘快照，避免用外部编辑前的旧快照覆盖
        self.invalidate_global_settings_cache()
        raw_disk = self._read_json_file(config_file)
        if not isinstance(raw_disk, dict):
            raw_disk = {}
        merged, _ = self._build_global_settings(raw_disk)
        merged = dict(merged)
        # source 是只读观测字段，不写盘
        gate_source = merged.pop("allow_community_plugins_source", None)
        posted_gate = "allow_community_plugins" in settings
        merged.update(settings)
        # 文件从未显式保存该键时，不把 env/默认推导值固化进设置文件，
        # 保证「文件 > 环境变量 > 默认」的优先级不会因保存其他字段而被隐式改写。
        if not posted_gate and gate_source != "file":
            merged.pop("allow_community_plugins", None)
        # 彻底清除历史 s3_* 字段，确保不会写回磁盘
        for k in [k for k in list(merged.keys()) if k.startswith("s3_")]:
            merged.pop(k, None)

        # 校验时区格式（防止导入配置等绕过路由层校验）
        tz_value = merged.get("timezone")
        if tz_value:
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(str(tz_value))
            except Exception:
                raise ValueError(f"无效的时区: {tz_value}")

        data_dir_value = merged.get("data_dir")
        if isinstance(data_dir_value, str):
            data_dir_value = data_dir_value.strip()
        if data_dir_value:
            resolved = Path(str(data_dir_value)).expanduser()
            resolved.mkdir(parents=True, exist_ok=True)
            if not is_writable_dir(resolved):
                raise ValueError(f"数据路径不可写: {resolved}")
            save_data_dir_override(resolved)
            merged["data_dir"] = str(resolved)
        elif data_dir_value is None or data_dir_value == "":
            clear_data_dir_override()
            merged["data_dir"] = None

        try:
            disk_payload = build_global_settings_disk_payload(
                merged=merged,
                incoming=settings,
                raw_disk=raw_disk,
            )
        except Exception as exc:
            # 加密失败时拒绝写盘，避免把敏感明文落盘
            _logger.error(
                "全局设置敏感字段加密失败，拒绝写入明文: %s", type(exc).__name__
            )
            return False

        if not self._write_json_file(config_file, disk_payload):
            return False

        # 写盘成功后失效缓存，保证后续读取拿到最新值
        self._global_settings_cache().delete(str(config_file))

        # Apply concurrency change at runtime
        concurrency_val = merged.get("tg_global_concurrency")
        if concurrency_val is not None:
            try:
                from backend.utils.tg_session import update_global_semaphore

                update_global_semaphore(int(concurrency_val))
            except Exception as exc:
                # 已写盘成功但运行时未生效，必须可观测，避免面板显示与运行不一致
                _logger.warning(
                    "应用 tg_global_concurrency=%s 到运行时信号量失败: %s",
                    concurrency_val,
                    exc,
                )

        # 同步高级参数到环境变量，供 tg_signer 等仍读 env 的路径使用
        apply_global_settings_to_env(merged)

        # 社区插件开关被显式写入时立即重建注册表，让停用/恢复当场生效；
        # 其余调用方只写各自字段，不会误触发重载。
        if posted_gate:
            try:
                from backend.services.plugins import reload_plugins_registry

                reload_plugins_registry()
            except Exception as exc:
                _logger.warning("社区插件开关变更后重载插件失败: %s", exc)

        return True

    def preview_import_all(self, json_str: str) -> Dict[str, Any]:
        """预览导入内容，不写盘。"""
        errors: List[str] = []
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            return {
                "signs_count": 0,
                "monitors_count": 0,
                "settings_keys": [],
                "conflicts": [],
                "errors": [str(e)],
            }
        if not isinstance(data, dict):
            return {
                "signs_count": 0,
                "monitors_count": 0,
                "settings_keys": [],
                "conflicts": [],
                "errors": ["配置根节点必须是对象"],
            }

        signs = data.get("signs") or {}
        monitors = data.get("monitors") or {}
        settings_data = data.get("settings") or {}
        if not isinstance(signs, dict):
            signs = {}
            errors.append("signs 字段格式无效")
        if not isinstance(monitors, dict):
            monitors = {}
            errors.append("monitors 字段格式无效")
        if not isinstance(settings_data, dict):
            settings_data = {}

        conflicts: List[str] = []
        for key, config in signs.items():
            task_name = ""
            account_name = None
            if isinstance(config, dict):
                task_name = str(config.get("name") or key.split("@")[0])
                account_name = config.get("account_name")
            else:
                task_name = str(key.split("@")[0])
            exists = False
            if account_name:
                exists = (self.signs_dir / str(account_name) / task_name).exists()
            else:
                exists = (self.signs_dir / task_name).exists() or bool(
                    self._find_sign_task_dirs(task_name)
                )
            if exists:
                conflicts.append(f"sign:{task_name}")

        for task_name in monitors:
            if (self.monitors_dir / str(task_name) / "config.json").exists():
                conflicts.append(f"monitor:{task_name}")

        settings_keys: List[str] = []
        for section in ("global", "ai", "telegram"):
            if section in settings_data and settings_data[section]:
                settings_keys.append(section)

        return {
            "signs_count": len(signs),
            "monitors_count": len(monitors),
            "settings_keys": settings_keys,
            "conflicts": conflicts,
            "errors": errors,
        }

    # ============ Telegram API 配置 ============

    # 默认的 Telegram API 凭证
    # 说明：这是上游 tg-signer 项目内置的【公开默认凭据】，面向所有用户的兜底值，
    # 并非本项目的私有密钥泄露；保留它是为了未配置自有凭据的用户可直接使用。
    # 共享凭据的 API 限额为所有使用者共用，建议用户通过 TG_API_ID/TG_API_HASH
    # 环境变量或面板设置项配置从 my.telegram.org 申请的自有凭据。
    DEFAULT_TG_API_ID = "611335"
    DEFAULT_TG_API_HASH = "d524b414d21f4d37f08684c1df41ac9c"
