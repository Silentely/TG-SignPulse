from __future__ import annotations

from datetime import datetime
from typing import Any, List, Optional, Tuple

from sqlalchemy import tuple_
from sqlalchemy.orm import Session

from backend.infrastructure.persistence.time_utils import utc_now as _utc_now
from backend.models.sign_task import (
    SignTaskHistoryModel,
    SignTaskModel,
    StorageMigrationItemModel,
    StorageMigrationRunModel,
    cas_update_sign_task,
)
from backend.models.wildcard_tombstone import WildcardTombstoneModel


class TaskRepository:
    """Repository encapsulating SignTaskModel queries, pagination, and CAS updates."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, task_id: int) -> Optional[SignTaskModel]:
        return self._session.query(SignTaskModel).filter_by(id=task_id).first()

    def get_by_key(self, account_name: str, task_name: str) -> Optional[SignTaskModel]:
        return (
            self._session.query(SignTaskModel)
            .filter_by(account_name=account_name, task_name=task_name)
            .first()
        )

    def _filtered_query(
        self,
        *,
        account_name: Optional[str] = None,
        enabled: Optional[bool] = None,
        is_wildcard: Optional[bool] = None,
    ):
        query = self._session.query(SignTaskModel)
        if account_name is not None:
            query = query.filter(SignTaskModel.account_name == account_name)
        if enabled is not None:
            query = query.filter(SignTaskModel.enabled.is_(enabled))
        if is_wildcard is not None:
            query = query.filter(SignTaskModel.is_wildcard.is_(is_wildcard))
        return query

    def list_tasks(
        self,
        *,
        account_name: Optional[str] = None,
        enabled: Optional[bool] = None,
        is_wildcard: Optional[bool] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[SignTaskModel]:
        query = self._filtered_query(
            account_name=account_name,
            enabled=enabled,
            is_wildcard=is_wildcard,
        ).order_by(SignTaskModel.account_name.asc(), SignTaskModel.task_name.asc())
        if offset > 0:
            query = query.offset(offset)
        if limit > 0:
            query = query.limit(limit)
        return list(query.all())

    def count_tasks(
        self,
        *,
        account_name: Optional[str] = None,
        enabled: Optional[bool] = None,
        is_wildcard: Optional[bool] = None,
    ) -> int:
        return int(
            self._filtered_query(
                account_name=account_name,
                enabled=enabled,
                is_wildcard=is_wildcard,
            ).count()
        )

    def cas_update(self, task_id: int, expected_revision: int, **fields: Any) -> bool:
        """按整型 ``revision`` 对 ORM 镜像行执行 CAS 更新。

        整型 ``revision`` 仅用于镜像行并发 CAS，不是业务修订；业务权威为
        ``config_revision`` SHA-256。
        """
        return cas_update_sign_task(self._session, task_id, expected_revision, **fields)

    def upsert(
        self,
        account_name: str,
        task_name: str,
        *,
        config_json: str,
        is_wildcard: bool = False,
        cron_expr: Optional[str] = None,
        random_window: Optional[str] = None,
        enabled: bool = True,
        now: Optional[datetime] = None,
    ) -> Tuple[SignTaskModel, str]:
        """插入或以整型 ``revision`` CAS 更新任务 ORM 镜像行。

        整型 ``revision`` 仅用于镜像行并发 CAS，不是业务修订；业务权威为
        ``config_revision`` SHA-256。返回 ``(row, status)``，其中 ``status``
        为 ``"inserted"`` / ``"updated"`` / ``"unchanged"`` / ``"conflict"``。
        """
        ts = now or _utc_now()
        existing = self.get_by_key(account_name, task_name)
        if existing is not None:
            changed = (
                existing.config_json != config_json
                or existing.is_wildcard != is_wildcard
                or existing.cron_expr != cron_expr
                or existing.random_window != random_window
                or existing.enabled != enabled
            )
            if not changed:
                return existing, "unchanged"
            ok = self.cas_update(
                existing.id,
                existing.revision,
                config_json=config_json,
                is_wildcard=is_wildcard,
                cron_expr=cron_expr,
                random_window=random_window,
                enabled=enabled,
                updated_at=ts,
            )
            if not ok:
                return existing, "conflict"
            self._session.expire(existing)
            refreshed = self.get_by_id(existing.id)
            return refreshed or existing, "updated"

        row = SignTaskModel(
            account_name=account_name,
            task_name=task_name,
            is_wildcard=is_wildcard,
            cron_expr=cron_expr,
            random_window=random_window,
            enabled=enabled,
            config_json=config_json,
            revision=1,
            created_at=ts,
            updated_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row, "inserted"

    def delete_by_key(
        self,
        account_name: str,
        task_name: str,
        *,
        expected_revision: Optional[int] = None,
    ) -> int:
        query = self._session.query(SignTaskModel).filter_by(
            account_name=account_name, task_name=task_name
        )
        if expected_revision is not None:
            query = query.filter_by(revision=expected_revision)
        return int(query.delete())


class TaskHistoryRepository:
    """Repository encapsulating SignTaskHistoryModel persistence and indexed queries."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_run_id(self, run_id: str) -> Optional[SignTaskHistoryModel]:
        return (
            self._session.query(SignTaskHistoryModel).filter_by(run_id=run_id).first()
        )

    def record(
        self,
        run_id: str,
        account_name: str,
        task_name: str,
        *,
        status: str,
        message: Optional[str] = None,
        flow_logs_json: Optional[str] = None,
        executed_at: Optional[datetime] = None,
    ) -> SignTaskHistoryModel:
        existing = self.get_by_run_id(run_id)
        if existing is not None:
            return existing
        row = SignTaskHistoryModel(
            run_id=run_id,
            account_name=account_name,
            task_name=task_name,
            status=status,
            message=message,
            flow_logs_json=flow_logs_json,
            executed_at=executed_at or _utc_now(),
        )
        self._session.add(row)
        self._session.flush()
        return row

    def _filtered_query(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
        status: Optional[str] = None,
    ):
        query = self._session.query(SignTaskHistoryModel)
        if account_name is not None:
            query = query.filter(SignTaskHistoryModel.account_name == account_name)
        if task_name is not None:
            query = query.filter(SignTaskHistoryModel.task_name == task_name)
        if status is not None:
            query = query.filter(SignTaskHistoryModel.status == status)
        return query

    def list_history(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        before: tuple[datetime, int] | None = None,
    ) -> List[SignTaskHistoryModel]:
        """`before` 接受上一页最后一行的 `(executed_at, id)`，边界不包含该行。"""
        if before is not None and (offset != 0 or limit <= 0):
            raise ValueError("游标分页要求 offset 为 0 且 limit 大于 0")

        query = self._filtered_query(
            account_name=account_name, task_name=task_name, status=status
        ).order_by(
            SignTaskHistoryModel.executed_at.desc(),
            SignTaskHistoryModel.id.desc(),
        )
        if before is not None:
            query = query.filter(
                tuple_(SignTaskHistoryModel.executed_at, SignTaskHistoryModel.id)
                < before
            )
        if offset > 0:
            query = query.offset(offset)
        if limit > 0:
            query = query.limit(limit)
        return list(query.all())

    def count_history(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
        status: Optional[str] = None,
    ) -> int:
        return int(
            self._filtered_query(
                account_name=account_name, task_name=task_name, status=status
            ).count()
        )

    def delete_history(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
    ) -> int:
        return int(
            self._filtered_query(
                account_name=account_name, task_name=task_name
            ).delete()
        )


class MigrationLedgerRepository:
    """Repository encapsulating StorageMigrationRunModel & StorageMigrationItemModel."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_run(
        self,
        run_id: str,
        *,
        status: str,
        scanned_count: int = 0,
        migrated_count: int = 0,
        created_at: Optional[datetime] = None,
    ) -> StorageMigrationRunModel:
        row = StorageMigrationRunModel(
            run_id=run_id,
            status=status,
            scanned_count=scanned_count,
            migrated_count=migrated_count,
            created_at=created_at or _utc_now(),
        )
        self._session.add(row)
        self._session.flush()
        return row

    def get_run(self, run_id: str) -> Optional[StorageMigrationRunModel]:
        return (
            self._session.query(StorageMigrationRunModel)
            .filter_by(run_id=run_id)
            .first()
        )

    def list_runs(self, *, limit: int = 20) -> List[StorageMigrationRunModel]:
        return list(
            self._session.query(StorageMigrationRunModel)
            .order_by(StorageMigrationRunModel.id.desc())
            .limit(limit)
            .all()
        )

    def update_run_status(
        self,
        run_id: str,
        status: str,
        *,
        scanned_count: Optional[int] = None,
        migrated_count: Optional[int] = None,
    ) -> bool:
        row = self.get_run(run_id)
        if row is None:
            return False
        row.status = status
        if scanned_count is not None:
            row.scanned_count = scanned_count
        if migrated_count is not None:
            row.migrated_count = migrated_count
        self._session.flush()
        return True

    def add_item(
        self,
        run_id: str,
        account_name: str,
        task_name: str,
        source_sha256: str,
    ) -> StorageMigrationItemModel:
        item = StorageMigrationItemModel(
            run_id=run_id,
            account_name=account_name,
            task_name=task_name,
            source_sha256=source_sha256,
        )
        self._session.add(item)
        self._session.flush()
        return item

    def list_items(self, run_id: str) -> List[StorageMigrationItemModel]:
        return list(
            self._session.query(StorageMigrationItemModel)
            .filter_by(run_id=run_id)
            .order_by(StorageMigrationItemModel.id.asc())
            .all()
        )


class WildcardTombstoneRepository:
    """Repository encapsulating WildcardTombstoneModel persistence."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_all_keys(self) -> List[Tuple[str, str]]:
        rows = self._session.query(
            WildcardTombstoneModel.account_name,
            WildcardTombstoneModel.task_name,
        ).all()
        return [(str(r.account_name), str(r.task_name)) for r in rows]

    def is_removed(self, account_name: str, task_name: str) -> bool:
        record = (
            self._session.query(WildcardTombstoneModel.id)
            .filter_by(account_name=account_name, task_name=task_name)
            .first()
        )
        return record is not None

    def record_removed(
        self,
        account_name: str,
        task_name: str,
        *,
        parent_task_id: str = "",
        parent_revision: int = 1,
        now: Optional[datetime] = None,
    ) -> WildcardTombstoneModel:
        ts = now or _utc_now()
        record = (
            self._session.query(WildcardTombstoneModel)
            .filter_by(account_name=account_name, task_name=task_name)
            .first()
        )
        if record is not None:
            record.removed_at = ts
            if parent_task_id:
                record.parent_task_id = parent_task_id
            if parent_revision:
                record.parent_revision = parent_revision
        else:
            record = WildcardTombstoneModel(
                account_name=account_name,
                task_name=task_name,
                parent_task_id=parent_task_id or "",
                parent_revision=parent_revision or 1,
                removed_at=ts,
            )
            self._session.add(record)
        self._session.flush()
        return record

    def clear_removed(self, account_name: str, task_name: str) -> int:
        query = self._session.query(WildcardTombstoneModel).filter_by(
            task_name=task_name
        )
        if account_name and account_name != "*":
            query = query.filter_by(account_name=account_name)
        return int(query.delete())
