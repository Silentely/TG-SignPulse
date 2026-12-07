import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import (
    StorageMigrationOrchestrator,
    UnitOfWork,
)


@pytest.fixture
def migration_env(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mig.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    signs_dir = tmp_path / ".signer" / "signs"
    signs_dir.mkdir(parents=True)
    return tmp_path, signs_dir, factory


def _write_task(signs_dir: Path, account: str, task: str, payload: dict) -> Path:
    tdir = signs_dir / account / task
    tdir.mkdir(parents=True, exist_ok=True)
    cfg = tdir / "config.json"
    cfg.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return cfg


def test_full_nine_stage_migration_idempotent_and_rollback(migration_env):
    tmp_path, signs_dir, factory = migration_env
    cfg1 = _write_task(
        signs_dir,
        "acc1",
        "daily_a",
        {
            "account_names": ["*"],
            "sign_at": "08:00",
            "range_start": "08:00",
            "range_end": "09:00",
            "enabled": True,
        },
    )
    cfg2 = _write_task(
        signs_dir,
        "acc2",
        "daily_b",
        {
            "account_name": "acc2",
            "sign_at": "09:30",
            "random_seconds": 120,
            "enabled": False,
        },
    )

    orch = StorageMigrationOrchestrator(
        signs_dir,
        session_factory_provider=lambda: factory,
        state_file=tmp_path / "state.json",
    )

    # 1. Preflight
    pre = orch.preflight()
    assert pre["ok"] is True
    assert pre["schema_version"] == 1
    assert pre["active_storage_mode"] == "json"

    # 2. Backup (source files untouched)
    bak = orch.backup(tmp_path / "backups", run_id="run_test01")
    assert bak["file_count"] == 2
    assert (Path(bak["backup_dir"]) / "manifest.json").exists()

    # 3. Inventory
    inv = orch.inventory()
    assert inv.scanned_count == 2
    assert len(inv.items) == 2
    assert inv.failed_files == []

    # 4. Backfill (re-entrant & idempotent)
    bf1 = orch.backfill(inv, run_id="run_test01")
    assert bf1["migrated_count"] == 2
    assert bf1["skipped_count"] == 0

    bf2 = orch.backfill(inv, run_id="run_test02")
    assert bf2["migrated_count"] == 0
    assert bf2["skipped_count"] == 2

    # 5. Validation + 6. Shadow Read
    val = orch.validate(inv)
    assert val.ok is True
    assert val.matched_count == 2

    shadow = orch.shadow_read(inv)
    assert shadow["ok"] is True
    assert shadow["compared_count"] == 2

    # 7. Controlled Cutover + 8. Verify
    cut = orch.cutover("run_test01", inv)
    assert cut["ok"] is True
    assert orch.get_storage_mode() == "orm"

    ver = orch.verify(inv)
    assert ver["ok"] is True

    # Simulate post-cutover modification to daily_b (revision 1 -> 2)
    with UnitOfWork(factory) as uow:
        row_b = uow.tasks.get_by_key("acc2", "daily_b")
        assert row_b is not None
        assert uow.tasks.cas_update(row_b.id, row_b.revision, enabled=True) is True
        uow.commit()

    # 9. Rollback: deletes unmodified daily_a (rev=1), preserves modified daily_b (rev=2),
    # restores storage_mode to json, and leaves original JSON files intact.
    rb = orch.rollback("run_test01")
    assert rb["status"] == "success"
    assert rb["rolled_back_count"] == 1
    assert rb["preserved_modified_count"] == 1
    assert orch.get_storage_mode() == "json"
    assert cfg1.exists() and cfg2.exists()

    # Repeating rollback fails cleanly
    rb_again = orch.rollback("run_test01")
    assert rb_again["status"] == "error"


def test_cutover_blocked_when_validation_fails(migration_env):
    tmp_path, signs_dir, factory = migration_env
    _write_task(signs_dir, "acc1", "t1", {"sign_at": "08:00", "enabled": True})
    orch = StorageMigrationOrchestrator(
        signs_dir,
        session_factory_provider=lambda: factory,
        state_file=tmp_path / "state.json",
    )
    inv = orch.inventory()
    # Do not backfill -> validation must fail and block cutover
    cut = orch.cutover("run_missing", inv)
    assert cut["ok"] is False
    assert cut["reason"] == "validation_failed"
    assert orch.get_storage_mode() == "json"


def test_inventory_records_corrupted_json_without_crashing(migration_env):
    tmp_path, signs_dir, factory = migration_env
    bad_dir = signs_dir / "acc_bad" / "broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "config.json").write_text("{not-valid-json", encoding="utf-8")

    orch = StorageMigrationOrchestrator(
        signs_dir,
        session_factory_provider=lambda: factory,
        state_file=tmp_path / "state.json",
    )
    inv = orch.inventory()
    assert inv.scanned_count == 1
    assert len(inv.items) == 0
    assert len(inv.failed_files) == 1
