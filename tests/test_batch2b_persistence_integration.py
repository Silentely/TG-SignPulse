import pytest

import backend.core.database as db_mod
from backend.core.config import get_settings
from backend.core.database import Base, get_session_local, init_engine
from backend.infrastructure.persistence import (
    StorageMigrationOrchestrator,
    UnitOfWork,
    get_persistence_bridge,
)
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_tasks import SignTaskService


@pytest.fixture
def isolated_persistence(isolated_env):
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None
    init_engine()
    session_local = get_session_local()
    Base.metadata.create_all(bind=session_local().get_bind())
    yield session_local
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None


def test_sign_task_service_and_history_flow_through_repositories(isolated_persistence):
    session_local = isolated_persistence
    svc = SignTaskService()

    svc.create_task(
        task_name="daily_repo_test",
        sign_at="08:15",
        chats=[
            {
                "chat_id": 10001,
                "name": "bot",
                "actions": [{"action": 1, "text": "/sign"}],
            }
        ],
        account_name="acc_repo",
        execution_mode="fixed",
        notify_channel_ids=["telegram", "wecom"],
        template_id="tpl_1",
        metric_rules=[{"key": "points", "pattern": r"(\d+)"}],
    )

    # 1. TaskRepository mirrored via PersistenceBridge; JSON still intact
    json_cfg = svc.signs_dir / "acc_repo" / "daily_repo_test" / "config.json"
    assert json_cfg.exists()
    with UnitOfWork(session_local) as uow:
        row = uow.tasks.get_by_key("acc_repo", "daily_repo_test")
        assert row is not None
        assert row.cron_expr == "08:15"
        assert row.enabled is True

    # 2. toggle_task_enabled updates both JSON and TaskRepository
    svc.toggle_task_enabled(task_name="daily_repo_test", account_name="acc_repo")
    with UnitOfWork(session_local) as uow:
        row = uow.tasks.get_by_key("acc_repo", "daily_repo_test")
        assert row is not None
        assert row.enabled is False

    # 3. clone_task preserves notify_channel_ids / template_id / metric_rules
    cloned = svc.clone_task(
        "daily_repo_test", "daily_repo_clone", account_name="acc_repo"
    )
    assert cloned["notify_channel_ids"] == ["telegram", "wecom"]
    assert cloned["template_id"] == "tpl_1"
    assert len(cloned["metric_rules"]) == 1
    assert cloned["metric_rules"][0]["key"] == "points"
    assert cloned["metric_rules"][0]["pattern"] == r"(\d+)"

    # 4. History store mirrors runs to TaskHistoryRepository
    store = SignTaskHistoryStore(svc.workdir / "history")
    store.record_run(
        "acc_repo",
        "daily_repo_test",
        {
            "success": True,
            "message": "ok",
            "flow_logs": ["step1"],
            "run_id": "run_b2b_001",
        },
    )
    with UnitOfWork(session_local) as uow:
        hist = uow.histories.get_by_run_id("run_b2b_001")
        assert hist is not None
        assert hist.status == "success"

    store.clear_history()
    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history() == 0

    # 5. delete_task cleans TaskRepository and writes WildcardTombstoneRepository via UoW
    assert svc.delete_task("daily_repo_test", account_name="acc_repo") is True
    with UnitOfWork(session_local) as uow:
        assert uow.tasks.get_by_key("acc_repo", "daily_repo_test") is None
        assert uow.tombstones.is_removed("acc_repo", "daily_repo_test") is True


def test_orchestrator_dry_run_shadow_read_and_rollback_on_real_tasks(
    isolated_persistence, tmp_path
):
    session_local = isolated_persistence
    svc = SignTaskService()
    for i in range(3):
        svc.create_task(
            task_name=f"real_task_{i}",
            sign_at=f"08:0{i}",
            chats=[
                {
                    "chat_id": 20000 + i,
                    "name": f"b{i}",
                    "actions": [{"action": 1, "text": "/hi"}],
                }
            ],
            account_name="acc_real",
            execution_mode="fixed",
        )

    # Clear ORM mirror first to test clean JSON -> DB migration from scratch
    with UnitOfWork(session_local, immediate_write=True) as uow:
        for i in range(3):
            uow.tasks.delete_by_key("acc_real", f"real_task_{i}")
        uow.commit()

    orch = StorageMigrationOrchestrator(
        svc.signs_dir,
        session_factory_provider=lambda: session_local,
        state_file=tmp_path / "mig_state.json",
    )

    assert orch.preflight()["ok"] is True
    bak = orch.backup(tmp_path / "backups", run_id="run_real_01")
    assert bak["file_count"] == 3

    inv = orch.inventory()
    assert inv.scanned_count == 3
    assert len(inv.failed_files) == 0

    # Dry-run writes nothing
    dry = orch.backfill(inv, run_id="run_dry", dry_run=True)
    assert dry["migrated_count"] == 0

    # Real backfill + idempotent re-run
    bf1 = orch.backfill(inv, run_id="run_real_01", dry_run=False)
    assert bf1["migrated_count"] == 3
    bf2 = orch.backfill(inv, run_id="run_real_02", dry_run=False)
    assert bf2["migrated_count"] == 0
    assert bf2["skipped_count"] == 3

    # Validation + zero-side-effect shadow read (JSON remains default source)
    assert orch.validate(inv).ok is True
    shadow = orch.shadow_read(inv)
    assert shadow["ok"] is True
    assert shadow["compared_count"] == 3
    assert orch.get_storage_mode() == "json"

    # Bridge shadow_compare_task matches real JSON
    cfg0 = svc.get_task("real_task_0", account_name="acc_real")
    assert cfg0 is not None
    assert (
        get_persistence_bridge().shadow_compare_task("acc_real", "real_task_0", cfg0)[
            "matched"
        ]
        is True
    )

    # Rollback cleanly removes imported rev=1 rows without touching JSON files
    rb = orch.rollback("run_real_01")
    assert rb["status"] == "success"
    assert rb["rolled_back_count"] == 3
    for i in range(3):
        assert (svc.signs_dir / "acc_real" / f"real_task_{i}" / "config.json").exists()


def test_clear_history_targeted_modes_sync_orm_mirror(isolated_persistence):
    session_local = isolated_persistence
    svc = SignTaskService()
    store = SignTaskHistoryStore(svc.workdir / "history")

    samples = [
        ("acc1", "t1", "run_11"),
        ("acc1", "t2", "run_12"),
        ("acc2", "t1", "run_21"),
        ("acc2", "t2", "run_22"),
    ]
    for acc, task, run_id in samples:
        store.record_run(
            acc, task, {"success": True, "message": "ok", "run_id": run_id}
        )

    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history() == 4

    # 模式 2: 按账号 + 任务定向清理
    store.clear_history(account="acc1", task="t1")
    assert store.count_entries("acc1", "t1") == 0
    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history(account_name="acc1", task_name="t1") == 0
        assert uow.histories.count_history() == 3

    # 模式 3: 仅按账号清理
    store.clear_history(account="acc1")
    assert store.count_entries("acc1", "t2") == 0
    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history(account_name="acc1") == 0
        assert uow.histories.count_history() == 2

    # 模式 4: 仅按任务清理
    store.clear_history(task="t1")
    assert store.count_entries("acc2", "t1") == 0
    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history(task_name="t1") == 0
        assert uow.histories.count_history() == 1
        remaining = uow.histories.list_history(limit=10)
        assert [(r.account_name, r.task_name) for r in remaining] == [("acc2", "t2")]


def test_update_task_removing_account_cleans_orm_orphan(isolated_persistence):
    session_local = isolated_persistence
    svc = SignTaskService()
    svc.create_task(
        task_name="shared_task",
        sign_at="08:00",
        chats=[
            {"chat_id": 30001, "name": "bot", "actions": [{"action": 1, "text": "/s"}]}
        ],
        account_name="acc_a",
        account_names=["acc_a", "acc_b"],
        execution_mode="fixed",
    )

    with UnitOfWork(session_local) as uow:
        assert uow.tasks.count_tasks() == 2

    # 移除 acc_b，仅保留 acc_a
    svc.update_task(
        "shared_task",
        sign_at="09:00",
        chats=[
            {"chat_id": 30001, "name": "bot", "actions": [{"action": 1, "text": "/s"}]}
        ],
        account_name="acc_a",
        account_names=["acc_a"],
        execution_mode="fixed",
    )

    assert not (svc.signs_dir / "acc_b" / "shared_task" / "config.json").exists()
    assert (svc.signs_dir / "acc_a" / "shared_task" / "config.json").exists()

    with UnitOfWork(session_local) as uow:
        assert uow.tasks.get_by_key("acc_b", "shared_task") is None
        assert uow.tasks.count_tasks() == 1
        row_a = uow.tasks.get_by_key("acc_a", "shared_task")
        assert row_a is not None
        assert row_a.cron_expr == "09:00"
        assert row_a.enabled is True

    cfg_a = svc.get_task("shared_task", account_name="acc_a")
    assert cfg_a is not None
    assert (
        get_persistence_bridge().shadow_compare_task("acc_a", "shared_task", cfg_a)[
            "matched"
        ]
        is True
    )


def test_rename_account_references_updates_orm_keys_without_stale_entries(
    isolated_persistence,
):
    session_local = isolated_persistence
    svc = SignTaskService()
    svc.create_task(
        task_name="t_solo",
        sign_at="07:30",
        chats=[
            {"chat_id": 40001, "name": "b1", "actions": [{"action": 1, "text": "/s"}]}
        ],
        account_name="acc_old",
        execution_mode="fixed",
    )
    svc.create_task(
        task_name="t_shared",
        sign_at="08:45",
        chats=[
            {"chat_id": 40002, "name": "b2", "actions": [{"action": 1, "text": "/s"}]}
        ],
        account_name="acc_old",
        account_names=["acc_old", "acc_keep"],
        execution_mode="fixed",
    )

    store = SignTaskHistoryStore(svc.workdir / "history")
    store.record_run(
        "acc_old",
        "t_solo",
        {"success": True, "message": "ok", "run_id": "run_rename_1"},
    )

    svc.rename_account_references("acc_old", "acc_new")

    # 校验 JSON 权威来源目录已迁移
    json_files = sorted(
        (p.parent.parent.name, p.parent.name)
        for p in svc.signs_dir.glob("*/*/config.json")
    )
    assert json_files == [
        ("acc_keep", "t_shared"),
        ("acc_new", "t_shared"),
        ("acc_new", "t_solo"),
    ]

    # 校验 ORM 镜像与 JSON 数量及关键字段完全一致，无旧账号残留
    with UnitOfWork(session_local) as uow:
        assert uow.tasks.count_tasks(account_name="acc_old") == 0
        orm_keys = sorted(
            (t.account_name, t.task_name) for t in uow.tasks.list_tasks(limit=20)
        )
        assert orm_keys == json_files
        assert uow.tasks.get_by_key("acc_new", "t_solo").cron_expr == "07:30"
        assert uow.tasks.get_by_key("acc_new", "t_shared").cron_expr == "08:45"
        assert uow.histories.count_history(account_name="acc_old") == 0
        assert uow.histories.count_history(account_name="acc_new") == 1

    for acc, task in json_files:
        cfg = svc.get_task(task, account_name=acc)
        assert cfg is not None
        assert (
            get_persistence_bridge().shadow_compare_task(acc, task, cfg)["matched"]
            is True
        )
