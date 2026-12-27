from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from backend.core.database import Base, get_session_local
from backend.infrastructure.persistence.migration import extract_task_orm_fields
from backend.infrastructure.persistence.uow import UnitOfWork, run_with_sqlite_retry
from backend.models.sign_task import SignTaskModel
from backend.services.persistence_diagnostics import (
    record_task_mirror_conflict,
    record_task_mirror_delete_failure,
    record_task_mirror_history_clear_failure,
    record_task_mirror_write_failure,
)
from tg_signer.atomic_io import read_json_safe

logger = logging.getLogger("backend.persistence.bridge")


def _canonical_config_hash(config: Dict[str, Any]) -> str:
    canonical = json.dumps(
        config, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_stored_config(raw_json: Optional[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_json, str) or not raw_json.strip():
        return None
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _canonical_task_view_hash(
    config: Dict[str, Any], *, include_last_run: bool = True
) -> str:
    """将原始 config.json 或 SignTaskService.get_task() 视图归一化后计算哈希。"""
    from backend.services.sign_task_config_build import normalize_stored_task_fields

    normalized = dict(normalize_stored_task_fields(config))
    # revision 是基于输入字典实时派生的哈希，对视图再次归一化会因派生键不同而变化
    normalized.pop("revision", None)
    payload: Dict[str, Any] = {
        **normalized,
        "account_name": str(config.get("account_name") or ""),
        "account_names": list(config.get("account_names") or []),
    }
    if include_last_run:
        last_run = config.get("last_run")
        if last_run:
            payload["last_run"] = last_run
    return _canonical_config_hash(payload)


def _parse_iso_datetime(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            return (
                parsed
                if parsed.tzinfo is not None
                else parsed.replace(tzinfo=timezone.utc)
            )
        except ValueError:
            pass
    return datetime.now(timezone.utc)


class PersistenceBridge:
    """渐进式持久化访问桥接层。

    在 JSON 仍作为任务配置/历史主写格式的过渡期内，经由 UnitOfWork 与
    Repository 将任务配置与历史记录受控同步到 SQLite/ORM，并提供零副作用的
    影子读比对，供平滑迁移与一致性验证使用。
    """

    def __init__(
        self,
        *,
        session_factory_provider: Optional[Callable[[], sessionmaker]] = None,
    ) -> None:
        self._session_factory_provider = session_factory_provider or get_session_local

    def _get_session_factory(self) -> sessionmaker:
        return self._session_factory_provider()

    def _run_with_table_ensure(self, fn: Callable[[sessionmaker], Any]) -> Any:
        factory = self._get_session_factory()

        def _exec() -> Any:
            try:
                return fn(factory)
            except OperationalError as exc:
                if "no such table" not in str(exc).lower():
                    raise
                with factory() as db:
                    Base.metadata.create_all(bind=db.get_bind())
                return fn(factory)

        return run_with_sqlite_retry(_exec)

    def read_task_config_rows(
        self, key: tuple[str, str] | None = None
    ) -> dict[tuple[str, str], tuple[str, datetime]]:
        """读取镜像快照，批量扫描仅查询一次任务表。"""
        with UnitOfWork(self._get_session_factory()) as uow:
            if key is None:
                rows = uow.tasks.list_tasks(limit=0)
            else:
                row = uow.tasks.get_by_key(*key)
                rows = [] if row is None else [row]
            return {
                (row.account_name, row.task_name): (row.config_json, row.updated_at)
                for row in rows
            }

    def sync_task_config(
        self,
        account_name: str,
        task_name: str,
        config: Dict[str, Any],
        *,
        raw_json: Optional[str] = None,
        source_path: Path | None = None,
    ) -> bool:
        """将任务配置同步镜像至 TaskRepository（失败仅记录日志，不阻断 JSON 主写）。"""
        if not account_name or not task_name or not isinstance(config, dict):
            return False
        try:
            # 时间戳对应读取源文件之前的时刻。更晚的 JSON 写入即使未同步，
            # 读侧也不会采信旧镜像；延迟到达的镜像写入同样保留其观测时刻。
            observed_at = datetime.now(timezone.utc)
            if source_path is not None:
                current = read_json_safe(source_path)
                if not isinstance(current, dict):
                    return False
                config = current
                raw_json = None
            fields = extract_task_orm_fields(config)
            serialized = (
                raw_json
                if raw_json is not None
                else json.dumps(config, ensure_ascii=False, sort_keys=True)
            )

            def _do(factory: sessionmaker) -> bool:
                with UnitOfWork(factory, immediate_write=True) as uow:
                    _, status = uow.tasks.upsert(
                        account_name,
                        task_name,
                        config_json=serialized,
                        is_wildcard=fields["is_wildcard"],
                        cron_expr=fields["cron_expr"],
                        random_window=fields["random_window"],
                        enabled=fields["enabled"],
                        now=observed_at,
                    )
                    if status == "conflict":
                        record_task_mirror_conflict()
                        logger.warning(
                            "镜像同步任务配置到 ORM 发生行级 CAS 冲突 (%s/%s)，"
                            "保留 JSON 主写并跳过本次镜像覆盖",
                            account_name,
                            task_name,
                        )
                        return False
                    uow.commit()
                return True

            return bool(self._run_with_table_ensure(_do))
        except Exception as exc:
            record_task_mirror_write_failure()
            logger.warning(
                "镜像同步任务配置到 ORM 失败 (%s/%s): %s",
                account_name,
                task_name,
                type(exc).__name__,
            )
            return False

    def delete_task_config(
        self, account_name: str, task_name: str, *, raise_on_error: bool = False
    ) -> int:
        """同步移除 TaskRepository 中的任务镜像记录。"""
        if not account_name or not task_name:
            return 0
        try:

            def _do(factory: sessionmaker) -> int:
                with UnitOfWork(factory, immediate_write=True) as uow:
                    deleted = uow.tasks.delete_by_key(account_name, task_name)
                    uow.commit()
                    return deleted

            return int(self._run_with_table_ensure(_do))
        except Exception as exc:
            record_task_mirror_delete_failure()
            if raise_on_error:
                raise
            logger.warning(
                "镜像删除任务 ORM 记录失败 (%s/%s): %s",
                account_name,
                task_name,
                type(exc).__name__,
            )
            return 0

    def record_task_history(
        self,
        run_id: str,
        account_name: str,
        task_name: str,
        *,
        status: str,
        message: Optional[str] = None,
        flow_logs: Optional[Any] = None,
        executed_at: Optional[Any] = None,
    ) -> bool:
        """将单次运行历史幂等镜像写入 TaskHistoryRepository。"""
        if not run_id or not account_name or not task_name:
            return False
        try:
            logs_json = (
                json.dumps(flow_logs, ensure_ascii=False)
                if flow_logs is not None
                else None
            )
            ts = _parse_iso_datetime(executed_at)

            def _do(factory: sessionmaker) -> bool:
                with UnitOfWork(factory, immediate_write=True) as uow:
                    uow.histories.record(
                        run_id,
                        account_name,
                        task_name,
                        status=status,
                        message=message,
                        flow_logs_json=logs_json,
                        executed_at=ts,
                    )
                    uow.commit()
                return True

            return bool(self._run_with_table_ensure(_do))
        except Exception as exc:
            logger.warning(
                "镜像写入任务历史到 ORM 失败 (%s/%s run_id=%s): %s",
                account_name,
                task_name,
                run_id,
                type(exc).__name__,
            )
            return False

    def clear_task_history(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
    ) -> int:
        """同步清理 TaskHistoryRepository 中的历史记录。"""
        try:

            def _do(factory: sessionmaker) -> int:
                with UnitOfWork(factory, immediate_write=True) as uow:
                    deleted = uow.histories.delete_history(
                        account_name=account_name, task_name=task_name
                    )
                    uow.commit()
                    return deleted

            return int(self._run_with_table_ensure(_do))
        except Exception as exc:
            record_task_mirror_history_clear_failure()
            logger.warning(
                "镜像清理任务历史 ORM 记录失败 (%s/%s): %s",
                account_name,
                task_name,
                type(exc).__name__,
            )
            return 0

    def rename_account(
        self,
        old_account_name: str,
        new_account_name: str,
        *,
        updated_tasks: Optional[list[tuple[str, str, Dict[str, Any]]]] = None,
        source_read_times: dict[tuple[str, str], datetime] | None = None,
    ) -> Dict[str, int]:
        """账号改名时同步迁移 ORM 镜像（任务、历史、通配墓碑），消除旧账号键残留。"""
        if (
            not old_account_name
            or not new_account_name
            or old_account_name == new_account_name
        ):
            return {"tasks_migrated": 0, "tasks_updated": 0, "histories_updated": 0}
        try:
            from backend.models.sign_task import SignTaskHistoryModel, SignTaskModel
            from backend.models.wildcard_tombstone import WildcardTombstoneModel

            def _do(factory: sessionmaker) -> Dict[str, int]:
                tasks_migrated = 0
                tasks_updated = 0
                with UnitOfWork(factory, immediate_write=True) as uow:
                    old_rows = (
                        uow.session.query(SignTaskModel)
                        .filter_by(account_name=old_account_name)
                        .all()
                    )
                    old_snapshots = [
                        (
                            r.task_name,
                            r.config_json,
                            bool(r.is_wildcard),
                            r.cron_expr,
                            r.random_window,
                            bool(r.enabled),
                            r.updated_at,
                        )
                        for r in old_rows
                    ]
                    if old_snapshots:
                        uow.session.query(SignTaskModel).filter_by(
                            account_name=old_account_name
                        ).delete()
                        uow.session.flush()
                        for (
                            t_name,
                            cfg_json,
                            is_wc,
                            cron_expr,
                            rand_win,
                            enabled,
                            observed_at,
                        ) in old_snapshots:
                            uow.tasks.upsert(
                                new_account_name,
                                t_name,
                                config_json=cfg_json,
                                is_wildcard=is_wc,
                                cron_expr=cron_expr,
                                random_window=rand_win,
                                enabled=enabled,
                                now=observed_at,
                            )
                            tasks_migrated += 1

                    # 同步已被重写的新账号任务及引用了新账号名的兄弟任务配置
                    for acc_name, t_name, cfg_dict in updated_tasks or []:
                        if not acc_name or not t_name or not isinstance(cfg_dict, dict):
                            continue
                        fields = extract_task_orm_fields(cfg_dict)
                        uow.tasks.upsert(
                            acc_name,
                            t_name,
                            config_json=json.dumps(
                                cfg_dict, ensure_ascii=False, sort_keys=True
                            ),
                            is_wildcard=fields["is_wildcard"],
                            cron_expr=fields["cron_expr"],
                            random_window=fields["random_window"],
                            enabled=fields["enabled"],
                            now=(source_read_times or {}).get((acc_name, t_name)),
                        )
                        tasks_updated += 1

                    histories_updated = int(
                        uow.session.query(SignTaskHistoryModel)
                        .filter_by(account_name=old_account_name)
                        .update({"account_name": new_account_name})
                    )

                    old_tombstones = (
                        uow.session.query(WildcardTombstoneModel)
                        .filter_by(account_name=old_account_name)
                        .all()
                    )
                    for tomb in old_tombstones:
                        t_name = tomb.task_name
                        p_id = tomb.parent_task_id or ""
                        p_rev = tomb.parent_revision or 1
                        uow.session.delete(tomb)
                        uow.session.flush()
                        uow.tombstones.record_removed(
                            new_account_name,
                            t_name,
                            parent_task_id=p_id,
                            parent_revision=p_rev,
                        )

                    uow.commit()
                    return {
                        "tasks_migrated": tasks_migrated,
                        "tasks_updated": tasks_updated,
                        "histories_updated": histories_updated,
                    }

            return dict(self._run_with_table_ensure(_do))
        except Exception as exc:
            logger.warning(
                "账号改名同步 ORM 镜像失败 (%s -> %s): %s",
                old_account_name,
                new_account_name,
                type(exc).__name__,
            )
            return {"tasks_migrated": 0, "tasks_updated": 0, "histories_updated": 0}

    def shadow_compare_task(
        self,
        account_name: str,
        task_name: str,
        json_config: Dict[str, Any],
    ) -> Dict[str, Any]:
        """零副作用影子比对 JSON 配置与 TaskRepository 记录的索引字段及 config_json 哈希。"""
        try:
            factory = self._get_session_factory()
            with UnitOfWork(factory) as uow:
                row = uow.tasks.get_by_key(account_name, task_name)
                return self.compare_task_row(json_config, row)
        except Exception as exc:
            logger.warning(
                "影子比对任务配置失败 (%s/%s): %s",
                account_name,
                task_name,
                type(exc).__name__,
            )
            return {
                "matched": False,
                "reason": "orm_unavailable",
                "error_type": type(exc).__name__,
            }

    @staticmethod
    def compare_task_row(
        json_config: Dict[str, Any], row: Optional[SignTaskModel]
    ) -> Dict[str, Any]:
        """使用同一快照中的索引列和配置检查镜像漂移。"""
        expected = extract_task_orm_fields(json_config)
        expected_hash = _canonical_config_hash(json_config)
        if row is None:
            return {"matched": False, "reason": "missing_in_orm"}
        diffs: Dict[str, Any] = {}
        for key in ("is_wildcard", "cron_expr", "random_window", "enabled"):
            actual_val = getattr(row, key)
            if actual_val != expected[key]:
                diffs[key] = {"json": expected[key], "orm": actual_val}
        orm_dict = _parse_stored_config(getattr(row, "config_json", None))
        orm_hash = _canonical_config_hash(orm_dict) if orm_dict is not None else None
        if orm_hash != expected_hash:
            # 兼容传入 SignTaskService.get_task() 归一化视图的调用方
            is_task_view = (
                orm_dict is not None
                and "name" in json_config
                and "last_run_account_name" in json_config
                and "name" not in orm_dict
            )
            # get_task() 在 config.json 无 last_run 时会从历史文件动态补全视图字段
            include_last_run = bool(orm_dict is not None and "last_run" in orm_dict)
            if not (
                is_task_view
                and _canonical_task_view_hash(
                    json_config, include_last_run=include_last_run
                )
                == _canonical_task_view_hash(
                    orm_dict, include_last_run=include_last_run
                )
            ):
                diffs["config_hash"] = {"json": expected_hash, "orm": orm_hash}
        return {
            "matched": len(diffs) == 0,
            "revision": row.revision,
            "diffs": diffs,
        }


_DEFAULT_BRIDGE: Optional[PersistenceBridge] = None


def get_persistence_bridge() -> PersistenceBridge:
    global _DEFAULT_BRIDGE
    if _DEFAULT_BRIDGE is None:
        _DEFAULT_BRIDGE = PersistenceBridge()
    return _DEFAULT_BRIDGE
