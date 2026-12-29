"""全量配置导出/导入 Mixin（从 config_mixins.py 拆分）。"""

from __future__ import annotations

import json
from typing import Any, Dict

from backend.services.config_common import (
    _drop_masked_secret_fields,
    _scrub_export_secrets,
)
from backend.services.config_sign_task import strip_group_reply_confirmations
from backend.utils.names import validate_storage_name


class ConfigExportMixin:
    """全量配置导出/导入。"""

    def export_all_configs(self) -> str:
        """
        导出业务配置（任务 / 监控 / 设置）。

        不含 sessions、数据库、执行历史。
        AI api_key / WebDAV 密码 / Bot Token 默认脱敏。
        """
        all_configs: Dict[str, Any] = {
            "_meta": {
                "format": "tg-signpulse-config-export",
                "version": 1,
                "includes": ["signs", "monitors", "settings"],
                "excludes": [
                    "sessions",
                    "db.sqlite",
                    "history",
                    "account_login_state",
                ],
                "notes": [
                    "配置迁移用：可导入；不含 Telegram 登录会话。",
                    "AI api_key / WebDAV 密码 / Bot Token 已脱敏；导入时不会用占位符覆盖现有密钥。",
                    "整机恢复请用面板「完整数据备份」tar.gz + 手动解压覆盖 data/。",
                ],
            },
            "signs": {},
            "monitors": {},
            "settings": {},
        }

        # 导出所有签到任务
        if self.signs_dir.exists():
            # 1. 扫描顶层 (旧版)
            for path in self.signs_dir.iterdir():
                if path.is_dir() and (path / "config.json").exists():
                    config = self._read_json_file(path / "config.json")
                    if config is not None:
                        config.pop("last_run", None)
                        key = path.name
                        if key in all_configs["signs"]:
                            key = f"{key}_{config.get('account_name', 'default')}"
                        all_configs["signs"][key] = config

                # 2. 扫描账号层
                if path.is_dir():
                    for task_dir in path.iterdir():
                        if task_dir.is_dir() and (task_dir / "config.json").exists():
                            config = self._read_json_file(task_dir / "config.json")
                            if config is not None:
                                config.pop("last_run", None)
                                key = f"{task_dir.name}_{path.name}"
                                account_name = config.get("account_name")
                                if account_name:
                                    key = f"{config.get('name', task_dir.name)}@{account_name}"
                                else:
                                    key = config.get("name", task_dir.name)

                                if key in all_configs["signs"]:
                                    import uuid

                                    key = f"{key}_{str(uuid.uuid4())[:8]}"

                                all_configs["signs"][key] = config

        # 导出所有监控任务
        for task_name in self.list_monitor_tasks():
            config_file = self.monitors_dir / task_name / "config.json"
            config = self._read_json_file(config_file)
            if config is not None:
                config.pop("last_run", None)
                all_configs["monitors"][task_name] = config

        # 导出设置 — 敏感字段脱敏
        ai_config = self.get_ai_config()
        if ai_config:
            ai_config = dict(ai_config)
            # 导出不对外暴露解密失败内部标记
            ai_config.pop("api_key_decrypt_failed", None)
            if ai_config.get("api_key"):
                ai_config["api_key"] = self.AI_KEY_MASK
                all_configs["_meta"]["ai_api_key_masked"] = True
            elif ai_config.get("api_key") is None:
                # 解密失败或空 key：导出侧用脱敏占位，避免把 None 误当可导入明文
                raw_file = self._read_json_file(self._get_ai_config_file()) or {}
                if raw_file.get("api_key"):
                    ai_config["api_key"] = self.AI_KEY_MASK
                    all_configs["_meta"]["ai_api_key_masked"] = True

        reply_ai_cfg = self.get_reply_ai_config()
        if reply_ai_cfg and not reply_ai_cfg.get("error_code") == "AI_CONFIG_CORRUPTED":
            from backend.services.config_workflows import (
                _mask_ai_url,
                _mask_cf_account_id,
            )

            reply_export = dict(reply_ai_cfg)
            reply_export.pop("api_key_decrypt_failed", None)
            reply_export.pop("error_code", None)
            raw_file = self._read_json_file(self._get_ai_config_file()) or {}
            raw_reply = (
                raw_file.get("reply_ai")
                if isinstance(raw_file.get("reply_ai"), dict)
                else {}
            )
            r_cf_id = reply_export.get("cloudflare_account_id")
            if r_cf_id:
                reply_export["base_url"] = _mask_ai_url(
                    reply_export.get("base_url"),
                    r_cf_id,
                    _mask_cf_account_id(r_cf_id),
                )
                reply_export["cloudflare_account_id"] = self.AI_KEY_MASK
            elif reply_export.get("base_url"):
                reply_export["base_url"] = _mask_ai_url(reply_export.get("base_url"))
            if reply_export.get("api_key") or raw_reply.get("api_key"):
                reply_export["api_key"] = self.AI_KEY_MASK
                all_configs["_meta"]["reply_ai_api_key_masked"] = True
            if ai_config is None:
                ai_config = {"reply_ai": reply_export}
            else:
                ai_config["reply_ai"] = reply_export

        global_settings = dict(self.get_global_settings())
        # 来源是派生观测值；开关只在文件显式配置时导出，
        # 避免导入时把环境变量/默认推导值固化成文件值。
        gate_source = global_settings.pop("allow_community_plugins_source", None)
        if gate_source != "file":
            global_settings.pop("allow_community_plugins", None)
        if global_settings.get("webdav_password"):
            global_settings["webdav_password"] = self.AI_KEY_MASK
            all_configs["_meta"]["webdav_password_masked"] = True
        if global_settings.get("telegram_bot_token"):
            global_settings["telegram_bot_token"] = self.AI_KEY_MASK
            all_configs["_meta"]["telegram_bot_token_masked"] = True

        all_configs["settings"] = {
            "global": global_settings,
            "ai": ai_config,
            "telegram": self.get_telegram_config(),
        }

        # 收尾统一过一遍递归脱敏：四个文档化密钥已逐键替换（见上），
        # 这里补齐任务/监控配置内的推送凭据与转发回调鉴权头
        return json.dumps(
            _scrub_export_secrets(all_configs), ensure_ascii=False, indent=2
        )

    def import_all_configs(
        self,
        json_str: str,
        overwrite: bool = False,
        *,
        _invalidate_cache: bool = True,
    ) -> Dict[str, Any]:
        """
        导入所有配置。

        根节点必须为对象；signs/monitors/settings 非 dict 时记入 errors 并按空处理。
        """
        result: Dict[str, Any] = {
            "signs_imported": 0,
            "signs_skipped": 0,
            "monitors_imported": 0,
            "monitors_skipped": 0,
            "settings_imported": 0,
            "settings_skipped": 0,
            "errors": [],
            "warnings": [],
        }

        try:
            data = json.loads(json_str)
            if not isinstance(data, dict):
                result["errors"].append("配置根节点必须是对象")
                result["message"] = "导入失败：根节点无效"
                return result

            signs = data.get("signs") or {}
            monitors = data.get("monitors") or {}
            if not isinstance(signs, dict):
                result["errors"].append("signs 字段格式无效")
                signs = {}
            if not isinstance(monitors, dict):
                result["errors"].append("monitors 字段格式无效")
                monitors = {}

            # 导入签到任务
            for key, config in signs.items():
                if not isinstance(config, dict):
                    result["errors"].append(
                        f"Failed to import sign task (invalid entry): {key}"
                    )
                    continue
                task_name = config.get("name")
                if not task_name:
                    task_name = key.split("@")[0]

                if not overwrite:
                    account_name = config.get("account_name")
                    exists = False
                    if account_name:
                        if (self.signs_dir / account_name / task_name).exists():
                            exists = True
                    else:
                        if (self.signs_dir / task_name).exists():
                            exists = True

                    if exists:
                        result["signs_skipped"] += 1
                        continue

                # 脱敏占位不得作为真实凭据落盘：见到 ***MASKED*** 即丢弃该字段
                config = _drop_masked_secret_fields(config)
                config = strip_group_reply_confirmations(config)

                try:
                    if self.save_sign_config(
                        task_name, config, _invalidate_cache=False
                    ):
                        result["signs_imported"] += 1
                    else:
                        result["errors"].append(
                            f"Failed to import sign task: {task_name}"
                        )
                except ValueError as exc:
                    # 非法任务/账号名（save_sign_config 内部校验）不中断整体导入
                    result["errors"].append(
                        f"Failed to import sign task {task_name}: {exc}"
                    )

            if _invalidate_cache and result["signs_imported"] > 0:
                self._invalidate_sign_task_cache_best_effort()

            # 导入监控任务
            for task_name, config in monitors.items():
                if not isinstance(config, dict):
                    result["errors"].append(
                        f"Failed to import monitor task (invalid entry): {task_name}"
                    )
                    continue
                try:
                    safe_name = validate_storage_name(
                        str(task_name), field_name="monitor task name"
                    )
                except ValueError as exc:
                    result["errors"].append(
                        f"Failed to import monitor task (invalid name): {task_name}: {exc}"
                    )
                    continue
                task_dir = self.monitors_dir / safe_name
                config_file = task_dir / "config.json"

                if not overwrite and config_file.exists():
                    result["monitors_skipped"] += 1
                    continue

                # 同签到任务：脱敏占位不得作为真实凭据落盘
                config = _drop_masked_secret_fields(config)

                task_dir.mkdir(parents=True, exist_ok=True)
                if self._write_json_file(config_file, config):
                    result["monitors_imported"] += 1
                else:
                    result["errors"].append(
                        f"Failed to import monitor task: {task_name}"
                    )

            # 导入设置
            settings_data = data.get("settings", {})

            if "global" in settings_data:
                try:
                    gs = dict(settings_data["global"] or {})
                    # 导出侧所有敏感字段统一经过同一套规则；导入时丢弃占位符，
                    # 避免新增密钥字段后再次出现“导出脱敏、导入回写占位符”。
                    masked_before = set(gs)
                    gs = _drop_masked_secret_fields(gs)
                    for secret_key in masked_before - set(gs):
                        result["warnings"].append(
                            f"{secret_key} is masked in export; kept existing"
                        )
                    if self.save_global_settings(gs):
                        result["settings_imported"] += 1
                    else:
                        result["errors"].append("Failed to import global settings")
                except Exception as e:
                    result["errors"].append(f"Failed to import global settings: {e}")

            # AI 配置：脱敏占位符不得覆盖现有密钥，且掩码 Key 禁止驱动端点变更（D1）
            if "ai" in settings_data and isinstance(settings_data["ai"], dict):
                ai_conf = settings_data["ai"]
                try:
                    raw_key = str(ai_conf.get("api_key") or "").strip()
                    if not raw_key:
                        if "reply_ai" not in ai_conf:
                            result["settings_skipped"] += 1
                            result["warnings"].append(
                                "AI config skipped: empty api_key"
                            )
                    elif raw_key in self.SECRET_MASKS:
                        result["settings_skipped"] += 1
                        result["warnings"].append(
                            "AI api_key is masked in export; kept existing key on server"
                        )
                        existing = self.get_ai_config() or {}
                        keep_key = str(existing.get("api_key") or "").strip()
                        if keep_key:
                            from backend.services.config_ai import (
                                _effective_normalized_endpoint,
                            )

                            existing_provider = existing.get("provider") or "openai"
                            incoming_url = ai_conf.get("base_url")
                            old_eff = _effective_normalized_endpoint(
                                existing_provider,
                                existing.get("base_url"),
                                existing.get("cloudflare_account_id"),
                            )
                            new_eff = _effective_normalized_endpoint(
                                existing_provider,
                                incoming_url or existing.get("base_url"),
                                existing.get("cloudflare_account_id"),
                            )
                            safe_base_url = existing.get("base_url")
                            if incoming_url and old_eff != new_eff:
                                result["warnings"].append(
                                    "AI base_url change skipped because api_key is masked"
                                )
                            if self.save_ai_config(
                                keep_key,
                                safe_base_url,
                                ai_conf.get("model") or existing.get("model"),
                            ):
                                result["settings_imported"] += 1
                                result["warnings"].append(
                                    "AI model updated with existing api_key and endpoint"
                                )
                    else:
                        if self.save_ai_config(
                            raw_key,
                            ai_conf.get("base_url"),
                            ai_conf.get("model"),
                            provider=ai_conf.get("provider"),
                            cloudflare_account_id=ai_conf.get("cloudflare_account_id"),
                            allow_private_endpoints=ai_conf.get(
                                "allow_private_endpoints"
                            ),
                        ):
                            result["settings_imported"] += 1
                        else:
                            result["errors"].append("Failed to import AI config")
                except Exception as e:
                    result["errors"].append(f"Failed to import AI config: {e}")

                # 独立导入 reply_ai：掩码或不完整的启用态直接跳过并告警
                if isinstance(ai_conf.get("reply_ai"), dict):
                    try:
                        r_conf = dict(ai_conf["reply_ai"])
                        r_key = str(r_conf.get("api_key") or "").strip()
                        r_cf = str(r_conf.get("cloudflare_account_id") or "").strip()
                        r_url = str(r_conf.get("base_url") or "").strip()
                        r_enabled = r_conf.get("enabled")
                        r_allow_private = r_conf.get("allow_private_endpoints")
                        has_invalid_bool = (
                            "enabled" not in r_conf
                            or type(r_enabled) is not bool
                            or (
                                "allow_private_endpoints" in r_conf
                                and r_allow_private is not None
                                and type(r_allow_private) is not bool
                            )
                        )
                        has_masked_secret = (
                            (r_key in self.SECRET_MASKS)
                            or (r_cf in self.SECRET_MASKS)
                            or ("****" in r_cf)
                            or ("****" in r_url)
                        )
                        if has_invalid_bool:
                            result["settings_skipped"] += 1
                            result["warnings"].append(
                                "Reply AI config skipped: enabled/allow_private_endpoints must be strict booleans"
                            )
                        elif has_masked_secret:
                            result["settings_skipped"] += 1
                            result["warnings"].append(
                                "Reply AI config skipped because credentials or endpoint are masked"
                            )
                        elif r_enabled is True and not r_key:
                            result["settings_skipped"] += 1
                            result["warnings"].append(
                                "Reply AI config skipped: enabled without usable api_key"
                            )
                        else:
                            reply_payload = {
                                "enabled": r_enabled,
                                "provider": r_conf.get("provider"),
                                "base_url": r_conf.get("base_url"),
                                "model": r_conf.get("model"),
                                "api_key": r_key or None,
                                "cloudflare_account_id": r_conf.get(
                                    "cloudflare_account_id"
                                ),
                                "allow_private_endpoints": (
                                    r_allow_private
                                    if type(r_allow_private) is bool
                                    else False
                                ),
                            }
                            if self.save_ai_config(reply_ai=reply_payload):
                                result["settings_imported"] += 1
                            else:
                                result["errors"].append(
                                    "Failed to import Reply AI config"
                                )
                    except Exception as e:
                        result["errors"].append(
                            f"Failed to import Reply AI config: {e}"
                        )

            if "telegram" in settings_data:
                try:
                    tg_conf = settings_data["telegram"]
                    if (
                        tg_conf.get("is_custom")
                        and tg_conf.get("api_id")
                        and tg_conf.get("api_hash")
                    ):
                        if self.save_telegram_config(
                            str(tg_conf["api_id"]), tg_conf["api_hash"]
                        ):
                            result["settings_imported"] += 1
                        else:
                            result["errors"].append("Failed to import Telegram config")
                except Exception as e:
                    result["errors"].append(f"Failed to import Telegram config: {e}")

        except (json.JSONDecodeError, KeyError) as e:
            result["errors"].append(f"Invalid JSON format: {str(e)}")

        return result
