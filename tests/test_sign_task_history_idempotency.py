"""PERS-2（run_id 历史幂等）与 PERS-7（写入可观测与对账重建）专项测试。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import backend.core.database as db_mod
from backend.core.config import get_settings
from backend.core.database import Base, get_session_local, init_engine
from backend.infrastructure.persistence import UnitOfWork, get_persistence_bridge
from backend.services.ops_diagnostics import get_runtime_diagnostics
from backend.services.sign_task_history_diagnostics import (
    history_diagnostics_snapshot,
    reset_history_diagnostics,
)
from backend.services.sign_task_history_index import (
    _entry_key,
    append_index_entry,
    build_index_entry,
    clear_memory_cache,
    entry_from_history_item,
    index_file_path,
    read_index_entries,
    rebuild_index_from_history_files,
)
from backend.services.sign_task_history_reconcile import reconcile_history
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_task_runner import _runner_save_run_info
from backend.services.sign_tasks import SignTaskService
from tools.reconcile_task_history import main as reconcile_cli_main


@pytest.fixture
def isolated_history_env(isolated_env):
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None
    init_engine()
    session_local = get_session_local()
    Base.metadata.create_all(bind=session_local().get_bind())
    clear_memory_cache()
    reset_history_diagnostics()
    yield session_local
    clear_memory_cache()
    reset_history_diagnostics()
    get_settings.cache_clear()
    db_mod._engine = None
    db_mod._SessionLocal = None


@pytest.mark.asyncio
async def test_runner_save_run_info_forwards_run_id_end_to_end(isolated_history_env):
    session_local = isolated_history_env
    svc = SignTaskService()
    run_id = "queue-run-001"
    state = {
        "svc": svc,
        "task_name": "daily_sign",
        "account_name": "acc_alpha",
        "success": True,
        "last_reply": "签到成功",
        "final_logs": ["step1: ok"],
        "workflow_path": ["start", "done"],
        "run_id": run_id,
    }

    await _runner_save_run_info(state)
    # 模拟检查点/队列恢复重放同一 run_id
    await _runner_save_run_info(state)

    detail_entries = svc.history_store.load_entries("acc_alpha", "daily_sign")
    assert len(detail_entries) == 1
    assert detail_entries[0]["run_id"] == run_id

    idx_entries = read_index_entries(svc.run_history_dir, limit=20)
    assert len(idx_entries) == 1
    assert idx_entries[0]["run_id"] == run_id

    with UnitOfWork(session_local) as uow:
        rows = uow.histories.list_history(
            account_name="acc_alpha", task_name="daily_sign"
        )
        assert len(rows) == 1
        assert rows[0].run_id == run_id

    snap = history_diagnostics_snapshot()
    assert snap["duplicate_run_skips"] == 1
    assert snap["missing_run_id_writes"] == 0


@pytest.mark.asyncio
async def test_runner_save_run_info_keeps_legacy_mock_typeerror_fallback():
    called = []

    class LegacySvc:
        def _save_run_info(
            self,
            task_name,
            success,
            message="",
            account_name="",
            flow_logs=None,
            workflow_path=None,
        ):
            called.append((task_name, success, message, account_name))

    state = {
        "svc": LegacySvc(),
        "task_name": "legacy_task",
        "account_name": "acc_legacy",
        "success": True,
        "last_reply": "ok",
        "final_logs": ["line1"],
        "workflow_path": ["a"],
        "run_id": "run-legacy-1",
    }

    await _runner_save_run_info(state)
    assert called == [("legacy_task", True, "ok", "acc_legacy")]


def test_record_run_idempotency_and_distinct_runs(isolated_history_env, tmp_path):
    session_local = isolated_history_env
    store = SignTaskHistoryStore(tmp_path / "history")

    first = store.record_run(
        "acc1",
        "task1",
        {
            "run_id": "run-dup-001",
            "success": True,
            "message": "first ok",
            "flow_logs": ["a"],
            "created_at": "2026-12-25T01:00:00+00:00",
        },
        publish_event=False,
    )
    second = store.record_run(
        "acc1",
        "task1",
        {
            "run_id": "run-dup-001",
            "success": True,
            "message": "replayed ok",
            "flow_logs": ["b"],
            "created_at": "2026-12-25T01:05:00+00:00",
        },
        publish_event=False,
    )
    third = store.record_run(
        "acc1",
        "task1",
        {
            "run_id": "run-dup-002",
            "success": False,
            "message": "second run fail",
            "flow_logs": ["c"],
            "created_at": "2026-12-25T01:10:00+00:00",
        },
        publish_event=False,
    )

    assert second == first
    assert third["run_id"] == "run-dup-002"

    detail = store.load_entries("acc1", "task1")
    assert len(detail) == 2
    assert {e["run_id"] for e in detail} == {"run-dup-001", "run-dup-002"}

    idx = read_index_entries(store.history_dir, limit=20)
    assert len(idx) == 2
    assert {e["run_id"] for e in idx} == {"run-dup-001", "run-dup-002"}

    with UnitOfWork(session_local) as uow:
        rows = uow.histories.list_history(account_name="acc1", task_name="task1")
        assert len(rows) == 2
        assert {r.run_id for r in rows} == {"run-dup-001", "run-dup-002"}


def test_record_run_missing_run_id_warns_and_counts(
    isolated_history_env, tmp_path, caplog
):
    store = SignTaskHistoryStore(tmp_path / "history")
    with caplog.at_level(logging.WARNING):
        entry = store.record_run(
            "acc1",
            "task1",
            {"success": True, "message": "legacy write"},
            publish_event=False,
        )

    assert "run_id" not in entry
    assert history_diagnostics_snapshot()["missing_run_id_writes"] == 1
    assert any("缺少 run_id" in rec.getMessage() for rec in caplog.records)


def test_index_run_id_dedup_rebuild_and_entry_key(tmp_path: Path, monkeypatch):
    clear_memory_cache()
    published = []
    monkeypatch.setattr(
        "backend.services.sign_history_events.publish_sign_history",
        lambda e: published.append(e),
    )

    e1 = build_index_entry(
        time="2026-12-25T01:00:00+00:00",
        account_name="acc1",
        task_name="daily",
        success=True,
        message="ok",
        run_id="run-idx-1",
    )
    e1_dup = build_index_entry(
        time="2026-12-25T01:01:00+00:00",
        account_name="acc1",
        task_name="daily",
        success=True,
        message="ok replay",
        run_id="run-idx-1",
    )
    assert _entry_key(e1) == _entry_key(e1_dup) == "run:run-idx-1"

    no_rid = build_index_entry(
        time="2026-12-25T01:00:00+00:00",
        account_name="acc1",
        task_name="daily",
        success=True,
    )
    assert _entry_key(no_rid) == "acc1|daily|2026-12-25T01:00:00+00:00|True"

    assert append_index_entry(tmp_path, e1, publish_event=True) is True
    assert append_index_entry(tmp_path, e1_dup, publish_event=True) is True
    assert len(published) == 1

    lines = index_file_path(tmp_path).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["run_id"] == "run-idx-1"

    # entry_from_history_item & rebuild 保留 run_id 并去重
    item_entry = entry_from_history_item(
        {"time": "t1", "success": True, "run_id": "run-item-1"},
        task_name="daily",
        account_name="acc1",
    )
    assert item_entry["run_id"] == "run-item-1"

    hist_file = tmp_path / "acc1__daily.json"
    hist_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-25T02:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": True,
                    "run_id": "run-reb-1",
                },
                {
                    "time": "2026-12-25T02:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": True,
                    "run_id": "run-reb-1",
                },
                {
                    "time": "2026-12-25T01:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": False,
                },
            ]
        ),
        encoding="utf-8",
    )
    rebuilt_count = rebuild_index_from_history_files(tmp_path)
    assert rebuilt_count == 2
    entries = read_index_entries(tmp_path, limit=10)
    assert len(entries) == 2
    assert entries[0]["run_id"] == "run-reb-1"
    assert "run_id" not in entries[1]


def test_failure_injection_updates_warnings_counters_and_runtime_diagnostics(
    isolated_history_env, tmp_path, monkeypatch, caplog
):
    svc = SignTaskService()
    svc.create_task(
        task_name="diag_task",
        sign_at="08:00",
        chats=[
            {
                "chat_id": 10001,
                "name": "bot",
                "actions": [{"action": 1, "text": "/sign"}],
            }
        ],
        account_name="acc_diag",
        execution_mode="fixed",
    )

    # 1) 注入索引写失败
    monkeypatch.setattr(
        "backend.services.sign_task_history_store.append_index_entry",
        lambda *args, **kwargs: False,
    )
    # 2) 注入 ORM 镜像写失败
    bridge = get_persistence_bridge()
    monkeypatch.setattr(bridge, "record_task_history", MagicMock(return_value=False))
    # 3) 注入 last_run 回写 config.json 失败
    monkeypatch.setattr(
        "backend.services.sign_tasks.write_json_atomic",
        MagicMock(side_effect=OSError("disk full")),
    )

    with caplog.at_level(logging.WARNING):
        entry = svc._save_run_info(
            "diag_task",
            True,
            "ok",
            "acc_diag",
            flow_logs=["step1"],
            run_id="run-fail-inject-1",
        )

    assert entry["run_id"] == "run-fail-inject-1"
    # detail JSON 主写不受索引/镜像/last_run 失败阻断
    saved = svc.history_store.load_entries("acc_diag", "diag_task")
    assert len(saved) == 1
    assert saved[0]["run_id"] == "run-fail-inject-1"

    snap = history_diagnostics_snapshot()
    assert snap["index_write_failures"] == 1
    assert snap["mirror_write_failures"] == 1
    assert snap["last_run_write_failures"] == 1

    diag = get_runtime_diagnostics(lifecycle=None, telemetry=None)
    assert diag["history"] == snap
    assert any("镜像写入任务历史失败" in r.getMessage() for r in caplog.records)
    assert any("回写任务元数据 last_run 失败" in r.getMessage() for r in caplog.records)


def test_reconcile_history_dry_run_and_apply_idempotent(isolated_history_env, tmp_path):
    session_local = isolated_history_env
    history_dir = tmp_path / "history"
    history_dir.mkdir(parents=True, exist_ok=True)

    # 构造 detail JSON：包含 1 条正常、1 条重复 run_id、1 条缺失 run_id，且无索引、无 ORM 镜像
    secret_msg = "SUPER_SECRET_BOT_REPLY_DO_NOT_LEAK"
    hist_file = history_dir / "acc1__daily.json"
    hist_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-25T02:00:00+00:00",
                    "created_at": "2026-12-25T02:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": True,
                    "message": secret_msg,
                    "flow_logs": ["secret log line"],
                    "run_id": "run-rec-1",
                },
                {
                    "time": "2026-12-25T02:00:05+00:00",
                    "created_at": "2026-12-25T02:00:05+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": True,
                    "message": secret_msg,
                    "run_id": "run-rec-1",
                },
                {
                    "time": "2026-12-25T01:00:00+00:00",
                    "created_at": "2026-12-25T01:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "daily",
                    "success": False,
                    "message": "legacy no run id",
                },
            ]
        ),
        encoding="utf-8",
    )

    # 1. dry-run 不写索引也不写 DB，且不含敏感日志正文
    dry = reconcile_history(history_dir, apply=False, session_factory=session_local)
    assert dry["apply"] is False
    assert dry["detail"]["total_entries"] == 3
    assert dry["detail"]["entries_with_run_id"] == 2
    assert dry["detail"]["missing_run_id_count"] == 1
    assert dry["detail"]["duplicate_run_id_count"] == 1
    assert dry["detail"]["duplicate_run_ids_sample"] == ["run-rec-1"]
    assert dry["index"]["exists"] is False
    assert dry["index"]["missing_count"] == 1
    assert dry["index"]["rebuilt"] is False
    assert dry["orm"]["missing_count"] == 1
    assert dry["orm"]["backfilled_count"] == 0
    assert not index_file_path(history_dir).exists()
    assert secret_msg not in json.dumps(dry, ensure_ascii=False)
    with UnitOfWork(session_local) as uow:
        assert uow.histories.count_history() == 0

    # 2. apply 补齐缺失 ORM 镜像并重建索引
    applied = reconcile_history(history_dir, apply=True, session_factory=session_local)
    assert applied["apply"] is True
    assert applied["index"]["rebuilt"] is True
    assert applied["index"]["rebuilt_entries"] == 2
    assert applied["orm"]["backfilled_count"] == 1
    assert index_file_path(history_dir).exists()
    with UnitOfWork(session_local) as uow:
        row = uow.histories.get_by_run_id("run-rec-1")
        assert row is not None
        assert row.account_name == "acc1"
        assert row.task_name == "daily"
        assert row.status == "success"

    # 3. 重复 apply 幂等
    second = reconcile_history(history_dir, apply=True, session_factory=session_local)
    assert second["index"]["missing_count"] == 0
    assert second["index"]["duplicate_count"] == 0
    assert second["index"]["rebuilt"] is False
    assert second["orm"]["missing_count"] == 0
    assert second["orm"]["backfilled_count"] == 0


def test_reconcile_cli_dry_run_and_apply(isolated_history_env, tmp_path, capsys):
    history_dir = tmp_path / "cli_history"
    history_dir.mkdir(parents=True, exist_ok=True)
    (history_dir / "acc_cli__job1.json").write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-25T03:00:00+00:00",
                    "account_name": "acc_cli",
                    "task_name": "job1",
                    "success": True,
                    "message": "ok",
                    "run_id": "run-cli-001",
                }
            ]
        ),
        encoding="utf-8",
    )

    rc = reconcile_cli_main(
        [
            "--history-dir",
            str(history_dir),
            "--account",
            "acc_cli",
            "--task",
            "job1",
            "--run-id",
            "run-cli-001",
        ]
    )
    assert rc == 0
    out_dry = json.loads(capsys.readouterr().out)
    assert out_dry["apply"] is False
    assert out_dry["orm"]["missing_count"] == 1
    assert not index_file_path(history_dir).exists()

    rc_apply = reconcile_cli_main(["--history-dir", str(history_dir), "--apply"])
    assert rc_apply == 0
    out_apply = json.loads(capsys.readouterr().out)
    assert out_apply["apply"] is True
    assert out_apply["orm"]["backfilled_count"] == 1
    assert out_apply["index"]["rebuilt"] is True


def test_crash_recovery_replay_backfills_missing_index_and_orm_without_duplicating_detail(
    isolated_history_env, tmp_path
):
    """崩溃恢复场景：detail 已落盘但 index/ORM 未写入时，同 run_id 重放应补齐且不重复 detail。"""
    session_local = isolated_history_env
    store = SignTaskHistoryStore(tmp_path / "history")

    # 预先写入 detail 文件（模拟崩溃在 detail 写完之后、index/ORM 之前）
    target_file = store.get_history_file_path("acc_crash", "task_crash")
    target_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-25T04:00:00+00:00",
                    "created_at": "2026-12-25T04:00:00+00:00",
                    "account_name": "acc_crash",
                    "task_name": "task_crash",
                    "success": True,
                    "message": "original crash msg",
                    "flow_logs": ["line1"],
                    "run_id": "run-crash-001",
                }
            ]
        ),
        encoding="utf-8",
    )

    replayed = store.record_run(
        "acc_crash",
        "task_crash",
        {
            "run_id": "run-crash-001",
            "success": True,
            "message": "replay msg",
            "flow_logs": ["line2"],
        },
        publish_event=False,
    )

    assert replayed["message"] == "original crash msg"
    assert len(store.load_entries("acc_crash", "task_crash")) == 1
    idx = read_index_entries(store.history_dir, limit=10)
    assert len(idx) == 1
    assert idx[0]["run_id"] == "run-crash-001"
    with UnitOfWork(session_local) as uow:
        row = uow.histories.get_by_run_id("run-crash-001")
        assert row is not None
        assert row.message == "original crash msg"


def test_reconcile_reports_orm_mismatch_and_orphans(isolated_history_env, tmp_path):
    session_local = isolated_history_env
    history_dir = tmp_path / "history_mismatch"
    history_dir.mkdir(parents=True, exist_ok=True)
    (history_dir / "acc1__t1.json").write_text(
        json.dumps(
            [
                {
                    "time": "2026-12-25T05:00:00+00:00",
                    "account_name": "acc1",
                    "task_name": "t1",
                    "success": True,
                    "message": "ok",
                    "run_id": "run-mm-1",
                }
            ]
        ),
        encoding="utf-8",
    )
    # 写入一个含孤儿 run_id 的索引行
    index_file_path(history_dir).write_text(
        json.dumps(
            {
                "time": "2026-12-25T04:00:00+00:00",
                "account_name": "acc1",
                "task_name": "t1",
                "success": True,
                "run_id": "run-idx-orphan",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # ORM 中写入一条状态不一致的记录和一条孤儿记录
    with UnitOfWork(session_local, immediate_write=True) as uow:
        uow.histories.record("run-mm-1", "acc1", "t1", status="failed", message="old")
        uow.histories.record(
            "run-orm-orphan", "acc1", "t1", status="success", message="orphan"
        )
        uow.commit()

    report = reconcile_history(history_dir, apply=False, session_factory=session_local)
    assert report["index"]["missing_run_ids_sample"] == ["run-mm-1"]
    assert report["index"]["orphan_run_ids_sample"] == ["run-idx-orphan"]
    assert report["orm"]["mismatch_count"] == 1
    assert report["orm"]["mismatch_run_ids_sample"] == ["run-mm-1"]
    assert report["orm"]["orphan_count"] == 1
    assert report["orm"]["orphan_run_ids_sample"] == ["run-orm-orphan"]
