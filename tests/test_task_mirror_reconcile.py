import json
import logging

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import PersistenceBridge, UnitOfWork
from backend.services.persistence_diagnostics import (
    persistence_diagnostics_snapshot,
    reset_persistence_diagnostics,
)
from backend.services.task_mirror_reconcile import reconcile_task_mirror


@pytest.fixture
def isolated_bridge(tmp_path):
    reset_persistence_diagnostics()
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mirror.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    bridge = PersistenceBridge(session_factory_provider=lambda: factory)
    yield engine, factory, bridge
    reset_persistence_diagnostics()
    engine.dispose()


def test_shadow_compare_detects_config_json_and_index_diffs(isolated_bridge):
    _engine, _factory, bridge = isolated_bridge
    cfg = {
        "account_name": "acc1",
        "account_names": ["acc1"],
        "sign_at": "08:30",
        "enabled": True,
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
    }
    assert bridge.sync_task_config("acc1", "daily", cfg) is True
    matched = bridge.shadow_compare_task("acc1", "daily", cfg)
    assert matched["matched"] is True
    assert matched["revision"] == 1
    assert matched["diffs"] == {}

    # 仅改非索引字段（chats），也能通过 config_hash 检出漂移
    body_changed = {
        **cfg,
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/checkin"}]}],
    }
    cmp_body = bridge.shadow_compare_task("acc1", "daily", body_changed)
    assert cmp_body["matched"] is False
    assert "config_hash" in cmp_body["diffs"]
    assert "enabled" not in cmp_body["diffs"]

    # 同时改索引列与内容
    idx_changed = {**cfg, "enabled": False}
    cmp_idx = bridge.shadow_compare_task("acc1", "daily", idx_changed)
    assert cmp_idx["matched"] is False
    assert "enabled" in cmp_idx["diffs"]
    assert "config_hash" in cmp_idx["diffs"]


def test_shadow_compare_returns_orm_unavailable_when_table_missing(tmp_path, caplog):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'empty.db'}",
        connect_args={"check_same_thread": False},
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    bridge = PersistenceBridge(session_factory_provider=lambda: factory)
    try:
        with caplog.at_level(logging.WARNING, logger="backend.persistence.bridge"):
            res = bridge.shadow_compare_task("acc1", "daily", {"enabled": True})
        assert res["matched"] is False
        assert res["reason"] == "orm_unavailable"
        assert "error_type" in res
    finally:
        engine.dispose()


def test_bridge_failures_log_warning_and_increment_diagnostics(caplog):
    reset_persistence_diagnostics()

    def _broken_factory():
        raise RuntimeError("db offline")

    bridge = PersistenceBridge(session_factory_provider=_broken_factory)
    with caplog.at_level(logging.WARNING, logger="backend.persistence.bridge"):
        assert bridge.sync_task_config("acc1", "daily", {"enabled": True}) is False
        assert bridge.delete_task_config("acc1", "daily") == 0
        assert bridge.clear_task_history(account_name="acc1", task_name="daily") == 0

    warnings = [
        rec for rec in caplog.records if rec.name == "backend.persistence.bridge"
    ]
    assert "db offline" not in caplog.text
    assert all("RuntimeError" in rec.getMessage() for rec in warnings)
    assert len(warnings) == 3
    assert all(rec.levelno == logging.WARNING for rec in warnings)

    snap = persistence_diagnostics_snapshot()
    assert snap["task_mirror_write_failures"] == 1
    assert snap["task_mirror_delete_failures"] == 1
    assert snap["task_mirror_history_clear_failures"] == 1
    reset_persistence_diagnostics()


def test_reconcile_dry_run_readonly_no_wildcard_expand_and_apply_idempotent(
    tmp_path, isolated_bridge, monkeypatch
):
    _engine, factory, bridge = isolated_bridge
    signs_dir = tmp_path / "signs"

    # 1. matched task（带通配符 '*'，验证 dry-run 绝不触发通配扩展）
    cfg_match = {
        "account_name": "acc1",
        "account_names": ["*"],
        "sign_at": "08:00",
        "enabled": True,
    }
    (signs_dir / "acc1" / "wc_task").mkdir(parents=True)
    (signs_dir / "acc1" / "wc_task" / "config.json").write_text(
        json.dumps(cfg_match), encoding="utf-8"
    )
    assert bridge.sync_task_config("acc1", "wc_task", cfg_match) is True

    # 2. missing_in_orm task
    cfg_missing = {
        "account_name": "acc1",
        "account_names": ["acc1"],
        "sign_at": "09:00",
        "enabled": True,
    }
    (signs_dir / "acc1" / "missing_task").mkdir(parents=True)
    (signs_dir / "acc1" / "missing_task" / "config.json").write_text(
        json.dumps(cfg_missing), encoding="utf-8"
    )

    # 3. mismatched task（ORM 存旧值）
    cfg_old = {
        "account_name": "acc1",
        "account_names": ["acc1"],
        "sign_at": "10:00",
        "enabled": True,
        "chats": [{"chat_id": 1}],
    }
    cfg_new = {
        "account_name": "acc1",
        "account_names": ["acc1"],
        "sign_at": "10:00",
        "enabled": True,
        "chats": [{"chat_id": 2}],
    }
    (signs_dir / "acc1" / "drift_task").mkdir(parents=True)
    (signs_dir / "acc1" / "drift_task" / "config.json").write_text(
        json.dumps(cfg_new), encoding="utf-8"
    )
    assert bridge.sync_task_config("acc1", "drift_task", cfg_old) is True

    # 4. orphan_in_orm task（仅 ORM 有，磁盘无）
    assert (
        bridge.sync_task_config(
            "acc_ghost", "orphan_task", {"account_name": "acc_ghost", "enabled": True}
        )
        is True
    )

    # 即使有 acc2 存在，dry-run 也不应扩展通配任务
    monkeypatch.setattr(
        "backend.services.sign_tasks.list_account_names", lambda: ["acc1", "acc2"]
    )

    from sqlalchemy import event

    reads = []

    @event.listens_for(_engine, "before_cursor_execute")
    def track_queries(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    dry = reconcile_task_mirror(
        apply=False, session_factory=factory, signs_dir=signs_dir
    )
    event.remove(_engine, "before_cursor_execute", track_queries)
    assert len(reads) == 1
    assert dry["apply"] is False
    assert dry["orm_unavailable"] is False
    assert dry["checked"] == 3
    assert dry["matched"] == 1
    assert dry["missing_in_orm"] == 1
    assert dry["mismatched"] == 1
    assert dry["orphan_in_orm"] == 1
    assert dry["repaired"] == 0
    assert not (signs_dir / "acc2" / "wc_task").exists()
    # 验证 dry-run 未写入 ORM
    with UnitOfWork(factory) as uow:
        assert uow.tasks.get_by_key("acc1", "missing_task") is None

    # apply=True 修复 missing 与 mismatched，保留 orphan 不删
    applied = reconcile_task_mirror(
        apply=True, session_factory=factory, signs_dir=signs_dir
    )
    assert applied["repaired"] == 2
    assert applied["orphan_in_orm"] == 1
    assert not (signs_dir / "acc2" / "wc_task").exists()
    with UnitOfWork(factory) as uow:
        assert uow.tasks.get_by_key("acc1", "missing_task") is not None
        assert uow.tasks.get_by_key("acc_ghost", "orphan_task") is not None

    # 再次 apply=True 应幂等（不再修复）
    again = reconcile_task_mirror(
        apply=True, session_factory=factory, signs_dir=signs_dir
    )
    assert again["checked"] == 3
    assert again["matched"] == 3
    assert again["missing_in_orm"] == 0
    assert again["mismatched"] == 0
    assert again["repaired"] == 0
    assert again["orphan_in_orm"] == 1


def test_write_paths_keep_mirror_in_sync(isolated_env, monkeypatch):
    """模板扇出、通配展开、last_run 回写/清理、_strip_wildcard_marker 后镜像与磁盘一致。"""
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.services.sign_task_templates import sync_template_to_tasks
    from backend.services.sign_tasks import SignTaskService

    svc = SignTaskService()
    bridge = get_persistence_bridge()

    # 1. 创建通配任务（acc1）
    svc.create_task(
        task_name="daily_sync",
        account_name="acc1",
        account_names=["*"],
        sign_at="08:00",
        chats=[{"chat_id": 1001, "actions": [{"action": 1, "text": "hi"}]}],
    )
    acc1_cfg_path = svc.signs_dir / "acc1" / "daily_sync" / "config.json"
    acc1_cfg = json.loads(acc1_cfg_path.read_text(encoding="utf-8"))
    assert bridge.shadow_compare_task("acc1", "daily_sync", acc1_cfg)["matched"] is True

    # 2. 通配展开补建 acc2
    monkeypatch.setattr(
        "backend.services.sign_tasks.list_account_names", lambda: ["acc1", "acc2"]
    )
    svc._expand_wildcard_tasks()
    acc2_cfg_path = svc.signs_dir / "acc2" / "daily_sync" / "config.json"
    assert acc2_cfg_path.exists()
    acc2_cfg = json.loads(acc2_cfg_path.read_text(encoding="utf-8"))
    assert bridge.shadow_compare_task("acc2", "daily_sync", acc2_cfg)["matched"] is True

    # 3. 模板扇出更新
    acc1_cfg["template_id"] = "tpl_1"
    acc1_cfg_path.write_text(json.dumps(acc1_cfg), encoding="utf-8")
    bridge.sync_task_config("acc1", "daily_sync", acc1_cfg)
    synced = sync_template_to_tasks(
        svc,
        {"id": "tpl_1", "fields": {"sign_at": "09:15", "jitter_seconds": 30}},
    )
    assert any(
        item["name"] == "daily_sync" and item["account_name"] == "acc1"
        for item in synced
    )
    acc1_after_tpl = json.loads(acc1_cfg_path.read_text(encoding="utf-8"))
    assert acc1_after_tpl["sign_at"] == "09:15"
    assert (
        bridge.shadow_compare_task("acc1", "daily_sync", acc1_after_tpl)["matched"]
        is True
    )

    # 4. _set_task_last_run_metadata 回写 last_run
    svc._set_task_last_run_metadata(
        "daily_sync",
        "acc1",
        {"time": "2026-12-25T08:00:00Z", "success": True, "message": "ok"},
    )
    acc1_after_run = json.loads(acc1_cfg_path.read_text(encoding="utf-8"))
    assert "last_run" in acc1_after_run
    assert (
        bridge.shadow_compare_task("acc1", "daily_sync", acc1_after_run)["matched"]
        is True
    )

    # 5. _clear_task_last_run_metadata 清理 last_run
    svc._clear_task_last_run_metadata("daily_sync", "acc1")
    acc1_after_clear = json.loads(acc1_cfg_path.read_text(encoding="utf-8"))
    assert "last_run" not in acc1_after_clear
    assert (
        bridge.shadow_compare_task("acc1", "daily_sync", acc1_after_clear)["matched"]
        is True
    )

    # 6. _strip_wildcard_marker 剥离存活兄弟通配标记
    acc2_with_explicit = {**acc2_cfg, "account_names": ["*", "acc2"]}
    acc2_cfg_path.write_text(json.dumps(acc2_with_explicit), encoding="utf-8")
    bridge.sync_task_config("acc2", "daily_sync", acc2_with_explicit)
    svc._strip_wildcard_marker("daily_sync", keep_accounts={"acc1"})
    acc2_after_strip = json.loads(acc2_cfg_path.read_text(encoding="utf-8"))
    assert acc2_after_strip["account_names"] == ["acc2"]
    assert (
        bridge.shadow_compare_task("acc2", "daily_sync", acc2_after_strip)["matched"]
        is True
    )


def test_runtime_diagnostics_exposes_task_mirror_without_task_names(
    tmp_path, isolated_bridge
):
    from backend.services.ops_diagnostics import get_runtime_diagnostics

    _engine, factory, _bridge = isolated_bridge
    signs_dir = tmp_path / "signs"
    (signs_dir / "secret_acc" / "secret_task_name").mkdir(parents=True)
    (signs_dir / "secret_acc" / "secret_task_name" / "config.json").write_text(
        json.dumps({"account_name": "secret_acc", "enabled": True}),
        encoding="utf-8",
    )

    reconcile_task_mirror(apply=False, session_factory=factory, signs_dir=signs_dir)
    diag = get_runtime_diagnostics(lifecycle=None, telemetry=None)
    assert "task_mirror" in diag
    tm = diag["task_mirror"]
    assert tm["reconcile_runs"] == 1
    assert tm["reconcile_missing"] == 1
    assert tm["last_reconcile"]["missing_in_orm"] == 1
    serialized = json.dumps(tm)
    assert "secret_acc" not in serialized
    assert "secret_task_name" not in serialized


@pytest.mark.asyncio
async def test_startup_reconcile_hook_swallows_errors_with_warning(monkeypatch, caplog):
    from backend.main import _run_startup_task_mirror_reconcile

    def _boom(**kwargs):
        raise RuntimeError("reconcile boom")

    monkeypatch.setattr(
        "backend.services.task_mirror_reconcile.reconcile_task_mirror", _boom
    )
    with caplog.at_level(logging.WARNING, logger="backend.persistence.reconcile"):
        await _run_startup_task_mirror_reconcile()

    assert any(
        "reconcile boom" in rec.getMessage() and rec.levelno == logging.WARNING
        for rec in caplog.records
    )


def test_startup_reconcile_env_flag_defaults_true_and_parses_values(monkeypatch):
    from backend.main import _is_startup_task_mirror_reconcile_enabled

    monkeypatch.delenv("APP_TASK_MIRROR_STARTUP_RECONCILE", raising=False)
    assert _is_startup_task_mirror_reconcile_enabled() is True

    for disabled in ("0", "false", "FALSE", "no", "off"):
        monkeypatch.setenv("APP_TASK_MIRROR_STARTUP_RECONCILE", disabled)
        assert _is_startup_task_mirror_reconcile_enabled() is False

    for enabled in ("1", "true", "TRUE", "yes", "on", ""):
        monkeypatch.setenv("APP_TASK_MIRROR_STARTUP_RECONCILE", enabled)
        assert _is_startup_task_mirror_reconcile_enabled() is True


@pytest.mark.asyncio
async def test_on_shutdown_cancels_and_awaits_mirror_reconcile_task(monkeypatch):
    import asyncio

    import backend.main as main_mod

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _hanging_reconcile():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(_hanging_reconcile())
    await started.wait()

    monkeypatch.setattr(
        main_mod.app.state, "mirror_reconcile_task", task, raising=False
    )
    monkeypatch.setattr(main_mod.app.state, "startup_task", None, raising=False)
    monkeypatch.setattr(main_mod.app.state, "catch_up_task", None, raising=False)
    monkeypatch.setattr(main_mod.app.state, "memory_monitor_task", None, raising=False)
    monkeypatch.setattr(main_mod, "shutdown_scheduler", lambda **kwargs: None)

    await main_mod.on_shutdown()

    assert cancelled.is_set()
    assert task.done()
    assert getattr(main_mod.app.state, "mirror_reconcile_task", None) is None
