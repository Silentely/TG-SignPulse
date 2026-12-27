import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    PersistenceBridge,
    UnitOfWork,
)


@pytest.fixture
def bridge_env(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'bridge.db'}",
        connect_args={"check_same_thread": False},
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    bridge = PersistenceBridge(session_factory_provider=lambda: factory)
    return engine, factory, bridge


def test_persistence_bridge_task_history_and_shadow_compare(bridge_env):
    _engine, factory, bridge = bridge_env

    # Auto-creates tables on first write if missing
    cfg = {
        "account_names": ["*"],
        "sign_at": "08:30",
        "range_start": "08:00",
        "range_end": "09:00",
        "enabled": True,
    }
    assert bridge.sync_task_config("acc1", "daily", cfg) is True
    cmp_ok = bridge.shadow_compare_task("acc1", "daily", cfg)
    assert cmp_ok["matched"] is True
    assert cmp_ok["revision"] == 1

    # Detect diff on shadow read without mutating DB
    cmp_diff = bridge.shadow_compare_task("acc1", "daily", {**cfg, "enabled": False})
    assert cmp_diff["matched"] is False
    assert "enabled" in cmp_diff["diffs"]

    # Record & clear history
    assert (
        bridge.record_task_history(
            "run_abc",
            "acc1",
            "daily",
            status="success",
            message="done",
            flow_logs=["step 1"],
            executed_at="2026-12-07T08:30:00Z",
        )
        is True
    )
    with UnitOfWork(factory) as uow:
        assert uow.histories.count_history(account_name="acc1", task_name="daily") == 1
    assert bridge.clear_task_history(account_name="acc1", task_name="daily") == 1
    assert bridge.delete_task_config("acc1", "daily") == 1
    assert (
        bridge.shadow_compare_task("acc1", "daily", cfg)["reason"] == "missing_in_orm"
    )


def test_wildcard_tombstone_repository(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'tombstone.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with UnitOfWork(factory, immediate_write=True) as uow:
        assert uow.tombstones.is_removed("acc1", "wc_task") is False
        uow.tombstones.record_removed(
            "acc1", "wc_task", parent_task_id="grp1", parent_revision=2
        )
        # Re-recording updates existing row without duplicating
        uow.tombstones.record_removed(
            "acc1", "wc_task", parent_task_id="grp1", parent_revision=3
        )
        uow.tombstones.record_removed("acc2", "wc_task")
        uow.commit()

    with UnitOfWork(factory) as uow:
        assert uow.tombstones.is_removed("acc1", "wc_task") is True
        assert set(uow.tombstones.list_all_keys()) == {
            ("acc1", "wc_task"),
            ("acc2", "wc_task"),
        }
        assert uow.tombstones.clear_removed("acc1", "wc_task") == 1
        assert uow.tombstones.clear_removed("*", "wc_task") == 1
        assert uow.tombstones.list_all_keys() == []
        uow.commit()


def test_persistence_bridge_rename_account_migrates_mirrors(bridge_env):
    """账号改名必须同步迁移任务、历史与通配墓碑，并写入被重写的新配置。"""
    _engine, factory, bridge = bridge_env
    cfg = {
        "account_names": ["old"],
        "sign_at": "08:30",
        "enabled": True,
    }
    assert bridge.sync_task_config("old", "daily", cfg) is True
    assert (
        bridge.record_task_history(
            "run_rename",
            "old",
            "daily",
            status="success",
            executed_at="2026-12-08T01:02:03Z",
        )
        is True
    )
    with UnitOfWork(factory, immediate_write=True) as uow:
        uow.tombstones.record_removed(
            "old", "wildcard_task", parent_task_id="parent", parent_revision=2
        )
        uow.commit()

    new_cfg = {"account_names": ["new"], "sign_at": "09:30", "enabled": True}
    result = bridge.rename_account(
        "old", "new", updated_tasks=[("new", "extra", new_cfg)]
    )
    assert result == {
        "tasks_migrated": 1,
        "tasks_updated": 1,
        "histories_updated": 1,
    }

    with UnitOfWork(factory) as uow:
        assert uow.tasks.get_by_key("old", "daily") is None
        assert uow.tasks.get_by_key("new", "daily") is not None
        assert uow.tasks.get_by_key("new", "extra") is not None
        assert uow.histories.count_history(account_name="new") == 1
        assert uow.histories.count_history(account_name="old") == 0
        assert uow.tombstones.is_removed("new", "wildcard_task") is True
        assert uow.tombstones.is_removed("old", "wildcard_task") is False


def test_persistence_bridge_invalid_inputs_and_failures(
    bridge_env, monkeypatch, caplog
):
    """非法入参与底层异常必须安全降级，不向调用方抛出。"""
    _engine, _factory, bridge = bridge_env
    assert bridge.sync_task_config("", "task", {"enabled": True}) is False
    assert bridge.delete_task_config("", "") == 0
    assert bridge.record_task_history("", "acc", "task", status="failed") is False
    assert bridge.rename_account("same", "same") == {
        "tasks_migrated": 0,
        "tasks_updated": 0,
        "histories_updated": 0,
    }

    def _raise():
        raise RuntimeError("db unavailable")

    broken = PersistenceBridge(session_factory_provider=_raise)
    assert broken.sync_task_config("acc", "task", {"enabled": True}) is False
    assert broken.delete_task_config("acc", "task") == 0
    assert broken.record_task_history("run", "acc", "task", status="failed") is False
    assert "db unavailable" not in caplog.text
    assert "RuntimeError" in caplog.text
    assert broken.rename_account("acc", "next") == {
        "tasks_migrated": 0,
        "tasks_updated": 0,
        "histories_updated": 0,
    }


def test_parse_iso_datetime_accepts_common_shapes():
    from datetime import datetime, timezone

    from backend.infrastructure.persistence.bridge import _parse_iso_datetime

    aware = _parse_iso_datetime(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    assert aware.tzinfo is not None
    from_z = _parse_iso_datetime("2026-01-02T03:04:05Z")
    assert from_z == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    from_naive = _parse_iso_datetime("2026-01-02T03:04:05")
    assert from_naive.tzinfo == timezone.utc
    # 空值与非法值回退到当前时间且不抛异常
    assert _parse_iso_datetime("").tzinfo == timezone.utc
    assert _parse_iso_datetime("not-a-date").year >= 2026


def test_persistence_bridge_clear_history_error_path(bridge_env):
    """清理历史遇到数据库错误时返回 0，不向调用方抛出。"""

    def _raise():
        raise RuntimeError("db unavailable")

    broken = PersistenceBridge(session_factory_provider=_raise)
    assert broken.clear_task_history(account_name="acc") == 0


def test_persistence_bridge_rename_skips_invalid_updated_tasks(bridge_env):
    """改名同步遇到非法 updated_tasks 条目应跳过，而非中断整批迁移。"""
    _engine, factory, bridge = bridge_env
    assert bridge.sync_task_config("old", "daily", {"enabled": True}) is True
    result = bridge.rename_account(
        "old",
        "new",
        updated_tasks=[("", "task", {}), ("new", "", {}), ("new", "task", "bad")],
    )
    assert result["tasks_migrated"] == 1
    assert result["tasks_updated"] == 0


def test_persistence_bridge_table_ensure_creates_missing_schema(tmp_path):
    """首次写入缺表时自动建表并重试，而不是直接失败。"""
    from sqlalchemy.exc import OperationalError

    engine = create_engine(
        f"sqlite:///{tmp_path / 'ensure.db'}",
        connect_args={"check_same_thread": False},
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    bridge = PersistenceBridge(session_factory_provider=lambda: factory)
    calls = {"count": 0}

    def _once_missing(factory_arg):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("no such table: tasks"))
        return "ok"

    assert bridge._run_with_table_ensure(_once_missing) == "ok"
    assert calls["count"] == 2
    from sqlalchemy import inspect

    assert "sign_tasks" in inspect(engine).get_table_names()
