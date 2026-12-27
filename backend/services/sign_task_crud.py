"""
签到任务 CRUD（从 SignTaskService 抽出的 Mixin）

含 create / clone / update / rename_account / delete。
门面 SignTaskService 继承本 Mixin，保持公开 API 不变。
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.services.persistence_diagnostics import (
    record_task_deletion_replay_result,
    record_task_deletion_sibling_strip_failure,
    record_task_deletion_verify_failure,
)
from backend.services.sign_task_config_inspect import (
    validate_chats_regex_safety as _validate_chats_regex_safety,
)
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.task_config_io import (
    deletion_intent_path,
    locked_task_paths,
    task_group_write_lock,
)
from backend.utils.atomic_io import (
    path_write_lock,
    read_json_safe,
    write_json_atomic,
)
from backend.utils.names import validate_storage_name
from backend.utils.time import utc_now_iso
from tg_signer.atomic_io import ensure_private_dir


def rebuild_index_from_history_files(run_history_dir: Path) -> int:
    """向后兼容存根：委托给 SignTaskHistoryStore.rebuild_index()。"""
    return SignTaskHistoryStore(run_history_dir).rebuild_index()


_logger = logging.getLogger("backend.sign_task_crud")


class TaskAlreadyExists(ValueError):
    """A requested account already has this task."""


def _validate_chats_workflow(
    chats: Optional[List[Dict[str, Any]]],
    task_engine: Optional[str] = None,
) -> None:
    """写入前校验 chats 的 actions/steps/flow_graph 互斥、工作流拓扑与引擎生命周期。

    判据与运行时一致：
    1. 校验 SignChatV3（含 actions 列表非空及互斥）；
    2. 若包含高级流程图（flow_graph / FlowStepConfig），前置建图并校验完整拓扑与总节点预算；
    3. 调用 resolve_execution_engine 前置拦截「高级流程强配 execution_engine='v3'」冲突；
    违反时抛 WorkflowConfigError（ValueError 子类），由路由层转成 400。
    """
    if not chats:
        return
    from tg_signer.config import FlowStepConfig, SignChatV3, WorkflowConfigError
    from tg_signer.core.flow_normalizer import GraphValidationError
    from tg_signer.core.flow_routing import resolve_execution_engine

    validator = getattr(SignChatV3, "model_validate", None) or getattr(
        SignChatV3, "parse_obj", None
    )
    task_budget = {"total_nodes": 0}
    for idx, chat in enumerate(chats):
        if not isinstance(chat, dict):
            continue
        actions = chat.get("actions")
        steps = chat.get("steps")
        flow_graph = chat.get("flow_graph")
        sources_count = sum(
            1
            for flag in (actions is not None, steps is not None, flow_graph is not None)
            if flag
        )
        if sources_count != 1:
            raise WorkflowConfigError(
                f"chats[{idx}] actions、steps、flow_graph 互斥，必须且只能配置其中之一"
            )
        if actions is not None and len(actions) == 0:
            raise WorkflowConfigError(f"chats[{idx}] actions 列表不能为空")

        try:
            if validator is not None:
                chat_obj = validator(chat)
            else:
                chat_obj = SignChatV3(**chat)
        except WorkflowConfigError:
            raise
        except Exception as exc:
            raise WorkflowConfigError(f"chats[{idx}] 工作流配置无效: {exc}") from exc

        try:
            has_flow = chat_obj.flow_graph is not None or any(
                isinstance(s, FlowStepConfig) for s in (chat_obj.steps or [])
            )
            if has_flow:
                # 1. 统一编译并校验拓扑与跨 chat 节点预算
                from tg_signer.core.flow_models import ExecutionGraph

                ExecutionGraph.compile(chat_obj, budget=task_budget)
                # 2. 前置引擎路由冲突校验（拦截高级图强配 v3 导致后续运行时报错）
                resolve_execution_engine(chat_obj, task_engine=task_engine)
        except GraphValidationError as exc:
            raise WorkflowConfigError(
                f"chats[{idx}] 工作流图结构校验失败: {exc}"
            ) from exc
        except WorkflowConfigError:
            raise
        except ValueError as exc:
            raise WorkflowConfigError(
                f"chats[{idx}] 工作流引擎配置冲突: {exc}"
            ) from exc
        except Exception as exc:
            raise WorkflowConfigError(
                f"chats[{idx}] 工作流图结构校验失败: {exc}"
            ) from exc


class SignTaskCrudMixin:
    def _validate_task_chain(
        self,
        account_names: List[str],
        task_name: str,
        next_task_name: Optional[str],
    ) -> None:
        if not next_task_name or not str(next_task_name).strip():
            return
        next_task = str(next_task_name).strip()
        if next_task == task_name:
            raise ValueError(f"任务链不能直接自调用: {task_name} -> {next_task}")

        for acc in account_names:
            if not acc or acc == "*":
                continue
            visited = [task_name]
            curr = next_task
            depth = 0
            while curr and depth < 20:
                if curr in visited:
                    chain_str = " -> ".join(visited + [curr])
                    raise ValueError(f"账号 {acc} 下任务链存在循环引用: {chain_str}")
                visited.append(curr)
                cfg = self.get_task(curr, account_name=acc)
                if not cfg:
                    break
                curr = str(cfg.get("next_task_on_success") or "").strip()
                depth += 1

    """依赖 SignTaskService 实例属性：signs_dir, run_history_dir 及各类 helper。"""

    def record_wildcard_removed(
        self,
        account_name: str,
        task_name: str,
        *,
        parent_task_id: str = "",
        parent_revision: int = 1,
        raise_on_error: bool = False,
    ) -> None:
        pass

    def clear_wildcard_removed(self, account_name: str, task_name: str) -> None:
        pass

    def is_wildcard_removed(self, account_name: str, task_name: str) -> bool:
        return False

    def resolve_task_config_path(self, *, account_name: str, task_name: str) -> Path:
        """安全解析并归属校验任务的真实 config.json 路径"""
        validate_storage_name(task_name, field_name="任务名")
        task_dir = self._resolve_task_dir(task_name, account_name)
        return task_dir / "config.json"

    def toggle_task_enabled(
        self, *, account_name: str, task_name: str
    ) -> dict[str, Any]:
        """以请求副本为准，翻转同组现存配置的启停状态。"""
        account_name = validate_storage_name(account_name, field_name="account_name")
        task_name = validate_storage_name(task_name, field_name="task_name")
        with task_group_write_lock(self.signs_dir, task_name):
            return self._toggle_task_group_enabled(account_name, task_name)

    def _toggle_task_group_enabled(
        self, account_name: str, task_name: str
    ) -> dict[str, Any]:
        from backend.infrastructure.persistence import get_persistence_bridge
        from backend.scheduler import add_or_update_sign_task_job, remove_sign_task_job
        from backend.services.sign_task_config_build import resolve_schedule_plan
        from backend.services.task_config_io import (
            TaskConfigConflict,
            locked_task_paths,
        )

        def group_identity(
            config: dict[str, Any], account: str
        ) -> tuple[str, list[str]]:
            return (
                str(config.get("task_group_id") or "").strip(),
                self._normalize_account_names(config.get("account_names"), account),
            )

        related = self._find_related_task_infos(
            task_name, account_name, include_wildcard_remnants=False, force_refresh=True
        )
        identities = {
            item["account_name"]: group_identity(item, item["account_name"])
            for item in related
        }
        # Only visit existing copies. Re-expanding the account selector here could
        # recreate deleted wildcard copies or touch unrelated tasks with the same name.
        paths = {
            account: self.resolve_task_config_path(
                account_name=account, task_name=task_name
            )
            for account in dict.fromkeys([account_name, *identities])
        }
        with locked_task_paths(paths.values()):
            originals = {}
            for account, path in paths.items():
                config = read_json_safe(path)
                if not isinstance(config, dict):
                    raise ValueError(f"TASK_CONFIG_CORRUPTED: {path}")
                if (
                    account in identities
                    and group_identity(config, account) != identities[account]
                ):
                    raise TaskConfigConflict("TASK_CONFIG_CHANGED")
                _validate_chats_workflow(
                    config.get("chats", []), task_engine=config.get("execution_engine")
                )
                _validate_chats_regex_safety(config.get("chats"))
                originals[account] = config

            enabled = not originals[account_name].get("enabled", True)
            written = []
            try:
                for account, path in paths.items():
                    write_json_atomic(path, {**originals[account], "enabled": enabled})
                    written.append(account)
            except OSError:
                for account in reversed(written):
                    try:
                        write_json_atomic(paths[account], originals[account])
                    except OSError:
                        _logger.exception(
                            "任务 %s/%s 启停配置回滚失败", account, task_name
                        )
                self.invalidate_tasks_cache(account_name=account_name)
                raise

            self.invalidate_tasks_cache(account_name=account_name)
            bridge = get_persistence_bridge()
            for account, config in originals.items():
                bridge.sync_task_config(
                    account,
                    task_name,
                    {**config, "enabled": enabled},
                    source_path=paths[account],
                )
                try:
                    plan = resolve_schedule_plan(
                        str(config.get("execution_mode") or "fixed"),
                        sign_at=str(config.get("sign_at") or ""),
                        range_start=str(config.get("range_start") or ""),
                    )
                    if plan["should_schedule"]:
                        add_or_update_sign_task_job(
                            account,
                            task_name,
                            plan["trigger_cron"],
                            enabled=enabled,
                            jitter=config.get("jitter_seconds", 0),
                        )
                    else:
                        remove_sign_task_job(account, task_name)
                except Exception as exc:
                    _logger.warning(
                        "任务 %s/%s 状态翻转后调度更新失败: %s", account, task_name, exc
                    )
                if not enabled:
                    # 停用后不再补跑已入队的作业（执行入口也会二次复查 enabled 兜底）。
                    try:
                        from backend.services import execution_queue_runtime

                        execution_queue_runtime.cancel_queued_for_task(
                            account, task_name, reason="task_disabled"
                        )
                    except Exception as exc:
                        _logger.warning(
                            "任务 %s/%s 停用后取消队列作业失败: %s",
                            account,
                            task_name,
                            exc,
                        )

            return self.get_task(task_name, account_name=account_name) or {
                **originals[account_name],
                "enabled": enabled,
                "name": task_name,
                "account_name": account_name,
            }

    def apply_semantic_patch(
        self,
        *,
        account_name: str,
        task_name: str,
        expected_revision: str,
        patch: dict[str, Any],
    ) -> dict[str, Any]:
        """在单写事务与 revision 强校验下应用规则建议补丁"""
        config_path = self.resolve_task_config_path(
            account_name=account_name, task_name=task_name
        )
        from backend.services.semantic.suggestions import apply_checked_patch
        from backend.services.task_config_io import update_task_config

        def _transform(current: dict[str, Any]) -> dict[str, Any]:
            return apply_checked_patch(current, patch)

        def _validate(cfg: dict[str, Any]) -> None:
            _validate_chats_workflow(
                cfg.get("chats") or [],
                task_engine=cfg.get("execution_engine"),
            )

        updated = update_task_config(
            config_path,
            _transform,
            validate=_validate,
            expected_revision=expected_revision,
        )
        self.invalidate_tasks_cache(account_name=account_name)

        from backend.infrastructure.persistence import get_persistence_bridge

        get_persistence_bridge().sync_task_config(
            account_name, task_name, updated, source_path=config_path
        )

        if hasattr(self, "get_task") and callable(self.get_task):
            task_info = self.get_task(task_name, account_name=account_name)
            if task_info:
                return task_info

        return {**updated, "name": task_name, "account_name": account_name}

    def create_task(
        self,
        task_name: str,
        sign_at: str,
        chats: List[Dict[str, Any]],
        random_seconds: int = 0,
        jitter_seconds: int = 0,
        sign_interval: Optional[int] = None,
        account_name: str = "",
        account_names: Optional[List[str]] = None,
        execution_mode: str = "fixed",
        range_start: str = "",
        range_end: str = "",
        notify_on_failure: bool = True,
        notify_on_success: bool = True,
        notify_channel_ids: Optional[List[str]] = None,
        retry_count: Optional[int] = None,
        tags: Optional[List[str]] = None,
        adaptive_schedule_enabled: bool = False,
        adaptive_schedule_patterns: Optional[List[str]] = None,
        adaptive_schedule_padding_seconds: int = 30,
        next_task_on_success: Optional[str] = None,
        next_task_delay_seconds: Optional[float] = None,
        execution_engine: Optional[str] = None,
        template_id: str = "",
        metric_rules: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Create a sign task that can be shared by multiple accounts."""
        from backend.services.config import get_config_service

        task_name = validate_storage_name(task_name, field_name="task_name")
        _validate_chats_regex_safety(chats)
        _validate_chats_workflow(chats, task_engine=execution_engine)
        target_accounts = self._normalize_account_names(account_names, account_name)
        if not target_accounts:
            raise ValueError("必须指定至少一个账号名称")

        self._validate_task_chain(target_accounts, task_name, next_task_on_success)
        # Preserve the original list (may contain "*") for config storage
        stored_account_names = list(target_accounts)
        # Expand wildcard for actual directory creation and scheduling
        target_accounts = self._expand_account_names(target_accounts)
        if not target_accounts:
            raise ValueError("没有可用的账号")

        if sign_interval is None:
            config_service = get_config_service()
            global_settings = config_service.get_global_settings()
            sign_interval = global_settings.get("sign_interval")

        if sign_interval is None:
            sign_interval = 1

        from backend.services.sign_task_config_build import (
            build_sign_task_config,
            create_task_group_id,
            normalize_task_tags,
            pick_task_write_response,
            resolve_schedule_plan,
        )

        # 先校验标签，再创建目录，避免非法输入留下半成品任务目录。
        tags = normalize_task_tags(tags)

        task_group_id = create_task_group_id(len(target_accounts))
        schedule_plan = resolve_schedule_plan(
            execution_mode, sign_at=sign_at, range_start=range_start
        )
        should_schedule = schedule_plan["should_schedule"]
        trigger_cron = schedule_plan["trigger_cron"]

        configs = {}
        for current_account in target_accounts:
            config = build_sign_task_config(
                account_name=current_account,
                account_names=stored_account_names,
                task_group_id=task_group_id,
                sign_at=sign_at,
                random_seconds=random_seconds,
                jitter_seconds=jitter_seconds,
                sign_interval=int(sign_interval),
                chats=chats,
                execution_mode=execution_mode,
                range_start=range_start,
                range_end=range_end,
                notify_on_failure=notify_on_failure,
                notify_on_success=notify_on_success,
                notify_channel_ids=notify_channel_ids,
                retry_count=retry_count if retry_count is not None else 3,
                enabled=True,
                tags=tags,
                adaptive_schedule_enabled=adaptive_schedule_enabled,
                adaptive_schedule_patterns=adaptive_schedule_patterns,
                adaptive_schedule_padding_seconds=adaptive_schedule_padding_seconds,
                next_task_on_success=next_task_on_success,
                next_task_delay_seconds=next_task_delay_seconds,
                execution_engine=execution_engine,
                template_id=template_id,
                metric_rules=metric_rules,
            )

            configs[current_account] = config

        from backend.infrastructure.persistence import get_persistence_bridge

        paths = {
            acc: self.signs_dir / acc / task_name / "config.json" for acc in configs
        }
        legacy_path = self.signs_dir / task_name / "config.json"
        with (
            task_group_write_lock(self.signs_dir, task_name),
            locked_task_paths((legacy_path, *paths.values())),
        ):
            # 删除重放仍按名称移除目录，意图清除前禁止复用该名称。
            if deletion_intent_path(self.signs_dir, task_name).exists() or any(
                path.exists() for path in paths.values()
            ):
                raise TaskAlreadyExists("TASK_ALREADY_EXISTS")
            if legacy_path.exists():
                legacy_config = read_json_safe(legacy_path, default=None)
                legacy_owner = (
                    self._infer_account_name(legacy_config, legacy_path.parent)
                    if isinstance(legacy_config, dict)
                    else ""
                )
                if not legacy_owner or legacy_owner in paths:
                    raise TaskAlreadyExists("TASK_ALREADY_EXISTS")
            for current_account, config in configs.items():
                write_json_atomic(paths[current_account], config)
                # 重新创建即视为用户显式恢复该账号副本，清除此前的删除记录
                self.clear_wildcard_removed(current_account, task_name)
                get_persistence_bridge().sync_task_config(
                    current_account,
                    task_name,
                    config,
                    source_path=paths[current_account],
                )

        written_infos = [
            info
            for current_account in target_accounts
            if (info := self._load_task_config(paths[current_account].parent))
            is not None
        ]
        self._refresh_tasks_cache_after_write(updated_tasks=written_infos or None)

        warnings: list[str] = []
        try:
            from backend.scheduler import (
                add_or_update_sign_task_job,
                remove_sign_task_job,
            )

            for current_account in target_accounts:
                if should_schedule:
                    add_or_update_sign_task_job(
                        current_account,
                        task_name,
                        trigger_cron,
                        enabled=True,
                        jitter=jitter_seconds,
                    )
                else:
                    remove_sign_task_job(current_account, task_name)
        except Exception as e:
            warning_msg = f"任务 {task_name} 已保存但调度注册失败: {e}"
            _logger.warning(warning_msg)
            warnings.append(warning_msg)

        related = (
            written_infos
            if written_infos and len(written_infos) == len(target_accounts)
            else self._find_related_task_infos(task_name, target_accounts[0])
        )
        result = pick_task_write_response(
            related,
            target_accounts=target_accounts,
            aggregate_fn=self._aggregate_tasks,
            get_task_fn=lambda acc: self.get_task(task_name, account_name=acc),
            not_found_message=f"任务 {task_name} 创建后无法读取",
        )
        if warnings:
            result = {**result, "warnings": warnings}
        return result

    def clone_task(
        self,
        task_name: str,
        new_name: str,
        account_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """克隆签到任务为新名称（清除运行时字段）。"""
        new_name = validate_storage_name(new_name, field_name="new_name")
        src = self.get_task(task_name, account_name=account_name)
        if not src:
            raise ValueError("源任务不存在")
        # 任一账号目录下已存在同名任务则拒绝，避免 create 静默覆盖
        if self._find_related_task_infos(new_name):
            raise ValueError("目标任务名已存在")

        chats = src.get("chats") or []
        if not isinstance(chats, list):
            chats = []
        account_names = src.get("account_names") or []
        if not isinstance(account_names, list):
            account_names = []
        primary = (
            account_name
            or src.get("account_name")
            or (account_names[0] if account_names else "")
        )
        if not primary and not account_names:
            raise ValueError("源任务缺少账号信息，无法克隆")
        try:
            random_seconds = int(src.get("random_seconds") or 0)
        except (TypeError, ValueError):
            random_seconds = 0
        return self.create_task(
            task_name=new_name,
            sign_at=str(src.get("sign_at") or "08:00"),
            chats=[dict(c) for c in chats if isinstance(c, dict)],
            random_seconds=random_seconds,
            jitter_seconds=int(src.get("jitter_seconds", 0) or 0),
            sign_interval=src.get("sign_interval"),
            account_name=str(primary or ""),
            account_names=list(account_names) if account_names else [str(primary)],
            execution_mode=str(src.get("execution_mode") or "fixed"),
            range_start=str(src.get("range_start") or ""),
            range_end=str(src.get("range_end") or ""),
            notify_on_failure=bool(src.get("notify_on_failure", True)),
            notify_on_success=bool(src.get("notify_on_success", True)),
            notify_channel_ids=list(src.get("notify_channel_ids"))
            if isinstance(src.get("notify_channel_ids"), list)
            else None,
            retry_count=src.get("retry_count"),
            tags=list(src.get("tags") or []),
            adaptive_schedule_enabled=bool(src.get("adaptive_schedule_enabled", False)),
            adaptive_schedule_patterns=list(
                src.get("adaptive_schedule_patterns") or []
            ),
            adaptive_schedule_padding_seconds=int(
                src.get("adaptive_schedule_padding_seconds", 30) or 30
            ),
            next_task_on_success=str(src.get("next_task_on_success") or "").strip(),
            next_task_delay_seconds=float(
                src.get("next_task_delay_seconds", 2.0)
                if src.get("next_task_delay_seconds") is not None
                else 2.0
            ),
            execution_engine=src.get("execution_engine"),
            template_id=str(src.get("template_id") or ""),
            metric_rules=list(src.get("metric_rules"))
            if isinstance(src.get("metric_rules"), list)
            else None,
        )

    def update_task(
        self, task_name: str, *args, field_mask=None, revision=None, **kwargs
    ):
        """Apply masked edits under the same locks as the revision comparison."""
        from backend.services.sign_task_config_build import _DEFAULT_TASK_FIELDS
        from backend.services.task_config_io import (
            TaskConfigConflict,
            locked_task_paths,
        )
        from tg_signer.semantic.models import config_revision

        task_name = validate_storage_name(task_name, field_name="task_name")
        if kwargs.get("account_name") == "*":
            kwargs["account_name"] = None
        if field_mask is not None:
            allowed = set(_DEFAULT_TASK_FIELDS) | {"account_names"}
            if not set(field_mask) <= allowed:
                raise ValueError("TASK_UPDATE_INVALID_FIELD_MASK")
            if not revision:
                raise ValueError("TASK_UPDATE_REVISION_REQUIRED")
            if args:
                raise ValueError("Masked updates require named arguments")
            nullable_fields = {"next_task_on_success", "next_task_delay_seconds"}
            for field in field_mask:
                if field not in kwargs or (
                    kwargs[field] is None and field not in nullable_fields
                ):
                    raise ValueError(f"TASK_UPDATE_MASK_VALUE_REQUIRED: {field}")
            kwargs = {
                key: value
                for key, value in kwargs.items()
                if key in field_mask or key == "account_name"
            }

        account = kwargs.get("account_name")
        related = self._find_related_task_infos(task_name, account)
        paths = []
        for item in related:
            task_dir = self._resolve_task_dir(task_name, item.get("account_name"))
            if task_dir is not None:
                paths.append(task_dir / "config.json")
        if kwargs.get("account_names") is not None:
            targets = self._expand_account_names(
                self._normalize_account_names(kwargs["account_names"])
            )
            paths.extend(
                self.signs_dir / target / task_name / "config.json"
                for target in targets
            )
        with task_group_write_lock(self.signs_dir, task_name), locked_task_paths(paths):
            if deletion_intent_path(self.signs_dir, task_name).exists():
                raise TaskConfigConflict("TASK_CONFIG_CHANGED")
            if revision is not None:
                primary_dir = self._resolve_task_dir(task_name, account)
                if primary_dir is None:
                    raise TaskConfigConflict("TASK_CONFIG_CHANGED")
                primary = primary_dir / "config.json"
                current = read_json_safe(primary)
                if (
                    not isinstance(current, dict)
                    or config_revision(current) != revision
                ):
                    raise TaskConfigConflict("TASK_CONFIG_CHANGED")
            return self._update_task_impl(
                task_name, *args, _field_mask=field_mask, **kwargs
            )

    def _update_task_impl(
        self,
        task_name: str,
        sign_at: Optional[str] = None,
        chats: Optional[List[Dict[str, Any]]] = None,
        random_seconds: Optional[int] = None,
        jitter_seconds: Optional[int] = None,
        sign_interval: Optional[int] = None,
        account_name: Optional[str] = None,
        account_names: Optional[List[str]] = None,
        execution_mode: Optional[str] = None,
        range_start: Optional[str] = None,
        range_end: Optional[str] = None,
        notify_on_failure: Optional[bool] = None,
        notify_on_success: Optional[bool] = None,
        notify_channel_ids: Optional[List[str]] = None,
        retry_count: Optional[int] = None,
        enabled: Optional[bool] = None,
        tags: Optional[List[str]] = None,
        adaptive_schedule_enabled: Optional[bool] = None,
        adaptive_schedule_patterns: Optional[List[str]] = None,
        adaptive_schedule_padding_seconds: Optional[int] = None,
        next_task_on_success: Optional[str] = None,
        next_task_delay_seconds: Optional[float] = None,
        execution_engine: Optional[str] = None,
        template_id: Optional[str] = None,
        metric_rules: Optional[List[Dict[str, Any]]] = None,
        _field_mask: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Update one task and fan out the config to all linked accounts."""
        task_name = validate_storage_name(task_name, field_name="task_name")
        # 仅在调用方显式提供 chats 时校验；None 表示沿用已落盘配置
        if chats is not None:
            _validate_chats_regex_safety(chats)
            _validate_chats_workflow(chats, task_engine=execution_engine)

        # Normalize account_name: skip wildcard, resolve to real account
        if account_name == "*":
            account_name = None

        existing = self.get_task(
            task_name,
            account_name=account_name,
            aggregate=account_name is None,
        )
        related_tasks = self._find_related_task_infos(task_name, account_name)
        if not existing or not related_tasks:
            raise ValueError(f"任务 {task_name} 不存在")

        source_dir = self._resolve_task_dir(task_name, account_name)
        source_config = (
            read_json_safe(source_dir / "config.json", default={}) if source_dir else {}
        )

        warnings: list[str] = []
        existing_accounts = self._normalize_account_names(
            existing.get("account_names"), existing.get("account_name")
        )
        target_accounts = (
            self._normalize_account_names(account_names)
            if account_names is not None
            else existing_accounts
        )
        if not target_accounts:
            raise ValueError("任务至少需要保留一个账号")

        # Preserve original list (may contain "*") for config storage
        stored_account_names = list(target_accounts)
        # Expand wildcard "*" to actual account names for directory creation
        target_accounts = self._expand_account_names(target_accounts)
        if not target_accounts:
            raise ValueError("没有可用的账号")
        # Also expand existing_accounts for proper diff calculation
        existing_accounts = self._expand_account_names(existing_accounts)
        effective_next_task = (
            next_task_on_success
            if next_task_on_success is not None
            else existing.get("next_task_on_success")
        )
        self._validate_task_chain(target_accounts, task_name, effective_next_task)

        from backend.services.sign_task_config_build import (
            build_sign_task_config,
            last_run_map_from_related,
            next_task_group_id,
            pick_task_write_response,
            removed_accounts_diff,
            resolve_schedule_plan,
            resolve_update_field_values,
        )

        next_group_id = next_task_group_id(
            str(existing.get("task_group_id") or ""),
            len(target_accounts),
        )
        fields = resolve_update_field_values(
            existing,
            sign_at=sign_at,
            chats=chats,
            random_seconds=random_seconds,
            jitter_seconds=jitter_seconds,
            sign_interval=sign_interval,
            execution_mode=execution_mode,
            range_start=range_start,
            range_end=range_end,
            notify_on_failure=notify_on_failure,
            notify_on_success=notify_on_success,
            notify_channel_ids=notify_channel_ids,
            retry_count=retry_count,
            enabled=enabled,
            tags=tags,
            adaptive_schedule_enabled=adaptive_schedule_enabled,
            adaptive_schedule_patterns=adaptive_schedule_patterns,
            adaptive_schedule_padding_seconds=adaptive_schedule_padding_seconds,
            next_task_on_success=next_task_on_success,
            next_task_delay_seconds=next_task_delay_seconds,
            execution_engine=execution_engine,
            template_id=template_id,
            metric_rules=metric_rules,
        )
        if _field_mask:
            if "next_task_on_success" in _field_mask and next_task_on_success is None:
                fields["next_task_on_success"] = ""
            if (
                "next_task_delay_seconds" in _field_mask
                and next_task_delay_seconds is None
            ):
                fields["next_task_delay_seconds"] = 2.0
        next_sign_at = fields["sign_at"]
        next_random_seconds = fields["random_seconds"]
        next_jitter_seconds = fields["jitter_seconds"]
        next_sign_interval = fields["sign_interval"]
        next_chats = fields["chats"]
        next_execution_mode = fields["execution_mode"]
        next_range_start = fields["range_start"]
        next_range_end = fields["range_end"]
        next_notify_on_failure = fields["notify_on_failure"]
        next_notify_on_success = fields["notify_on_success"]
        next_notify_channel_ids = fields["notify_channel_ids"]
        next_enabled = fields["enabled"]
        next_retry_count = fields["retry_count"]
        next_tags = fields["tags"]
        next_adaptive_schedule_enabled = fields["adaptive_schedule_enabled"]
        next_adaptive_schedule_patterns = fields["adaptive_schedule_patterns"]
        next_adaptive_schedule_padding_seconds = fields[
            "adaptive_schedule_padding_seconds"
        ]
        next_next_task_on_success = fields.get("next_task_on_success", "")
        next_next_task_delay_seconds = fields.get("next_task_delay_seconds", 2.0)
        next_execution_engine = fields.get("execution_engine")
        next_template_id = fields.get("template_id", "")
        next_metric_rules = fields.get("metric_rules") or []
        # 校验最终合并后的 chats 与 execution_engine，确保沿用已有 chats 但将引擎改回 v3 时被前置拦截
        _validate_chats_workflow(next_chats, task_engine=next_execution_engine)
        schedule_plan = resolve_schedule_plan(
            next_execution_mode,
            sign_at=next_sign_at,
            range_start=next_range_start,
        )
        should_schedule = schedule_plan["should_schedule"]
        trigger_cron = schedule_plan["trigger_cron"]

        existing_dirs = dict(self._iter_task_dirs(task_name, existing_accounts))
        existing_last_run_map = last_run_map_from_related(related_tasks)
        removed_accounts = removed_accounts_diff(existing_accounts, target_accounts)

        from backend.scheduler import add_or_update_sign_task_job, remove_sign_task_job

        for removed_account in removed_accounts:
            removed_dir = existing_dirs.get(removed_account)
            if removed_dir and removed_dir.exists():
                shutil.rmtree(removed_dir)
            remove_sign_task_job(removed_account, task_name)
            self._cancel_and_clean_runtime_state(removed_account, task_name)
            from backend.infrastructure.persistence import get_persistence_bridge

            get_persistence_bridge().delete_task_config(removed_account, task_name)

        for current_account in target_accounts:
            desired_dir = self.signs_dir / current_account / task_name
            desired_dir.mkdir(parents=True, exist_ok=True)

            config = build_sign_task_config(
                account_name=current_account,
                account_names=stored_account_names,
                task_group_id=next_group_id,
                sign_at=next_sign_at,
                random_seconds=next_random_seconds,
                jitter_seconds=next_jitter_seconds,
                sign_interval=next_sign_interval,
                chats=next_chats,
                execution_mode=next_execution_mode,
                range_start=next_range_start,
                range_end=next_range_end,
                notify_on_failure=next_notify_on_failure,
                notify_on_success=next_notify_on_success,
                notify_channel_ids=next_notify_channel_ids,
                retry_count=next_retry_count,
                enabled=next_enabled,
                tags=next_tags,
                adaptive_schedule_enabled=next_adaptive_schedule_enabled,
                adaptive_schedule_patterns=next_adaptive_schedule_patterns,
                adaptive_schedule_padding_seconds=next_adaptive_schedule_padding_seconds,
                next_task_on_success=next_next_task_on_success,
                next_task_delay_seconds=next_next_task_delay_seconds,
                execution_engine=next_execution_engine,
                template_id=next_template_id,
                metric_rules=next_metric_rules,
                last_run=existing_last_run_map.get(current_account),
            )

            # 读-改-写全程持路径锁，避免与其他写路径交叉造成丢失更新
            with path_write_lock(desired_dir / "config.json"):
                previous = read_json_safe(desired_dir / "config.json", default={})
                if isinstance(previous, dict):
                    if _field_mask is not None and previous:
                        config = {
                            **previous,
                            **{key: config[key] for key in _field_mask},
                        }
                        if "account_names" in _field_mask:
                            config["task_group_id"] = next_group_id
                    else:
                        config = {**(previous or source_config), **config}
                write_json_atomic(desired_dir / "config.json", config)
                # 更新覆盖了删除语义：该账号副本被显式重写，允许后续通配扩展
                self.clear_wildcard_removed(current_account, task_name)
            from backend.infrastructure.persistence import get_persistence_bridge

            get_persistence_bridge().sync_task_config(
                current_account,
                task_name,
                config,
                source_path=desired_dir / "config.json",
            )

            previous_dir = existing_dirs.get(current_account)
            if (
                previous_dir is not None
                and previous_dir != desired_dir
                and previous_dir.exists()
            ):
                shutil.rmtree(previous_dir)

            if should_schedule:
                try:
                    add_or_update_sign_task_job(
                        current_account,
                        task_name,
                        trigger_cron,
                        enabled=next_enabled,
                        jitter=next_jitter_seconds,
                    )
                except Exception as exc:
                    warnings.append(f"账号 {current_account} 调度注册失败: {exc}")
            else:
                try:
                    remove_sign_task_job(current_account, task_name)
                except Exception as exc:
                    warnings.append(f"账号 {current_account} 调度移除失败: {exc}")

        written_infos: List[Dict[str, Any]] = []
        for current_account in target_accounts:
            task_dir = self._resolve_task_dir(task_name, current_account)
            if task_dir is not None:
                info = self._load_task_config(task_dir)
                if info is not None:
                    written_infos.append(info)
        removed_keys = [
            (acc, task_name)
            for acc in (existing_accounts or [])
            if acc not in target_accounts
        ]
        self._refresh_tasks_cache_after_write(
            updated_tasks=written_infos or None,
            removed_keys=removed_keys or None,
        )
        if warnings:
            from backend.utils.time import utc_now_iso_z_seconds

            self._append_scheduler_log(
                "scheduler_update.log",
                f"{utc_now_iso_z_seconds()}: Updated task {task_name} warnings="
                + "; ".join(warnings),
            )

        related = (
            written_infos
            if written_infos and len(written_infos) == len(target_accounts)
            else self._find_related_task_infos(task_name, target_accounts[0])
        )
        result = pick_task_write_response(
            related,
            target_accounts=target_accounts,
            aggregate_fn=self._aggregate_tasks,
            get_task_fn=lambda acc: self.get_task(task_name, account_name=acc),
            not_found_message=f"任务 {task_name} 更新后无法读取",
        )
        if warnings:
            result = {**result, "warnings": warnings}
        return result

    def rename_account_references(
        self,
        old_account_name: str,
        new_account_name: str,
    ) -> None:
        old_account_name = validate_storage_name(
            old_account_name,
            field_name="account_name",
        )
        new_account_name = validate_storage_name(
            new_account_name,
            field_name="account_name",
        )
        if old_account_name == new_account_name:
            return

        # 账号改名后，旧账号名下已入队的作业不再属于任何合法任务，直接取消。
        try:
            from backend.services import execution_queue_runtime

            execution_queue_runtime.cancel_queued_for_account(
                old_account_name, reason="account_renamed"
            )
        except Exception as exc:
            _logger.warning("账号重命名时取消旧账号队列作业失败: %s", exc)

        old_account_dir = self.signs_dir / old_account_name
        new_account_dir = self.signs_dir / new_account_name

        if isinstance(old_account_dir, Path) and old_account_dir.exists():
            self._move_storage_path(old_account_dir, new_account_dir)

        from backend.services.sign_task_config_build import (
            apply_account_rename_to_config,
        )

        updated_mirror_tasks: list[tuple[str, str, Dict[str, Any]]] = []
        source_read_times: dict[tuple[str, str], datetime] = {}
        for config_path in self.signs_dir.glob("*/*/config.json"):
            with path_write_lock(config_path):
                try:
                    config = json.loads(config_path.read_text(encoding="utf-8"))
                except (
                    OSError,
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                    TypeError,
                    ValueError,
                ) as exc:
                    # 任务配置损坏：该任务在新账号下会静默消失，必须留下可观测线索
                    _logger.warning(
                        "账号重命名时读取任务配置失败，跳过（该任务不会迁移账号引用）: %s (%s)",
                        config_path,
                        exc,
                    )
                    continue
                if not isinstance(config, dict):
                    _logger.warning(
                        "账号重命名时任务配置非对象，跳过迁移: %s",
                        config_path,
                    )
                    continue

                if not apply_account_rename_to_config(
                    config, old_account_name, new_account_name
                ):
                    continue

                write_json_atomic(config_path, config)
                mirror_key = (config_path.parent.parent.name, config_path.parent.name)
                observed_at = datetime.now(timezone.utc)
                current = read_json_safe(config_path)
                if isinstance(current, dict):
                    source_read_times[mirror_key] = observed_at
                    updated_mirror_tasks.append((*mirror_key, current))

        from backend.infrastructure.persistence import get_persistence_bridge

        get_persistence_bridge().rename_account(
            old_account_name,
            new_account_name,
            updated_tasks=updated_mirror_tasks,
            source_read_times=source_read_times,
        )

        # Delegate history file renaming and account rewriting to history_store primitives
        safe_history_key = SignTaskHistoryStore.safe_history_key
        unsafe_history_key = SignTaskHistoryStore.unsafe_history_key

        history_store = getattr(self, "history_store", None)
        if (
            history_store is None
            and hasattr(self, "run_history_dir")
            and isinstance(self.run_history_dir, Path)
        ):
            try:
                history_store = SignTaskHistoryStore(
                    self.run_history_dir, getattr(self, "signs_dir", None)
                )
            except Exception:
                history_store = None

        safe_old = safe_history_key(old_account_name)
        tasks_to_migrate: set[str] = set()

        if hasattr(self, "run_history_dir") and hasattr(self.run_history_dir, "glob"):
            try:
                for history_file in self.run_history_dir.glob(f"{safe_old}__*.json"):
                    stem = getattr(history_file, "stem", "")
                    if "__" in stem:
                        t_part = stem.split("__", 1)[1]
                        tasks_to_migrate.add(unsafe_history_key(t_part))
                if old_account_name != safe_old:
                    for history_file in self.run_history_dir.glob(
                        f"{old_account_name}__*.json"
                    ):
                        stem = getattr(history_file, "stem", "")
                        if "__" in stem:
                            t_part = stem.split("__", 1)[1]
                            tasks_to_migrate.add(unsafe_history_key(t_part))
            except Exception as exc:
                _logger.debug("扫描待迁移历史文件失败: %s", exc)

        if isinstance(new_account_dir, Path) and new_account_dir.exists():
            try:
                for task_dir in new_account_dir.iterdir():
                    if task_dir.is_dir() and (task_dir / "config.json").exists():
                        tasks_to_migrate.add(task_dir.name)
            except Exception as exc:
                _logger.debug("扫描任务配置目录失败: %s", exc)

        skipped_history = 0
        if history_store is not None:
            for task_name in sorted(tasks_to_migrate):
                try:
                    renamed = history_store.rename_history_file(
                        old_account_name, new_account_name, task_name
                    )
                    rewritten = history_store.rewrite_account_in_entries(
                        old_account_name, task_name, new_account_name
                    )
                    if not renamed and rewritten == 0:
                        skipped_history += 1
                except Exception as exc:
                    skipped_history += 1
                    _logger.warning(
                        "账号重命名时历史迁移失败 account=%s->%s task=%s: %s",
                        old_account_name,
                        new_account_name,
                        task_name,
                        exc,
                    )
            try:
                history_store.rebuild_index()
            except Exception as exc:
                _logger.warning("账号重命名后重建历史索引失败: %s", exc)

        if skipped_history:
            _logger.warning(
                "账号 %s → %s 重命名完成，%d 个损坏历史文件保留旧名未迁移",
                old_account_name,
                new_account_name,
                skipped_history,
            )

        # 运行中的状态/后台任务也以 (account, task) 为键，改名后必须一并迁移，
        # 否则新名查 status/cancel 会 miss、后台任务成为孤儿
        for mapping_name in (
            "_active_logs",
            "_active_tasks",
            "_cleanup_tasks",
            "_run_statuses",
            "_run_status_cleanup_tasks",
            "_background_run_tasks",
        ):
            mapping = getattr(self, mapping_name)
            for key in list(mapping.keys()):
                if not (isinstance(key, tuple) and len(key) == 2):
                    continue
                account_name, task_name = key
                if account_name != old_account_name:
                    continue
                mapping[(new_account_name, task_name)] = mapping.pop(key)

        last_run_value = self._account_last_run_end.pop(old_account_name, None)
        if last_run_value is not None:
            self._account_last_run_end[new_account_name] = last_run_value

        old_svc_lock = getattr(self, "_account_locks", {}).pop(old_account_name, None)
        if old_svc_lock is not None:
            self._account_locks[new_account_name] = old_svc_lock

        try:
            rebuild_index_from_history_files(self.run_history_dir)
        except Exception as exc:
            _logger.warning("账号重命名后重建历史索引失败: %s", exc)

        self._refresh_tasks_cache_after_write()

    def _cancel_and_clean_runtime_state(
        self, account_name: str, task_name: str, *, raise_on_error: bool = False
    ) -> None:
        key = (account_name, task_name)
        if hasattr(self, "_run_statuses"):
            self._run_statuses.pop(key, None)
        if hasattr(self, "_active_logs"):
            self._active_logs.pop(key, None)
        if hasattr(self, "_active_tasks"):
            self._active_tasks.pop(key, None)
        if hasattr(self, "_background_run_tasks"):
            bg_task = self._background_run_tasks.pop(key, None)
            if bg_task and not bg_task.done():
                bg_task.cancel()
        if hasattr(self, "_cleanup_tasks"):
            clean_task = self._cleanup_tasks.pop(key, None)
            if clean_task and not clean_task.done():
                clean_task.cancel()
        if hasattr(self, "_run_status_cleanup_tasks"):
            status_clean = self._run_status_cleanup_tasks.pop(key, None)
            if status_clean and not status_clean.done():
                status_clean.cancel()
        # 同步取消该 (account, task) 尚未领取的队列作业，避免删除/换账号后补跑。
        try:
            from backend.services import execution_queue_runtime

            execution_queue_runtime.cancel_queued_for_task(
                account_name,
                task_name,
                reason="task_removed",
                raise_on_error=raise_on_error,
            )
        except Exception:
            if raise_on_error:
                raise
            _logger.warning(
                "清理任务 %s/%s 未领取队列作业失败", account_name, task_name
            )

    def delete_task(self, task_name: str, account_name: Optional[str] = None) -> bool:
        """Delete one task or one shared multi-account task set.

        通配（account_names 含 "*"）任务的删除必须同时做两件事，否则删除会被撤销：
        1. 删除前先剥离/删除全部存活兄弟配置里的 "*" 标记，否则残留的 * 会让
           _expand_wildcard_tasks 在下一次列表刷新时把已删账号重新铺开；
        2. 登记 (account, task) 删除记录，抑制本轮之后的通配重扩展。
        """
        task_name = validate_storage_name(task_name, field_name="task_name")
        with task_group_write_lock(self.signs_dir, task_name):
            return self._delete_task_group(task_name, account_name)

    def _deletion_intents_dir(self) -> Path:
        return self.signs_dir / ".task-deletions"

    def _has_pending_deletion_intents(self) -> bool:
        intent_dir = self._deletion_intents_dir()
        if not intent_dir.is_dir():
            return False
        try:
            return any(intent_dir.glob("*.json"))
        except OSError:
            return False

    def _persist_deletion_intent(
        self,
        task_name: str,
        targets: list[dict[str, Any]],
        keep_accounts: set[str],
    ) -> tuple[Path, dict[str, Any]]:
        """在破坏性删除前原子落盘删除意图（支持与未收敛旧意图合并，0700/0600 私有权限）。"""
        intent_path = deletion_intent_path(self.signs_dir, task_name)
        ensure_private_dir(intent_path.parent, 0o700)

        merged_targets: dict[tuple[str, bool], dict[str, Any]] = {}
        merged_keep: set[str] = {
            str(a).strip() for a in keep_accounts if str(a).strip()
        }
        created_at = utc_now_iso()

        if intent_path.exists():
            existing = read_json_safe(intent_path, default=None)
            if isinstance(existing, dict):
                if (
                    isinstance(existing.get("created_at"), str)
                    and existing["created_at"]
                ):
                    created_at = existing["created_at"]
                for acc in existing.get("keep_accounts") or []:
                    acc_str = str(acc or "").strip()
                    if acc_str:
                        merged_keep.add(acc_str)
                for item in existing.get("targets") or []:
                    if not isinstance(item, dict):
                        continue
                    acc_str = str(item.get("account_name") or "").strip()
                    is_legacy = bool(item.get("is_legacy", False))
                    merged_targets[(acc_str, is_legacy)] = {
                        "account_name": acc_str,
                        "is_legacy": is_legacy,
                        "parent_task_id": str(item.get("parent_task_id") or ""),
                        "parent_revision": int(item.get("parent_revision") or 1),
                    }

        for item in targets:
            acc_str = str(item.get("account_name") or "").strip()
            is_legacy = bool(item.get("is_legacy", False))
            prev = merged_targets.get((acc_str, is_legacy))
            parent_task_id = str(item.get("parent_task_id") or "")
            parent_revision = int(item.get("parent_revision") or 1)
            if prev is not None and not parent_task_id:
                parent_task_id = prev.get("parent_task_id", "")
                parent_revision = int(prev.get("parent_revision") or parent_revision)
            merged_targets[(acc_str, is_legacy)] = {
                "account_name": acc_str,
                "is_legacy": is_legacy,
                "parent_task_id": parent_task_id,
                "parent_revision": parent_revision,
            }
            if acc_str:
                merged_keep.add(acc_str)

        intent: dict[str, Any] = {
            "version": 1,
            "task_name": task_name,
            "targets": list(merged_targets.values()),
            "keep_accounts": sorted(merged_keep),
            "created_at": created_at,
        }
        write_json_atomic(intent_path, intent)
        return intent_path, intent

    def _clear_deletion_intent(self, task_name: str) -> bool:
        intent_path = deletion_intent_path(self.signs_dir, task_name)
        try:
            intent_path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            _logger.warning("清理任务删除意图文件失败 %s: %s", task_name, exc)
            return False

    def _delete_task_group(self, task_name: str, account_name: Optional[str]) -> bool:
        related_tasks = self._find_related_task_infos(task_name, account_name)
        if not related_tasks:
            return False

        task_dirs = self._iter_task_dirs(
            task_name,
            [str(task.get("account_name") or "") for task in related_tasks],
        )
        if not task_dirs:
            return False

        target_accounts = {
            str(current_account or "") for current_account, _ in task_dirs
        }

        targets: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, bool]] = set()
        for current_account, task_dir in task_dirs:
            acc_str = str(current_account or "").strip()
            is_legacy = task_dir.parent == self.signs_dir
            key = (acc_str, is_legacy)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            parent_task_id = ""
            parent_rev = 1
            for r_task in related_tasks:
                if str(r_task.get("account_name") or "") == acc_str:
                    parent_task_id = str(
                        r_task.get("parent_task_id")
                        or r_task.get("task_group_id")
                        or ""
                    )
                    parent_rev = int(r_task.get("parent_revision") or 1)
                    break
            targets.append(
                {
                    "account_name": acc_str,
                    "is_legacy": is_legacy,
                    "parent_task_id": parent_task_id,
                    "parent_revision": parent_rev,
                }
            )

        # 任何破坏性操作前先原子持久化删除意图，保证崩溃后可重放收敛
        _, intent = self._persist_deletion_intent(task_name, targets, target_accounts)
        return self._apply_deletion_intent(intent, is_replay=False)

    def _apply_deletion_intent(
        self, intent: dict[str, Any], *, is_replay: bool = False
    ) -> bool:
        """可重入地执行删除意图：墓碑先于 rmtree → 调度/运行态 → 镜像 → 兄弟剥离 → 后置校验。

        仅全部步骤成功且后置校验通过后才清除意图文件；任意失败保留意图供重放收敛。
        """
        task_name = validate_storage_name(
            str(intent.get("task_name") or ""), field_name="task_name"
        )
        raw_targets = intent.get("targets")
        targets = raw_targets if isinstance(raw_targets, list) else []

        target_accounts: set[str] = {
            str(acc or "").strip()
            for acc in (intent.get("keep_accounts") or [])
            if str(acc or "").strip()
        }
        for item in targets:
            if isinstance(item, dict):
                acc_str = str(item.get("account_name") or "").strip()
                if acc_str:
                    target_accounts.add(acc_str)

        from backend.infrastructure.persistence import get_persistence_bridge
        from backend.scheduler import remove_sign_task_job

        all_succeeded = True
        removed_paths: set[str] = set()

        for item in targets:
            if not isinstance(item, dict):
                continue
            current_account = str(item.get("account_name") or "").strip()
            is_legacy = bool(item.get("is_legacy", False))
            parent_task_id = str(item.get("parent_task_id") or "")
            parent_rev = int(item.get("parent_revision") or 1)

            if current_account:
                try:
                    validate_storage_name(current_account, field_name="account_name")
                except ValueError as exc:
                    _logger.warning(
                        "删除意图包含非法账号名 %s/%s: %s",
                        current_account,
                        task_name,
                        exc,
                    )
                    all_succeeded = False
                    continue

            task_dir = (
                self.signs_dir / task_name
                if (is_legacy or not current_account)
                else self.signs_dir / current_account / task_name
            )

            # 单向不变式：必须先落通配墓碑，再删除任务目录，彻底消除“删目录后未落墓碑”的复活窗口
            if current_account:
                try:
                    self.record_wildcard_removed(
                        current_account,
                        task_name,
                        parent_task_id=parent_task_id,
                        parent_revision=parent_rev,
                        raise_on_error=True,
                    )
                except Exception as exc:
                    _logger.warning(
                        "删除任务写入通配墓碑失败，跳过目录删除 %s/%s: %s",
                        current_account,
                        task_name,
                        type(exc).__name__,
                    )
                    all_succeeded = False
                    continue

            resolved = str(task_dir.resolve())
            if resolved not in removed_paths:
                try:
                    with path_write_lock(task_dir / "config.json"):
                        if task_dir.exists():
                            shutil.rmtree(task_dir)
                    removed_paths.add(resolved)
                except Exception as exc:
                    _logger.warning(
                        "删除任务目录失败 %s/%s: %s",
                        current_account or "<legacy>",
                        task_name,
                        exc,
                    )
                    all_succeeded = False

            if current_account:
                try:
                    remove_sign_task_job(current_account, task_name)
                except Exception as exc:
                    _logger.warning(
                        "移除任务调度失败 %s/%s: %s",
                        current_account,
                        task_name,
                        exc,
                    )
                    all_succeeded = False

                try:
                    self._cancel_and_clean_runtime_state(
                        current_account, task_name, raise_on_error=True
                    )
                except Exception as exc:
                    _logger.warning(
                        "清理任务运行态失败 %s/%s: %s",
                        current_account,
                        task_name,
                        type(exc).__name__,
                    )
                    all_succeeded = False

                try:
                    get_persistence_bridge().delete_task_config(
                        current_account, task_name, raise_on_error=True
                    )
                except Exception as exc:
                    _logger.warning(
                        "删除任务 ORM 镜像失败 %s/%s: %s",
                        current_account,
                        task_name,
                        type(exc).__name__,
                    )
                    all_succeeded = False

        # 剥离存活兄弟配置里的通配标记：没有 "*" 就不会再触发整体重扩展
        sibling_changes: set[str] = set()
        if not self._strip_wildcard_marker(
            task_name,
            keep_accounts=target_accounts,
            changed_accounts=sibling_changes,
        ):
            all_succeeded = False

        # 后置条件复验：配置与调度任务都必须已消失，否则删除未真正生效
        has_legacy_target = any(
            isinstance(item, dict) and bool(item.get("is_legacy", False))
            for item in targets
        )
        if not self._wildcard_delete_verified(
            task_name,
            target_accounts,
            has_legacy_target=has_legacy_target,
        ):
            all_succeeded = False

        if all_succeeded and self._clear_deletion_intent(task_name):
            if sibling_changes:
                # 兄弟副本已被改写或删除，增量移除不足以覆盖这些条目，整体失效后重扫。
                self._refresh_tasks_cache_after_write()
            else:
                self._refresh_tasks_cache_after_write(
                    removed_keys=[(acc, task_name) for acc in target_accounts]
                )
            return True

        if is_replay:
            _logger.warning("重放任务删除意图未完全收敛，保留意图待下次重试")
        self._refresh_tasks_cache_after_write()
        return False

    def replay_pending_task_deletions(self) -> dict[str, int]:
        """扫描并重放 signs_dir/.task-deletions/*.json 中未收敛的删除意图（幂等、可重入）。"""
        summary = {"found": 0, "replayed": 0, "succeeded": 0, "failed": 0}
        intent_dir = self._deletion_intents_dir()
        if not intent_dir.is_dir():
            return summary

        try:
            intent_files = sorted(intent_dir.glob("*.json"))
        except OSError as exc:
            _logger.warning("扫描待重放任务删除意图目录失败: %s", exc)
            return summary

        summary["found"] = len(intent_files)
        for intent_file in intent_files:
            raw = read_json_safe(intent_file, default=None)
            if not isinstance(raw, dict):
                _logger.warning("跳过损坏的任务删除意图文件: %s", intent_file.name)
                summary["failed"] += 1
                record_task_deletion_replay_result(succeeded=False)
                continue

            raw_task_name = str(raw.get("task_name") or "").strip()
            try:
                task_name = validate_storage_name(raw_task_name, field_name="task_name")
            except ValueError as exc:
                _logger.warning("跳过非法任务名的删除意图文件: %s", exc)
                summary["failed"] += 1
                record_task_deletion_replay_result(succeeded=False)
                continue

            with task_group_write_lock(self.signs_dir, task_name):
                if not intent_file.exists():
                    continue
                current_intent = read_json_safe(intent_file, default=None)
                if (
                    not isinstance(current_intent, dict)
                    or current_intent.get("task_name") != task_name
                    or intent_file.stem != task_name
                ):
                    _logger.warning("重放前读取任务删除意图失败: %s", intent_file.name)
                    summary["failed"] += 1
                    record_task_deletion_replay_result(succeeded=False)
                    continue
                summary["replayed"] += 1
                try:
                    ok = self._apply_deletion_intent(current_intent, is_replay=True)
                except Exception as exc:
                    _logger.warning("重放任务删除意图发生异常: %s", exc)
                    ok = False
                if ok:
                    summary["succeeded"] += 1
                    record_task_deletion_replay_result(succeeded=True)
                else:
                    summary["failed"] += 1
                    record_task_deletion_replay_result(succeeded=False)

        return summary

    def _strip_wildcard_marker(
        self,
        task_name: str,
        *,
        keep_accounts: set[str],
        changed_accounts: Optional[set[str]] = None,
    ) -> bool:
        """把存活兄弟任务配置中的 "*" 从 account_names 中剥离。

        仅处理本次删除未覆盖到的账号；若剥离后账号集为空则直接删除该副本，
        避免留下一个既无通配标记又无账号的孤儿配置。全部成功返回 True，任一失败返回 False。
        """
        if not self.signs_dir.exists():
            return True
        ok = True
        for account_dir in self.signs_dir.iterdir():
            if not account_dir.is_dir() or account_dir.name.startswith("."):
                continue
            account_name = account_dir.name
            if not account_name or account_name in keep_accounts:
                continue
            config_file = account_dir / task_name / "config.json"
            if not config_file.exists():
                continue
            # 读取与判断必须和写入共用同一把路径锁：否则并发 update_task
            # 写入的新配置会被这里基于旧快照的写回覆盖。
            with path_write_lock(config_file):
                if not config_file.exists():
                    continue
                config = read_json_safe(config_file, default=None)
                if not isinstance(config, dict):
                    continue
                stored = config.get("account_names")
                if not isinstance(stored, list) or "*" not in stored:
                    continue
                remaining = [str(a).strip() for a in stored if str(a).strip() != "*"]
                if remaining:
                    config["account_names"] = remaining
                    try:
                        write_json_atomic(config_file, config)
                    except Exception as exc:
                        _logger.warning(
                            "剥离任务 %s 账号 %s 的通配标记失败: %s",
                            task_name,
                            account_name,
                            exc,
                        )
                        record_task_deletion_sibling_strip_failure()
                        ok = False
                    else:
                        if changed_accounts is not None:
                            changed_accounts.add(account_name)
                        from backend.infrastructure.persistence import (
                            get_persistence_bridge,
                        )

                        get_persistence_bridge().sync_task_config(
                            account_name, task_name, config, source_path=config_file
                        )
                else:
                    # 剥离后无真实账号：该副本已失去存在意义，直接删除
                    try:
                        shutil.rmtree(account_dir / task_name)
                    except OSError as exc:
                        _logger.warning(
                            "删除无账号通配副本失败 %s/%s: %s",
                            account_name,
                            task_name,
                            exc,
                        )
                        record_task_deletion_sibling_strip_failure()
                        ok = False
                    else:
                        if changed_accounts is not None:
                            changed_accounts.add(account_name)
                        from backend.infrastructure.persistence import (
                            get_persistence_bridge,
                        )

                        get_persistence_bridge().delete_task_config(
                            account_name, task_name
                        )
        return ok

    def _wildcard_delete_verified(
        self,
        task_name: str,
        target_accounts: set[str],
        *,
        has_legacy_target: bool = False,
    ) -> bool:
        """删除后置条件：目标账号下无配置、无残留调度任务。"""
        from backend.scheduler import has_sign_task_job

        if has_legacy_target and (self.signs_dir / task_name / "config.json").exists():
            _logger.warning("删除后置条件失败：旧版任务配置仍存在 %s", task_name)
            record_task_deletion_verify_failure()
            return False
        for account_name in target_accounts:
            if not account_name:
                continue
            task_dir = self.signs_dir / account_name / task_name
            if (task_dir / "config.json").exists():
                _logger.warning(
                    "删除后置条件失败：任务配置仍存在 %s/%s", account_name, task_name
                )
                record_task_deletion_verify_failure()
                return False
            if has_sign_task_job(account_name, task_name):
                _logger.warning(
                    "删除后置条件失败：调度任务仍存在 %s/%s", account_name, task_name
                )
                record_task_deletion_verify_failure()
                return False
        return True
