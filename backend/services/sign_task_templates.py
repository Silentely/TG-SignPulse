"""任务模板实体与引用同步。

模板以 JSON 文件持久化(``<workdir>/task_templates.json``),与签到任务配置的
存储风格一致,不引入数据库表。任务在 ``config.json`` 记录 ``template_id``;
更新模板时把模板的公共字段同步到所有引用它的任务,账号/凭据、``enabled``
等任务私有字段保持不变。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.pydantic_compat import model_validate
from backend.schemas.sign_task import SignTaskOut
from backend.services.sign_task_config_build import normalize_stored_task_fields
from backend.utils.atomic_io import (
    path_write_lock,
    read_json_safe,
    write_json_atomic,
)
from backend.utils.time import utc_now_iso_z_seconds

logger = logging.getLogger("backend.sign_task_templates")

TEMPLATE_FILE_NAME = "task_templates.json"
_TEMPLATE_FILE_VERSION = 1

TEMPLATE_SHARE_SCHEMA_VERSION = 1
TEMPLATE_SHARE_KIND = "tg-signpulse-task-template"
TEMPLATE_IMPORT_MAX_BYTES = 65536
TEMPLATE_MAX_NESTING_DEPTH = 16

# 允许通过模板分享导出的顶层公共字段白名单
TEMPLATE_SHARE_ALLOWED_TOP_FIELDS = frozenset(
    {
        "sign_at",
        "execution_mode",
        "range_start",
        "range_end",
        "random_seconds",
        "jitter_seconds",
        "sign_interval",
        "retry_count",
        "retry_interval",
        "max_retries",
        "timeout_seconds",
        "cooldown_seconds",
        "ai_enabled",
        "ai_vision_reasoning_effort",
        "tags",
        "chats",
        "actions",
        "listen_rules",
        "flow",
        "flow_graph",
        "flow_version",
        "execution_engine",
        "notification_enabled",
        "notify_on_success",
        "notify_on_failure",
        "stop_on_first_success",
        "description",
        "notes",
    }
)

# 任何层级都强制剔除/禁止导入的敏感与账号私有字段（小写匹配）
TEMPLATE_SENSITIVE_OR_PRIVATE_FIELDS = frozenset(
    {
        "bark_url",
        "custom_url",
        "webhook_url",
        "apprise_url",
        "apprise_urls",
        "continue_chat_id",
        "chat_id",
        "forward_chat_id",
        "target_chat_id",
        "source_chat_id",
        "account_name",
        "account_names",
        "last_run_account_name",
        "api_key",
        "api_hash",
        "api_id",
        "bot_token",
        "telegram_bot_token",
        "token",
        "access_token",
        "auth_token",
        "secret",
        "secret_token",
        "password",
        "passwd",
        "webdav_password",
        "server_chan_send_key",
        "configured_api_hash",
        "custom_api_hash",
        "feishu_webhook_url",
        "discord_webhook_url",
        "wecom_webhook_url",
        "dingtalk_webhook_url",
        "proxy",
        "proxy_url",
        "session_string",
        "phone",
        "phone_number",
        "template_id",
        "task_group_id",
        "last_run",
        "_version",
        "enabled",
    }
)

_REGEX_FIELD_KEYS = frozenset(
    {"regex", "pattern", "send_text_search_regex", "match_regex", "reply_regex"}
)

# 这些字段属于任务/账号自身,模板同步时绝不覆盖
TEMPLATE_PRIVATE_FIELDS = frozenset(
    {
        "name",
        "account_name",
        "account_names",
        "last_run_account_name",
        "task_group_id",
        "enabled",
        "last_run",
        "template_id",
        "_version",
    }
)


def _clean_template_id(value: Any) -> str:
    return str(value or "").strip()


def _normalize_template_fields(fields: Any) -> Dict[str, Any]:
    if not isinstance(fields, dict):
        return {}
    return {
        str(key): value
        for key, value in fields.items()
        if str(key) not in TEMPLATE_PRIVATE_FIELDS
    }


class TaskTemplateStore:
    """任务模板 JSON 存储。"""

    def __init__(self, workdir: Path | str):
        self.workdir = Path(workdir)
        self.path = self.workdir / TEMPLATE_FILE_NAME

    def _load(self) -> Dict[str, Any]:
        payload = read_json_safe(self.path, default=None)
        if not isinstance(payload, dict):
            return {"_version": _TEMPLATE_FILE_VERSION, "templates": {}}
        templates = payload.get("templates")
        if not isinstance(templates, dict):
            payload["templates"] = {}
        return payload

    def _save(self, payload: Dict[str, Any]) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, payload)

    def list_templates(self) -> List[Dict[str, Any]]:
        templates = self._load().get("templates") or {}
        items = [t for t in templates.values() if isinstance(t, dict)]
        return sorted(items, key=lambda item: str(item.get("name") or ""))

    def get_template(self, template_id: str) -> Optional[Dict[str, Any]]:
        template_id = _clean_template_id(template_id)
        template = (self._load().get("templates") or {}).get(template_id)
        return dict(template) if isinstance(template, dict) else None

    def create_template(
        self,
        *,
        name: str,
        fields: Optional[Dict[str, Any]] = None,
        description: str = "",
    ) -> Dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("模板名称不能为空")
        now = utc_now_iso_z_seconds()
        template = {
            "id": uuid.uuid4().hex,
            "name": clean_name,
            "description": str(description or "").strip(),
            "fields": _normalize_template_fields(fields),
            "created_at": now,
            "updated_at": now,
        }
        with path_write_lock(self.path):
            payload = self._load()
            payload.setdefault("templates", {})[template["id"]] = template
            self._save(payload)
        return dict(template)

    def update_template(
        self,
        template_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        fields: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        template_id = _clean_template_id(template_id)
        with path_write_lock(self.path):
            payload = self._load()
            templates = payload.setdefault("templates", {})
            existing = templates.get(template_id)
            if not isinstance(existing, dict):
                raise ValueError("模板不存在")

            updated = dict(existing)
            if name is not None:
                clean_name = str(name).strip()
                if not clean_name:
                    raise ValueError("模板名称不能为空")
                updated["name"] = clean_name
            if description is not None:
                updated["description"] = str(description).strip()
            if fields is not None:
                updated["fields"] = _normalize_template_fields(fields)
            updated["updated_at"] = utc_now_iso_z_seconds()

            templates[template_id] = updated
            self._save(payload)
        return dict(updated)


def list_tasks_using_template(svc: Any, template_id: str) -> List[Dict[str, Any]]:
    """列出引用指定模板的任务(仅摘要)。"""
    template_id = _clean_template_id(template_id)
    if not template_id:
        return []
    out: List[Dict[str, Any]] = []
    for task in svc.list_tasks(force_refresh=True):
        if not isinstance(task, dict):
            continue
        if _clean_template_id(task.get("template_id")) != template_id:
            continue
        out.append(
            {
                "name": str(task.get("name") or ""),
                "account_name": str(task.get("account_name") or ""),
                "account_names": list(task.get("account_names") or []),
                "enabled": bool(task.get("enabled", True)),
            }
        )
    return out


def sync_template_to_tasks(
    svc: Any,
    template: Dict[str, Any],
    *,
    warnings: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """把模板公共字段覆盖到所有引用它的任务,保留任务私有字段。"""
    template_id = _clean_template_id(template.get("id"))
    template_fields = _normalize_template_fields(template.get("fields"))
    if not template_id or not template_fields:
        return []

    synced: List[Dict[str, Any]] = []
    processed_paths: set[Path] = set()
    schedule_keys = ("execution_mode", "sign_at", "range_start", "jitter_seconds")

    for task in svc.list_tasks(force_refresh=True):
        if not isinstance(task, dict):
            continue
        if _clean_template_id(task.get("template_id")) != template_id:
            continue
        task_name = str(task.get("name") or "")
        account_name = str(task.get("account_name") or "")
        task_dir = svc._resolve_task_dir(task_name, account_name)
        if task_dir is None:
            continue
        config_file = (Path(task_dir) / "config.json").resolve()
        if not config_file.exists() or config_file in processed_paths:
            continue
        processed_paths.add(config_file)

        try:
            with path_write_lock(config_file):
                config = read_json_safe(config_file, default=None)
                if not isinstance(config, dict):
                    continue
                if _clean_template_id(config.get("template_id")) != template_id:
                    continue
                merged = {**config, **template_fields}
                if merged == config:
                    continue
                try:
                    normalized = normalize_stored_task_fields(merged)
                    model_validate(SignTaskOut, {"name": task_name, **normalized})
                except (TypeError, ValueError, OverflowError) as exc:
                    warning = (
                        f"任务 {account_name}/{task_name} 未同步：配置无效（{exc}）"
                    )
                    logger.warning("%s", warning)
                    if warnings is not None:
                        warnings.append(warning)
                    continue
                write_json_atomic(config_file, merged)

            effective_account = account_name or str(merged.get("account_name") or "")
            if effective_account:
                from backend.infrastructure.persistence import get_persistence_bridge

                get_persistence_bridge().sync_task_config(
                    effective_account, task_name, merged, source_path=config_file
                )

            synced.append({"name": task_name, "account_name": account_name})
            if any(config.get(k) != merged.get(k) for k in schedule_keys):
                if (
                    not _reschedule_task(merged, account_name, task_name)
                    and warnings is not None
                ):
                    warnings.append(
                        f"任务 {account_name}/{task_name} 已更新配置，但调度重排失败"
                    )
        except Exception as task_exc:
            logger.warning(
                "模板 %s 同步到任务 %s/%s 失败(忽略并继续): %s",
                template_id,
                account_name,
                task_name,
                task_exc,
            )
            if warnings is not None:
                warnings.append(f"任务 {account_name}/{task_name} 同步失败")

    if synced and hasattr(svc, "_refresh_tasks_cache_after_write"):
        svc._refresh_tasks_cache_after_write()
    return synced


def _reschedule_task(config: Dict[str, Any], account_name: str, task_name: str) -> bool:
    """模板可能改变 sign_at/模式,尽力同步调度;失败不影响配置写入。"""
    try:
        from backend.scheduler import add_or_update_sign_task_job, remove_sign_task_job
        from backend.services.sign_task_config_build import resolve_schedule_plan

        plan = resolve_schedule_plan(
            str(config.get("execution_mode") or "fixed"),
            sign_at=str(config.get("sign_at") or "08:00"),
            range_start=str(config.get("range_start") or ""),
        )
        if plan["should_schedule"]:
            add_or_update_sign_task_job(
                account_name,
                task_name,
                plan["trigger_cron"],
                enabled=bool(config.get("enabled", True)),
                jitter=int(config.get("jitter_seconds") or 0),
            )
        else:
            remove_sign_task_job(account_name, task_name)
        return True
    except Exception:
        logger.exception("模板更新后的任务重排失败: %s/%s", account_name, task_name)
        return False


def _sanitize_export_node(value: Any, *, depth: int = 0) -> Any:
    if depth > TEMPLATE_MAX_NESTING_DEPTH:
        return None
    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            if key.lower() in TEMPLATE_SENSITIVE_OR_PRIVATE_FIELDS:
                continue
            cleaned[key] = _sanitize_export_node(raw_val, depth=depth + 1)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_export_node(item, depth=depth + 1) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def export_template_payload(template: Dict[str, Any]) -> Dict[str, Any]:
    """按递归白名单脱敏导出任务模板，强制剔除嵌套敏感与账号私有字段。"""
    raw_fields = template.get("fields")
    sanitized_fields: Dict[str, Any] = {}
    if isinstance(raw_fields, dict):
        for raw_key, raw_val in raw_fields.items():
            key = str(raw_key)
            if (
                key in TEMPLATE_SHARE_ALLOWED_TOP_FIELDS
                and key.lower() not in TEMPLATE_SENSITIVE_OR_PRIVATE_FIELDS
            ):
                sanitized_fields[key] = _sanitize_export_node(raw_val, depth=1)

    return {
        "schema_version": TEMPLATE_SHARE_SCHEMA_VERSION,
        "kind": TEMPLATE_SHARE_KIND,
        "name": str(template.get("name") or "").strip(),
        "description": str(template.get("description") or "").strip(),
        "fields": sanitized_fields,
    }


def _validate_regex_value(pattern: Any, *, path: str) -> None:
    if pattern is None or pattern == "":
        return
    if not isinstance(pattern, str):
        raise ValueError(f"字段 {path} 必须为字符串类型的正则表达式")
    if len(pattern) > 512:
        raise ValueError(f"字段 {path} 正则长度超过上限 (512)")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"字段 {path} 正则语法无效: {exc}") from exc

    from tg_signer.utils import is_unsafe_keyword_regex

    if is_unsafe_keyword_regex(pattern):
        raise ValueError(f"字段 {path} 正则存在灾难性回溯风险(ReDoS): '{pattern}'")


def _validate_import_node(value: Any, *, depth: int, path: str) -> Any:
    if depth > TEMPLATE_MAX_NESTING_DEPTH:
        raise ValueError(f"模板字段嵌套深度超过上限 ({TEMPLATE_MAX_NESTING_DEPTH})")

    if isinstance(value, dict):
        cleaned: Dict[str, Any] = {}
        match_mode = str(value.get("match_mode") or value.get("rule") or "").lower()
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            key_lower = key.lower()
            if key in ("__proto__", "constructor", "prototype"):
                raise ValueError(f"模板包含非法键名: {path}.{key}")
            if key_lower in TEMPLATE_SENSITIVE_OR_PRIVATE_FIELDS:
                raise ValueError(f"导入模板不得包含敏感或私有字段: {path}.{key}")
            if key_lower in _REGEX_FIELD_KEYS:
                _validate_regex_value(raw_val, path=f"{path}.{key}")
            if key_lower == "keywords" and match_mode == "regex":
                if isinstance(raw_val, list):
                    for idx, item in enumerate(raw_val):
                        _validate_regex_value(item, path=f"{path}.keywords[{idx}]")
                elif isinstance(raw_val, str):
                    _validate_regex_value(raw_val, path=f"{path}.keywords")
            cleaned[key] = _validate_import_node(
                raw_val, depth=depth + 1, path=f"{path}.{key}"
            )
        return cleaned

    if isinstance(value, list):
        if len(value) > 500:
            raise ValueError(f"字段 {path} 列表长度超过上限 (500)")
        return [
            _validate_import_node(item, depth=depth + 1, path=f"{path}[{idx}]")
            for idx, item in enumerate(value)
        ]

    if value is None or isinstance(value, (bool, int, float, str)):
        return value

    raise ValueError(f"字段 {path} 包含不支持的数据类型")


def validate_and_normalize_import_payload(
    raw_payload: Dict[str, Any],
) -> Dict[str, Any]:
    """严格校验导入模板 JSON（大小、schema、未知字段、嵌套动作与 ReDoS 正则）。"""
    if not isinstance(raw_payload, dict):
        raise ValueError("导入载荷必须是 JSON 对象")

    serialized = json.dumps(raw_payload, ensure_ascii=False).encode("utf-8")
    if len(serialized) > TEMPLATE_IMPORT_MAX_BYTES:
        raise ValueError(
            f"模板载荷过大（{len(serialized)} bytes），上限为 {TEMPLATE_IMPORT_MAX_BYTES} bytes"
        )

    allowed_envelope_keys = {"schema_version", "kind", "name", "description", "fields"}
    unknown_top = set(raw_payload.keys()) - allowed_envelope_keys
    if unknown_top:
        raise ValueError(f"导入载荷包含未知顶层字段: {', '.join(sorted(unknown_top))}")

    if raw_payload.get("schema_version") != TEMPLATE_SHARE_SCHEMA_VERSION:
        raise ValueError(
            f"不支持的模板 schema_version: {raw_payload.get('schema_version')!r}"
        )
    if raw_payload.get("kind") != TEMPLATE_SHARE_KIND:
        raise ValueError(f"不支持的模板 kind: {raw_payload.get('kind')!r}")

    name = str(raw_payload.get("name") or "").strip()
    if not name or len(name) > 128:
        raise ValueError("模板名称不能为空且长度不能超过 128 个字符")

    description = raw_payload.get("description", "")
    if not isinstance(description, str) or len(description) > 1000:
        raise ValueError("模板描述必须是字符串且长度不能超过 1000 个字符")

    raw_fields = raw_payload.get("fields")
    if not isinstance(raw_fields, dict):
        raise ValueError("模板 fields 必须是 JSON 对象")

    validated_fields: Dict[str, Any] = {}
    for raw_key, raw_val in raw_fields.items():
        key = str(raw_key)
        if key not in TEMPLATE_SHARE_ALLOWED_TOP_FIELDS:
            raise ValueError(f"模板 fields 包含未知或不支持的字段: {key}")
        if key.lower() in TEMPLATE_SENSITIVE_OR_PRIVATE_FIELDS:
            raise ValueError(f"模板 fields 不得包含敏感或私有字段: {key}")
        validated_fields[key] = _validate_import_node(
            raw_val, depth=1, path=f"fields.{key}"
        )

    # 校验 chats / actions 基础结构
    chats = validated_fields.get("chats")
    if chats is not None:
        if not isinstance(chats, list):
            raise ValueError("fields.chats 必须是列表")
        for c_idx, chat in enumerate(chats):
            if not isinstance(chat, dict):
                raise ValueError(f"fields.chats[{c_idx}] 必须是对象")
            actions = chat.get("actions")
            if actions is not None:
                if not isinstance(actions, list):
                    raise ValueError(f"fields.chats[{c_idx}].actions 必须是列表")
                for a_idx, act in enumerate(actions):
                    if not isinstance(act, dict):
                        raise ValueError(
                            f"fields.chats[{c_idx}].actions[{a_idx}] 必须是对象"
                        )
                    if "action" in act and not isinstance(act["action"], (int, str)):
                        raise ValueError(
                            f"fields.chats[{c_idx}].actions[{a_idx}].action 类型无效"
                        )

    return {
        "name": name,
        "description": description.strip(),
        "fields": validated_fields,
    }
