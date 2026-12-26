"""数据库 schema 版本账本测试。

覆盖:
- 全新库/旧库都能升级到当前版本并写入 schema_version
- 重复执行幂等，不重复登记版本
- 缺失迁移函数、数据库版本超前时明确报错
- 迁移按版本号升序执行
"""

import sqlite3
from datetime import datetime

import pytest
from sqlalchemy import create_engine, insert, inspect, select, text
from sqlalchemy.orm import Session

import backend.core.database as database
from backend.models.execution import FlowRunModel
from backend.models.passkey import PasskeyCredential
from backend.models.sign_task import SignTaskHistoryModel
from backend.models.user import User
from backend.services.backup_archive import (
    create_backup_tarball,
    extract_backup_archive,
)


def _fresh_engine(tmp_path, name="fresh.db"):
    db_file = tmp_path / name
    engine = create_engine(f"sqlite:///{db_file}")
    database.Base.metadata.create_all(bind=engine)
    return engine


def _legacy_users_engine(tmp_path, name="legacy.db"):
    """构造缺 totp_secret / token_epoch 的旧库，并写入一条用户数据。"""
    db_file = tmp_path / name
    raw = sqlite3.connect(db_file)
    raw.execute(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            created_at DATETIME NOT NULL
        )
        """
    )
    raw.execute(
        """
        INSERT INTO users (username, password_hash, created_at)
        VALUES ('legacy_user', 'hashed_pw', '2026-01-01 00:00:00')
        """
    )
    raw.commit()
    raw.close()
    return create_engine(f"sqlite:///{db_file}")


def _schema_rows(engine):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT version FROM schema_version ORDER BY version")
        ).fetchall()


def test_fresh_database_records_current_version_and_is_idempotent(tmp_path):
    engine = _fresh_engine(tmp_path)

    database.run_migrations(engine)
    database.run_migrations(engine)  # 幂等：重复执行不报错、不重复登记

    inspector = inspect(engine)
    assert {"schema_version", "passkey_credentials"} <= set(inspector.get_table_names())
    rows = _schema_rows(engine)
    assert [int(row[0]) for row in rows] == list(range(1, database.SCHEMA_VERSION + 1))
    assert {"execution_queue", "schedule_plans"} <= set(inspector.get_table_names())
    assert {
        "flow_runs",
        "flow_checkpoints",
        "flow_operation_intents",
    } <= set(inspector.get_table_names())

    columns = {col["name"] for col in inspector.get_columns("users")}
    assert {"totp_secret", "totp_recovery_codes", "token_epoch"} <= columns


def test_legacy_database_upgrades_without_data_loss(tmp_path):
    engine = _legacy_users_engine(tmp_path)

    database.run_migrations(engine)

    inspector = inspect(engine)
    columns = {col["name"] for col in inspector.get_columns("users")}
    assert {"totp_secret", "totp_recovery_codes", "token_epoch"} <= columns
    assert {"execution_queue", "schedule_plans"} <= set(inspector.get_table_names())
    assert {
        "flow_runs",
        "flow_checkpoints",
        "flow_operation_intents",
    } <= set(inspector.get_table_names())
    assert [int(row[0]) for row in _schema_rows(engine)] == list(
        range(1, database.SCHEMA_VERSION + 1)
    )

    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT username, token_epoch FROM users WHERE username='legacy_user'")
        ).one()
    assert row[0] == "legacy_user"
    assert int(row[1]) == 1

    # 升级后再次执行不产生变化
    database.run_migrations(engine)
    assert len(_schema_rows(engine)) == database.SCHEMA_VERSION


def test_missing_migration_function_raises(tmp_path, monkeypatch):
    engine = _fresh_engine(tmp_path, "missing.db")
    monkeypatch.setattr(database, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(
        database,
        "MIGRATIONS",
        {1: database._migrate_to_v1, 2: database._migrate_to_v2},
    )

    with pytest.raises(RuntimeError, match="Missing schema migration for v3"):
        database.run_migrations(engine)


def test_database_newer_than_program_is_rejected(tmp_path):
    engine = _fresh_engine(tmp_path, "future.db")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE schema_version ("
                "version INTEGER PRIMARY KEY, applied_at VARCHAR(64) NOT NULL)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (99, '2026-01-01T00:00:00Z')"
            )
        )

    with pytest.raises(RuntimeError, match="高于当前程序支持"):
        database.run_migrations(engine)


@pytest.mark.parametrize("supported_version", [3, 5, 6])
def test_schema_v7_is_rejected_by_older_program(
    tmp_path, monkeypatch, supported_version
):
    engine = _fresh_engine(tmp_path)
    database.run_migrations(engine)
    monkeypatch.setattr(database, "SCHEMA_VERSION", supported_version)

    with pytest.raises(
        RuntimeError,
        match=rf"^数据库 schema 版本 v7 高于当前程序支持的 v{supported_version}，请升级程序版本后再启动$",
    ):
        database.run_migrations(engine)

    assert [row[0] for row in _schema_rows(engine)] == list(range(1, 8))
    assert inspect(engine).has_table("passkey_credentials")


def test_legacy_database_without_queue_tables_self_heals_and_is_reentrant(
    tmp_path,
):
    """旧库升级：不依赖 create_all，也能由版本化迁移补出队列/计划表。"""
    engine = _legacy_users_engine(tmp_path, "legacy_queue.db")

    inspector = inspect(engine)
    assert "execution_queue" not in inspector.get_table_names()
    assert "schedule_plans" not in inspector.get_table_names()

    database.run_migrations(engine)
    inspector = inspect(engine)
    assert {"execution_queue", "schedule_plans"} <= set(inspector.get_table_names())
    assert [int(row[0]) for row in _schema_rows(engine)] == list(
        range(1, database.SCHEMA_VERSION + 1)
    )

    # 可重入：重复迁移不改动已存在的队列数据
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO execution_queue ("
                "job_id, account_name, task_name, trigger_source, "
                "idempotency_key, priority, status, available_at, fencing_token, "
                "attempt, max_attempts, created_at, updated_at"
                ") VALUES ("
                "'job_legacy', 'acc', 'task', 'scheduled', 'idem_legacy', 0, "
                "'queued', 0, 0, 0, 3, '2026-01-01 00:00:00', "
                "'2026-01-01 00:00:00')"
            )
        )
    database.run_migrations(engine)
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT COUNT(*) FROM execution_queue")).scalar_one() == 1
        )
    assert [int(row[0]) for row in _schema_rows(engine)] == list(
        range(1, database.SCHEMA_VERSION + 1)
    )


def test_migrations_run_in_version_order(tmp_path, monkeypatch):
    engine = _fresh_engine(tmp_path, "ordered.db")
    order = []

    def step_one(conn):
        order.append(1)

    def step_two(conn):
        order.append(2)

    monkeypatch.setattr(database, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(database, "MIGRATIONS", {1: step_one, 2: step_two})

    database.run_migrations(engine)

    assert order == [1, 2]
    assert [int(row[0]) for row in _schema_rows(engine)] == [1, 2]


def test_legacy_database_without_durable_tables_self_heals_and_is_reentrant(
    tmp_path,
):
    """旧库升级：不需要 create_all，也由版本化迁移补出 durable 表，且可重入。"""
    engine = _legacy_users_engine(tmp_path, "legacy_durable.db")
    # 模拟 v2 库：已有队列/计划表，还没有 flow_*（v3 才引入）。
    from backend.models.execution import ExecutionQueueItemModel, SchedulePlanModel

    with engine.begin() as conn:
        for model in (ExecutionQueueItemModel, SchedulePlanModel):
            model.__table__.create(bind=conn, checkfirst=True)

    inspector = inspect(engine)
    assert "flow_runs" not in inspector.get_table_names()

    database.run_migrations(engine)
    inspector = inspect(engine)
    assert {
        "flow_runs",
        "flow_checkpoints",
        "flow_operation_intents",
    } <= set(inspector.get_table_names())
    assert [int(row[0]) for row in _schema_rows(engine)] == list(
        range(1, database.SCHEMA_VERSION + 1)
    )

    # 可重入：重复迁移不导致重复表或数据变化。
    database.run_migrations(engine)
    assert len(_schema_rows(engine)) == database.SCHEMA_VERSION
    assert {
        "flow_runs",
        "flow_checkpoints",
        "flow_operation_intents",
    } <= set(inspector.get_table_names())


def test_v4_database_migrates_recovery_codes_column_without_data_loss(tmp_path):
    """v4 旧库升级到 v5：补齐 totp_recovery_codes 列且保留原 TOTP 数据，重复执行幂等。"""
    db_file = tmp_path / "v4_recovery.db"
    raw = sqlite3.connect(db_file)
    raw.execute(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            totp_secret VARCHAR(64),
            token_epoch INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL
        )
        """
    )
    raw.execute(
        """
        INSERT INTO users (username, password_hash, totp_secret, token_epoch, created_at)
        VALUES ('legacy_totp', 'hashed_pw', 'JBSWY3DPEHPK3PXP', 2, '2026-01-01 00:00:00')
        """
    )
    raw.execute(
        """
        CREATE TABLE schema_version (
            version INTEGER PRIMARY KEY,
            applied_at VARCHAR(64) NOT NULL
        )
        """
    )
    for version in range(1, 5):
        raw.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, "2026-01-01T00:00:00Z"),
        )
    raw.commit()
    raw.close()

    engine = create_engine(f"sqlite:///{db_file}")
    database.run_migrations(engine)
    database.run_migrations(engine)  # 幂等

    inspector = inspect(engine)
    columns = {col["name"] for col in inspector.get_columns("users")}
    assert "totp_recovery_codes" in columns
    assert [int(row[0]) for row in _schema_rows(engine)] == list(
        range(1, database.SCHEMA_VERSION + 1)
    )

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT username, totp_secret, token_epoch FROM users "
                "WHERE username='legacy_totp'"
            )
        ).one()
    assert row[0] == "legacy_totp"
    assert row[1] == "JBSWY3DPEHPK3PXP"
    assert int(row[2]) == 2


def _v3_engine_with_fixtures(tmp_path, name="v3.db"):
    """构造 v2.11.0 形态的 v3 库（无 v4/v5 结构），并写入可识别的合成数据。"""
    from backend.models.execution import (
        ExecutionQueueItemModel,
        FlowCheckpointModel,
        FlowOperationIntentModel,
        FlowRunModel,
        SchedulePlanModel,
    )

    db_file = tmp_path / name
    raw = sqlite3.connect(db_file)
    raw.execute(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            totp_secret VARCHAR(64),
            token_epoch INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL
        )
        """
    )
    raw.execute(
        "INSERT INTO users (username, password_hash, totp_secret, token_epoch, "
        "created_at) VALUES ('fixture_v3_user', 'SYNTHETIC-HASH-NOT-REAL', NULL, 7, "
        "'2026-12-14 12:00:00')"
    )
    raw.execute(
        """
        CREATE TABLE schema_version (
            version INTEGER PRIMARY KEY,
            applied_at VARCHAR(64) NOT NULL
        )
        """
    )
    for version in range(1, 4):
        raw.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
            (version, "2026-12-14T12:00:00Z"),
        )
    raw.commit()
    raw.close()

    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        for model in (
            ExecutionQueueItemModel,
            SchedulePlanModel,
            FlowRunModel,
            FlowCheckpointModel,
            FlowOperationIntentModel,
        ):
            model.__table__.create(bind=conn, checkfirst=True)
        conn.execute(
            text(
                "INSERT INTO execution_queue ("
                "job_id, account_name, task_name, trigger_source, "
                "idempotency_key, priority, status, available_at, fencing_token, "
                "attempt, max_attempts, payload_json, created_at, updated_at"
                ") VALUES ("
                "'fixture-job-v3', 'fixture_account', 'fixture_task', 'scheduled', "
                "'fixture-idem-v3', 0, 'queued', 0.0, 0, 0, 3, '{\"fixture\":\"v3\"}', "
                "'2026-12-14 12:00:00', '2026-12-14 12:00:00')"
            )
        )
    return engine


def test_v3_database_upgrades_to_current_preserving_synthetic_data(tmp_path):
    """v2.11.0 的 v3 库直升当前版本，补齐结构并保留旧数据。"""
    engine = _v3_engine_with_fixtures(tmp_path)

    inspector = inspect(engine)
    assert "flow_debug_sessions" not in inspector.get_table_names()
    columns = {col["name"] for col in inspector.get_columns("users")}
    assert "totp_recovery_codes" not in columns
    assert [int(row[0]) for row in _schema_rows(engine)] == [1, 2, 3]

    database.run_migrations(engine)

    inspector = inspect(engine)
    assert "flow_debug_sessions" in inspector.get_table_names()
    columns = {col["name"] for col in inspector.get_columns("users")}
    assert "totp_recovery_codes" in columns
    assert [int(row[0]) for row in _schema_rows(engine)] == list(range(1, 8))
    with engine.connect() as conn:
        user = conn.execute(
            text(
                "SELECT username, password_hash, token_epoch FROM users "
                "WHERE username='fixture_v3_user'"
            )
        ).one()
        assert user[0] == "fixture_v3_user"
        assert user[1] == "SYNTHETIC-HASH-NOT-REAL"
        assert int(user[2]) == 7
        queued = conn.execute(
            text(
                "SELECT job_id, status, payload_json FROM execution_queue "
                "WHERE job_id='fixture-job-v3'"
            )
        ).one()
        assert queued[0] == "fixture-job-v3"
        assert queued[1] == "queued"
        assert queued[2] == '{"fixture":"v3"}'

    # 幂等：再次启动不会重复登记版本或改动数据
    database.run_migrations(engine)
    assert [int(row[0]) for row in _schema_rows(engine)] == list(range(1, 8))
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT COUNT(*) FROM execution_queue")).scalar_one() == 1
        )


def _upgrade_to_v5(engine, monkeypatch):
    with monkeypatch.context() as version:
        version.setattr(database, "SCHEMA_VERSION", 5)
        database.run_migrations(engine)


def test_v6_upgrade_adds_seek_indexes_and_preserves_records(tmp_path, monkeypatch):
    engine = _fresh_engine(tmp_path)
    expected_indexes = {
        "ix_flow_runs_created_id": ("flow_runs", ["created_at", "id"]),
        "ix_flow_runs_status_created_id": (
            "flow_runs",
            ["execution_status", "created_at", "id"],
        ),
        "ix_history_executed_id": ("sign_task_histories", ["executed_at", "id"]),
    }
    inspector = inspect(engine)
    for name, (table, columns) in expected_indexes.items():
        assert {i["name"]: i["column_names"] for i in inspector.get_indexes(table)}[
            name
        ] == columns

    with monkeypatch.context() as version:
        version.setattr(database, "SCHEMA_VERSION", 6)
        database.run_migrations(engine)
    stamp = datetime(2026, 12, 14, 12)
    with engine.begin() as conn:
        for name in expected_indexes:
            conn.execute(text(f"DROP INDEX {name}"))
        conn.execute(
            insert(FlowRunModel).values(
                run_id="v6-flow",
                account_name="fixture",
                task_name="daily",
                execution_status="pending",
                snapshot_sha256="fixture",
                snapshot_json="{}",
                created_at=stamp,
                updated_at=stamp,
            )
        )
        conn.execute(
            insert(SignTaskHistoryModel).values(
                run_id="v6-history",
                account_name="fixture",
                task_name="daily",
                status="success",
                executed_at=stamp,
            )
        )
        # 模拟迁移已建出一个索引，但尚未登记 v7。
        conn.execute(
            text("CREATE INDEX ix_flow_runs_created_id ON flow_runs (created_at, id)")
        )
    assert [row[0] for row in _schema_rows(engine)] == list(range(1, 7))

    database.run_migrations(engine)
    database.run_migrations(engine)

    assert [row[0] for row in _schema_rows(engine)] == list(range(1, 8))
    inspector = inspect(engine)
    for name, (table, columns) in expected_indexes.items():
        assert {i["name"]: i["column_names"] for i in inspector.get_indexes(table)}[
            name
        ] == columns

    seek_queries = {
        "ix_flow_runs_created_id": (
            "SELECT * FROM flow_runs WHERE (created_at, id) < (:stamp, 2) "
            "ORDER BY created_at DESC, id DESC LIMIT 10"
        ),
        "ix_flow_runs_status_created_id": (
            "SELECT * FROM flow_runs WHERE execution_status = 'pending' "
            "AND (created_at, id) < (:stamp, 2) "
            "ORDER BY created_at DESC, id DESC LIMIT 10"
        ),
        "ix_history_executed_id": (
            "SELECT * FROM sign_task_histories WHERE (executed_at, id) < (:stamp, 2) "
            "ORDER BY executed_at DESC, id DESC LIMIT 10"
        ),
    }
    with engine.connect() as conn:
        assert conn.execute(select(FlowRunModel.run_id)).scalar_one() == "v6-flow"
        assert (
            conn.execute(select(SignTaskHistoryModel.run_id)).scalar_one()
            == "v6-history"
        )
        for index, query in seek_queries.items():
            steps = conn.execute(
                text(f"EXPLAIN QUERY PLAN {query}"),
                {"stamp": "2026-12-14 12:00:00.000000"},
            )
            plan = [row[3] for row in steps]
            assert any("SEARCH" in step and index in step for step in plan)
            assert not any("TEMP B-TREE" in step for step in plan)


def test_v5_backup_restore_upgrades_to_v7_and_preserves_passkey(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    engine = _v3_engine_with_fixtures(data_dir, "db.sqlite")
    _upgrade_to_v5(engine, monkeypatch)
    assert [row[0] for row in _schema_rows(engine)] == [1, 2, 3, 4, 5]
    assert not inspect(engine).has_table("passkey_credentials")

    v5_backup = create_backup_tarball(
        data_dir, tmp_path / "v5.tar.gz", paths=["db.sqlite"]
    )
    upgraded_dir = tmp_path / "upgraded"
    assert extract_backup_archive(v5_backup, upgraded_dir) == 1
    upgraded = create_engine(f"sqlite:///{upgraded_dir / 'db.sqlite'}")
    database.run_migrations(upgraded)
    assert [row[0] for row in _schema_rows(upgraded)] == list(range(1, 8))
    with Session(upgraded) as session:
        user = session.execute(
            select(User).where(User.username == "fixture_v3_user")
        ).scalar_one()
        assert user.token_epoch == 7
        session.add(
            PasskeyCredential(
                user_id=user.id,
                credential_id="fixture-credential",
                public_key="fixture-public-key",
                name="测试密钥",
                aaguid="00000000-0000-0000-0000-000000000000",
                transports=["internal"],
                sign_count=3,
                backup_eligible=True,
                backup_state=True,
            )
        )
        session.commit()

    # 模拟表已创建但迁移记录缺失后重试，用已有记录验证幂等性。
    with upgraded.begin() as conn:
        conn.execute(text("DELETE FROM schema_version WHERE version=6"))
    database.run_migrations(upgraded)
    database.run_migrations(upgraded)
    assert [row[0] for row in _schema_rows(upgraded)] == list(range(1, 8))

    v7_backup = create_backup_tarball(
        upgraded_dir, tmp_path / "v7.tar.gz", paths=["db.sqlite"]
    )
    restored_dir = tmp_path / "restored"
    assert extract_backup_archive(v7_backup, restored_dir) == 1
    restored = create_engine(f"sqlite:///{restored_dir / 'db.sqlite'}")
    database.run_migrations(restored)
    with Session(restored) as session:
        credential, username = session.execute(
            select(PasskeyCredential, User.username).join(
                User, PasskeyCredential.user_id == User.id
            )
        ).one()
        assert username == "fixture_v3_user"
        assert credential.credential_id == "fixture-credential"
        assert credential.public_key == "fixture-public-key"
        assert credential.transports == ["internal"]
        assert credential.sign_count == 3
        assert credential.backup_eligible and credential.backup_state


def test_v2110_schema_guard_rejects_v5_and_ledger_edit_is_not_rollback(
    tmp_path, monkeypatch
):
    """SCHEMA_VERSION=3 的旧程序拒绝 v5 库；只删 schema_version 行仍留 v4/v5 结构。"""
    engine = _legacy_users_engine(tmp_path, "v5_guard.db")
    _upgrade_to_v5(engine, monkeypatch)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (username, password_hash, token_epoch, created_at) "
                "VALUES ('fixture_v5_user', 'SYNTHETIC-HASH-NOT-REAL', 1, "
                "'2026-12-19 00:00:00')"
            )
        )
        conn.execute(
            text(
                "UPDATE users SET totp_recovery_codes='[]' "
                "WHERE username='fixture_v5_user'"
            )
        )

    monkeypatch.setattr(database, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(
        database,
        "MIGRATIONS",
        {
            1: database._migrate_to_v1,
            2: database._migrate_to_v2,
            3: database._migrate_to_v3,
        },
    )

    with pytest.raises(
        RuntimeError,
        match="数据库 schema 版本 v5 高于当前程序支持的 v3，请升级程序版本后再启动",
    ):
        database.run_migrations(engine)
    assert [int(row[0]) for row in _schema_rows(engine)] == [1, 2, 3, 4, 5]

    # 只删除最高版本行仍被拒绝：只要存在 v4 记录，max(applied)=4 > 3。
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM schema_version WHERE version=5"))
    with pytest.raises(
        RuntimeError,
        match="数据库 schema 版本 v4 高于当前程序支持的 v3，请升级程序版本后再启动",
    ):
        database.run_migrations(engine)

    # 再把 4/5 都删掉：旧程序能启动，但 v4/v5 表、列与数据全部残留，不是回滚。
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM schema_version WHERE version=4"))
    database.run_migrations(engine)
    assert [int(row[0]) for row in _schema_rows(engine)] == [1, 2, 3]
    inspector = inspect(engine)
    assert "flow_debug_sessions" in inspector.get_table_names()
    columns = {col["name"] for col in inspector.get_columns("users")}
    assert "totp_recovery_codes" in columns
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT totp_recovery_codes FROM users WHERE username='fixture_v5_user'"
            )
        ).one()
        assert row[0] == "[]"
