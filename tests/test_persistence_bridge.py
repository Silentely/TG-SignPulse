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
