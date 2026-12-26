from __future__ import annotations

from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from backend.core.database import Base


class SignTaskModel(Base):
    """签到任务 ORM 镜像表。

    注意：``revision`` 整型列仅用于 ORM 镜像行并发乐观锁（CAS），并非业务修订；
    任务配置的业务权威修订为 ``tg_signer.semantic.models.config_revision`` 计算的 SHA-256 哈希。
    """

    __tablename__ = "sign_tasks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_name = Column(String(128), nullable=False, index=True)
    task_name = Column(String(128), nullable=False, index=True)
    is_wildcard = Column(Boolean, default=False, nullable=False)
    cron_expr = Column(String(64), nullable=True)
    random_window = Column(String(64), nullable=True)
    enabled = Column(Boolean, default=True, nullable=False)
    # 整型 revision 仅用于 ORM 镜像行并发 CAS，不是业务修订（业务权威为 config_revision SHA-256）
    revision = Column(Integer, default=1, nullable=False)
    config_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("account_name", "task_name", name="uq_sign_task_account_name"),
        Index("ix_sign_task_active", "account_name", "enabled"),
    )


class SignTaskHistoryModel(Base):
    __tablename__ = "sign_task_histories"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), unique=True, nullable=False, index=True)
    account_name = Column(String(128), nullable=False, index=True)
    task_name = Column(String(128), nullable=False, index=True)
    status = Column(String(32), nullable=False)  # success, failed, timeout
    message = Column(Text, nullable=True)
    flow_logs_json = Column(Text, nullable=True)
    executed_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_history_lookup", "account_name", "task_name", "executed_at"),
        Index("ix_history_executed_id", "executed_at", "id"),
    )


class StorageMigrationRunModel(Base):
    __tablename__ = "storage_migration_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), unique=True, nullable=False, index=True)
    status = Column(String(32), nullable=False)  # COMPLETED, ROLLED_BACK
    scanned_count = Column(Integer, default=0)
    migrated_count = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), nullable=False)


class StorageMigrationItemModel(Base):
    __tablename__ = "storage_migration_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), nullable=False, index=True)
    account_name = Column(String(128), nullable=False)
    task_name = Column(String(128), nullable=False)
    source_sha256 = Column(String(64), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "run_id", "account_name", "task_name", name="uq_migration_item"
        ),
    )


def cas_update_sign_task(
    session: Any,
    task_id: int,
    expected_revision: int,
    **fields: Any,
) -> bool:
    """对单个签到任务 ORM 镜像行执行乐观锁条件更新（CAS）。

    整型 ``revision`` 仅用于镜像行并发控制（CAS），不是业务修订；任务配置的业务权威修订
    为 ``tg_signer.semantic.models.config_revision`` 计算的 SHA-256 哈希。

    仅当数据库中的 ``revision`` 与 ``expected_revision`` 一致时，才写入字段并在同一条
    UPDATE 中把 ``revision`` 自增 1。返回 True 表示本次更新生效；返回 False 表示版本
    已被其他写入者推进（并发冲突），调用方应重新读取后再决定是否重试。

    ``revision`` 由本函数自行维护，调用方不得在 ``fields`` 中传入。
    """
    if "revision" in fields:
        raise ValueError("revision 由 CAS 自身维护，不得由调用方指定")
    payload = {**fields, "revision": expected_revision + 1}
    updated = (
        session.query(SignTaskModel)
        .filter_by(id=task_id, revision=expected_revision)
        .update(payload)
    )
    return updated == 1
