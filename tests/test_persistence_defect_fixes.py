import json
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

import backend.core.database as db_mod
from backend.models.sign_task import (
    SignTaskHistoryModel,
    SignTaskModel,
    StorageMigrationItemModel,
    StorageMigrationRunModel,
)
from backend.services.config import ConfigService
from backend.services.config_mixins import _SECRET_FIELD_NAMES
from backend.services.semantic.store import SemanticStore
from tools.migrate_json_to_orm import extract_task_orm_fields


def test_export_all_configs_redacts_api_hash(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from backend.core.config import get_settings

    get_settings.cache_clear()
    try:
        svc = ConfigService()
        svc.save_telegram_config(api_id=123456, api_hash="secret_hash_abcdef123456")
        exported_raw = svc.export_all_configs()
        assert "secret_hash_abcdef123456" not in exported_raw
        exported = json.loads(exported_raw)
        tg_block = exported.get("telegram") or {}
        assert "api_hash" in _SECRET_FIELD_NAMES
        assert tg_block.get("api_hash") != "secret_hash_abcdef123456"
    finally:
        get_settings.cache_clear()


def test_database_url_validation_rejects_asyncpg_and_checks_sync_drivers():
    with pytest.raises(RuntimeError, match="asyncpg"):
        db_mod.validate_database_url("postgresql+asyncpg://user:pass@localhost/db")

    with pytest.raises(RuntimeError, match="asyncpg"):
        db_mod.validate_database_url("postgres+asyncpg://user:pass@localhost/db")

    # Sync PostgreSQL URLs check driver presence cleanly
    with pytest.raises(RuntimeError, match="psycopg2-binary"):
        db_mod.validate_database_url("postgresql+psycopg2://user:pass@localhost/db")

    # SQLite URL passes validation without error
    db_mod.validate_database_url("sqlite:///tmp/test.db")


def test_orm_models_compile_cleanly_for_postgresql_dialect():
    pg_dialect = postgresql.dialect()
    for model in (
        SignTaskModel,
        SignTaskHistoryModel,
        StorageMigrationRunModel,
        StorageMigrationItemModel,
    ):
        ddl = str(CreateTable(model.__table__).compile(dialect=pg_dialect))
        assert model.__tablename__ in ddl


def test_semantic_store_read_methods_do_not_write_disk(tmp_path, monkeypatch):
    store = SemanticStore(tmp_path)
    obs_id = store.append({"scope": "acc:task", "kind": "button", "request_key": "k1"})
    store.save_baseline({"scope": "acc:task", "config_revision": "rev1", "score": 0.9})
    s_id = store.save_suggestion({"scope": "acc:task", "status": "pending"})

    write_calls = 0
    import backend.services.semantic.store as store_mod

    orig_write = store_mod.write_json_atomic

    def counting_write(*args, **kwargs):
        nonlocal write_calls
        write_calls += 1
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(store_mod, "write_json_atomic", counting_write)

    assert store.list_observations(scope="acc:task")["total"] == 1
    assert store.get_capacity_stats()["monitor_keys_count"] == 0
    assert store.get_baseline(scope="acc:task", config_revision="rev1")["score"] == 0.9
    assert store.get_suggestion(s_id)["id"] == s_id
    assert len(store.list_suggestions(scope="acc:task")) == 1
    assert obs_id
    assert write_calls == 0


def test_extract_task_orm_fields_maps_production_and_legacy_schemas():
    prod_range = {
        "account_names": ["*"],
        "sign_at": "08:30",
        "range_start": "08:00",
        "range_end": "09:30",
        "enabled": True,
    }
    mapped = extract_task_orm_fields(prod_range)
    assert mapped == {
        "is_wildcard": True,
        "cron_expr": "08:30",
        "random_window": "08:00-09:30",
        "enabled": True,
    }

    prod_jitter = {
        "account_name": "acc1",
        "sign_at": "0 9 * * *",
        "random_seconds": 300,
        "enabled": False,
    }
    mapped_j = extract_task_orm_fields(prod_jitter)
    assert mapped_j == {
        "is_wildcard": False,
        "cron_expr": "0 9 * * *",
        "random_window": "300s",
        "enabled": False,
    }

    legacy = {
        "is_wildcard": True,
        "cron": "0 7 * * *",
        "random_window": "10m",
        "enabled": True,
    }
    assert extract_task_orm_fields(legacy) == {
        "is_wildcard": True,
        "cron_expr": "0 7 * * *",
        "random_window": "10m",
        "enabled": True,
    }


def test_run_migration_persists_production_schema_fields(isolated_env, tmp_path):
    from backend.core.config import get_settings
    from backend.core.database import Base, get_session_local, init_engine
    from tools.migrate_json_to_orm import run_migration

    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None
    init_engine()
    session_local = get_session_local()
    Base.metadata.create_all(bind=session_local().get_bind())
    try:
        signs_dir = Path(tmp_path) / "signs"
        tdir = signs_dir / "acc1" / "daily_checkin"
        tdir.mkdir(parents=True)
        (tdir / "config.json").write_text(
            json.dumps(
                {
                    "name": "daily_checkin",
                    "account_names": ["*"],
                    "sign_at": "08:15",
                    "range_start": "08:00",
                    "range_end": "09:00",
                    "enabled": True,
                }
            ),
            encoding="utf-8",
        )
        res = run_migration(signs_dir=signs_dir, dry_run=False)
        assert res["migrated_count"] == 1
        with session_local() as db:
            row = (
                db.query(SignTaskModel)
                .filter_by(account_name="acc1", task_name="daily_checkin")
                .one()
            )
            assert row.is_wildcard is True
            assert row.cron_expr == "08:15"
            assert row.random_window == "08:00-09:00"
            assert row.enabled is True
    finally:
        get_settings.cache_clear()
        db_mod._engine = None
        db_mod._SessionLocal = None
