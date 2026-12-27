from __future__ import annotations

import logging
import sqlite3
from typing import Callable, Optional

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import declarative_base, sessionmaker

from backend.core.config import get_settings
from backend.utils.time import utc_now_iso_z_seconds

logger = logging.getLogger("backend.database")

Base = declarative_base()

# 当前代码期望的数据库 schema 版本。新增结构变更时递增版本号并追加迁移函数。
SCHEMA_VERSION = 7

_engine: Optional[Engine] = None
_SessionLocal: Optional[sessionmaker] = None


def validate_database_url(url: str) -> None:
    """校验数据库 URL 与当前同步 SQLAlchemy 引擎的驱动匹配性。"""
    lowered = (url or "").strip().lower()
    if not (lowered.startswith("postgresql") or lowered.startswith("postgres")):
        return

    if "+asyncpg" in lowered:
        raise RuntimeError(
            "APP_DATABASE_URL 使用了异步驱动 '+asyncpg'，但当前数据库引擎为同步 SQLAlchemy。"
            "请改用同步驱动 postgresql+psycopg2:// 或 postgresql+psycopg://，"
            "或清空 APP_DATABASE_URL 回退 SQLite。"
        )

    import importlib

    try:
        if "+psycopg2" in lowered or lowered.startswith(
            ("postgresql://", "postgres://")
        ):
            importlib.import_module("psycopg2")
        elif "+psycopg" in lowered:
            importlib.import_module("psycopg")
    except ImportError as exc:
        raise RuntimeError(
            "APP_DATABASE_URL 指向 PostgreSQL，但当前环境未安装对应同步驱动。"
            "请安装 psycopg2-binary（或 psycopg[binary]），"
            "或清空 APP_DATABASE_URL 回退 SQLite。"
        ) from exc


def init_engine() -> None:
    global _engine, _SessionLocal
    if _engine is not None and _SessionLocal is not None:
        return

    settings = get_settings()
    url = settings.database_url
    connect_args = {}
    engine_kwargs: dict[str, object] = {
        "echo": False,
        "pool_pre_ping": True,
    }
    if settings.is_sqlite:
        connect_args = {"check_same_thread": False, "timeout": 30}
    else:
        validate_database_url(url)
        engine_kwargs["pool_recycle"] = 1800

    engine = create_engine(
        url,
        connect_args=connect_args,
        **engine_kwargs,
    )

    if settings.is_sqlite:

        @event.listens_for(engine, "handle_error")
        def track_sqlite_lock(context):
            # 扩展错误码的低 8 位为 SQLite 主错误码。
            error = context.original_exception
            error_code = getattr(error, "sqlite_errorcode", None)
            if error_code is None:
                # Python 3.10 的 sqlite3 异常没有原生错误码属性。
                is_lock_error = isinstance(error, sqlite3.OperationalError) and str(
                    error
                ).startswith(("database is locked", "database table is locked"))
            else:
                is_lock_error = error_code & 0xFF in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                )
            if is_lock_error:
                from tg_signer.runtime import get_runtime_context
                from tg_signer.runtime.diagnostics import RuntimeCounter

                get_runtime_context().telemetry.increment(
                    RuntimeCounter.SQLITE_LOCK_ERRORS
                )

        @event.listens_for(engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            from tg_signer.atomic_io import ensure_sqlite_permissions

            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=15000")
                cursor.execute("PRAGMA database_list")
                for _, name, path in cursor:
                    if name == "main" and path:
                        ensure_sqlite_permissions(path, 0o600)
            finally:
                cursor.close()

    _engine = engine
    _SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _migrate_to_v1(conn: Connection) -> None:
    """v1：收编历史上基于列存在性判断的 users 列补齐。

    全新库在 Base.metadata.create_all 后已包含这些列，本步骤为空操作；
    旧库则就地补列，已有数据保持不变。
    """
    inspector = inspect(conn)
    if "users" not in set(inspector.get_table_names()):
        return
    columns = {col["name"] for col in inspector.get_columns("users")}
    if "totp_secret" not in columns:
        logger.info("数据库迁移 v1：补齐 users.totp_secret 列")
        conn.execute(text("ALTER TABLE users ADD COLUMN totp_secret VARCHAR(64)"))
    if "token_epoch" not in columns:
        logger.info("数据库迁移 v1：补齐 users.token_epoch 列")
        conn.execute(
            text("ALTER TABLE users ADD COLUMN token_epoch INTEGER NOT NULL DEFAULT 1")
        )


def _migrate_to_v2(conn: Connection) -> None:
    """v2：补齐持久执行队列与调度计划表。

    旧版本库可能只在 JSON 文件里保存任务与调度状态；升级后需要能直接入队执行。
    ``create_all`` 会先于迁移执行，因此正常启动路径下本迁移通常是空操作；但
    独立迁移、备份恢复或手工升级时仍需由版本账本保证缺表可自愈。``checkfirst``
    保证重复执行（含并发/中断后重试）不会报错或清空已有队列数据。
    """
    from backend.models.execution import ExecutionQueueItemModel, SchedulePlanModel

    for model in (ExecutionQueueItemModel, SchedulePlanModel):
        model.__table__.create(bind=conn, checkfirst=True)


def _migrate_to_v3(conn: Connection) -> None:
    """v3：补齐持久 PulseFlow 执行/检查点/副作用回执表。

    durable 执行链路（持久 run + 每步检查点 + Operation Intent/Receipt）依赖
    ``flow_runs`` / ``flow_checkpoints`` / ``flow_operation_intents``。新库由
    ``Base.metadata.create_all`` 建出；旧库升级时由本迁移补建，``checkfirst``
    保证可重入且不覆盖已存在数据。
    """
    from backend.models.execution import (
        FlowCheckpointModel,
        FlowOperationIntentModel,
        FlowRunModel,
    )

    for model in (FlowRunModel, FlowCheckpointModel, FlowOperationIntentModel):
        model.__table__.create(bind=conn, checkfirst=True)


def _migrate_to_v4(conn: Connection) -> None:
    from backend.models.debug_session import DebugSessionModel

    DebugSessionModel.__table__.create(bind=conn, checkfirst=True)


def _migrate_to_v5(conn: Connection) -> None:
    """v5：TOTP 恢复码列 + 将 totp_secret 扩为 Text 以容纳 Fernet 密文。

    SQLite 不强制列长度，无需改列类型；PostgreSQL 需显式扩列，否则旧
    VARCHAR(64) 会截断 ``fernet:`` 密文导致无法解密。
    """
    inspector = inspect(conn)
    if "users" not in set(inspector.get_table_names()):
        return
    columns = {col["name"] for col in inspector.get_columns("users")}
    if "totp_recovery_codes" not in columns:
        logger.info("数据库迁移 v5：补齐 users.totp_recovery_codes 列")
        conn.execute(text("ALTER TABLE users ADD COLUMN totp_recovery_codes TEXT"))
    if conn.dialect.name in ("postgresql", "postgres") and "totp_secret" in columns:
        conn.execute(text("ALTER TABLE users ALTER COLUMN totp_secret TYPE TEXT"))


def _migrate_to_v6(conn: Connection) -> None:
    from backend.models.passkey import PasskeyCredential

    PasskeyCredential.__table__.create(bind=conn, checkfirst=True)


def _migrate_to_v7(conn: Connection) -> None:
    """补齐运行记录和签到历史按时间、主键倒序分页所需的索引。"""
    from backend.models.execution import FlowRunModel
    from backend.models.sign_task import SignTaskHistoryModel

    # 独立迁移旧库时可能尚未执行 create_all。
    for model in (FlowRunModel, SignTaskHistoryModel):
        model.__table__.create(bind=conn, checkfirst=True)
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_created_id "
        "ON flow_runs (created_at, id)",
        "CREATE INDEX IF NOT EXISTS ix_flow_runs_status_created_id "
        "ON flow_runs (execution_status, created_at, id)",
        "CREATE INDEX IF NOT EXISTS ix_history_executed_id "
        "ON sign_task_histories (executed_at, id)",
    ):
        conn.execute(text(statement))


# 版本号 -> 迁移函数。必须连续覆盖 1..SCHEMA_VERSION，缺失时启动报错。
MIGRATIONS: dict[int, Callable[[Connection], None]] = {
    1: _migrate_to_v1,
    2: _migrate_to_v2,
    3: _migrate_to_v3,
    4: _migrate_to_v4,
    5: _migrate_to_v5,
    6: _migrate_to_v6,
    7: _migrate_to_v7,
}

_SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at VARCHAR(64) NOT NULL
)
"""


def _applied_schema_versions(conn: Connection) -> set[int]:
    rows = conn.execute(text("SELECT version FROM schema_version")).fetchall()
    return {int(row[0]) for row in rows}


def run_migrations(engine: Optional[Engine] = None) -> None:
    """按版本号账本执行未完成的数据库迁移。

    旧库无需人工干预即可从 v0 升级到当前版本；同一库重复执行为空操作。
    缺失迁移函数或数据库版本高于程序时直接抛错，避免静默跳过。
    """
    if engine is None:
        engine = get_engine()

    try:
        with engine.begin() as conn:
            conn.execute(text(_SCHEMA_VERSION_DDL))
            applied = _applied_schema_versions(conn)
            current_version = max(applied, default=0)
            if current_version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"数据库 schema 版本 v{current_version} 高于当前程序支持的 "
                    f"v{SCHEMA_VERSION}，请升级程序版本后再启动"
                )

            for version in range(1, SCHEMA_VERSION + 1):
                if version in applied:
                    continue
                migrate = MIGRATIONS.get(version)
                if migrate is None:
                    raise RuntimeError(f"Missing schema migration for v{version}")
                migrate(conn)
                conn.execute(
                    text(
                        "INSERT INTO schema_version (version, applied_at) "
                        "VALUES (:version, :applied_at)"
                    ),
                    {"version": version, "applied_at": utc_now_iso_z_seconds()},
                )
                logger.info("数据库迁移：已应用 v%s", version)
    except Exception as exc:
        logger.error("数据库迁移失败: %s", exc, exc_info=True)
        raise


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    return _engine  # type: ignore[return-value]


def dispose_database_connections() -> None:
    """停机时释放连接池，使文件 SQLite 正常关闭并合并 WAL。"""
    engine = _engine
    if engine is None:
        return
    url = engine.url
    if engine.dialect.name == "sqlite" and (
        not url.database
        or url.database.removeprefix("file:") == ":memory:"
        or url.query.get("mode") == "memory"
    ):
        return
    engine.dispose()


def get_session_local() -> sessionmaker:
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal  # type: ignore[return-value]


def get_db():
    session_local = get_session_local()
    db = session_local()
    try:
        yield db
    finally:
        db.close()
