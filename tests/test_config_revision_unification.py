"""ConfigRevision 单一源、默认常量统一与 ORM 镜像冲突可观测回归测试（Batch C5 / Q-4）。"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import backend.models  # noqa: F401
from backend.core.database import Base
from backend.infrastructure.persistence import PersistenceBridge
from backend.infrastructure.persistence.repositories import TaskRepository
from backend.infrastructure.queue import ExecutionQueue, TriggerSource
from backend.scheduler.schedule_planner import PersistentSchedulePlanner, ScheduleSpec
from backend.scheduler.trigger_idempotency import build_trigger_idempotency_key
from backend.services import execution_queue_runtime as queue_runtime
from backend.services.durable_execution import _normalize_config_revision
from backend.services.persistence_diagnostics import (
    persistence_diagnostics_snapshot,
    reset_persistence_diagnostics,
)
from backend.services.sign_task_config_build import normalize_stored_task_fields
from tg_signer.core.flow_durable import ExecutionSnapshot
from tg_signer.semantic.models import (
    CONFIG_REVISION_UNKNOWN,
    VOLATILE_CONFIG_KEYS,
    config_revision,
    normalize_config_revision,
)


def test_config_revision_ignores_volatile_keys_and_tracks_business_changes():
    base = {
        "sign_at": "08:30",
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
        "enabled": True,
    }
    rev_base = config_revision(base)
    assert len(rev_base) == 64

    with_volatile = {
        **base,
        "last_run": {"status": "success", "time": "2026-12-25T08:30:00Z"},
        "revision": "stale-derived-revision",
        "last_run_account_name": "acc_demo",
    }
    assert VOLATILE_CONFIG_KEYS == frozenset(
        {"last_run", "revision", "last_run_account_name"}
    )
    assert config_revision(with_volatile) == rev_base

    modified = {**base, "sign_at": "09:00"}
    assert config_revision(modified) != rev_base


def test_normalize_config_revision_handles_unknown_and_legacy_v0():
    assert CONFIG_REVISION_UNKNOWN == ""
    assert normalize_config_revision(None) == CONFIG_REVISION_UNKNOWN
    assert normalize_config_revision("") == CONFIG_REVISION_UNKNOWN
    assert normalize_config_revision("   ") == CONFIG_REVISION_UNKNOWN
    assert normalize_config_revision("v0") == CONFIG_REVISION_UNKNOWN
    assert normalize_config_revision("  v0  ") == CONFIG_REVISION_UNKNOWN
    assert normalize_config_revision("  abc123  ") == "abc123"
    assert _normalize_config_revision("v0") == CONFIG_REVISION_UNKNOWN
    assert _normalize_config_revision("abc123") == "abc123"


def test_scheduler_queue_and_planner_share_single_config_revision_source(
    tmp_path, monkeypatch
):
    raw_cfg = {
        "sign_at": "08:30",
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
        "enabled": True,
        "last_run": {"status": "success"},
        "last_run_account_name": "acc1",
    }
    expected_rev = config_revision(raw_cfg)
    normalized_view = normalize_stored_task_fields(raw_cfg)
    assert normalized_view["revision"] == expected_rev

    engine = create_engine(
        f"sqlite:///{tmp_path / 'rev_unify.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    queue = ExecutionQueue(factory)
    monkeypatch.setattr(queue_runtime, "get_execution_queue", lambda: queue)

    # 1) enqueue_scheduled_run -> snapshot & idempotency key
    admitted = queue_runtime.enqueue_scheduled_run(
        "acc1",
        "daily",
        trigger_source=TriggerSource.SCHEDULED,
        local_date="2026-12-25",
        config_revision=normalized_view["revision"],
    )
    assert admitted.created is True
    idem_key = build_trigger_idempotency_key(
        trigger_source=TriggerSource.SCHEDULED,
        account_name="acc1",
        task_name="daily",
        local_date="2026-12-25",
        config_revision=normalized_view["revision"],
    )
    assert idem_key.endswith(f":{expected_rev}")

    with factory() as db:
        from backend.models.execution import ExecutionQueueItemModel, FlowRunModel

        job_row = (
            db.query(ExecutionQueueItemModel).filter_by(job_id=admitted.job_id).one()
        )
        run_row = db.query(FlowRunModel).filter_by(run_id=admitted.run_id).one()
        snap = ExecutionSnapshot.from_json(run_row.snapshot_json)
        assert job_row.idempotency_key == idem_key
        assert run_row.config_revision == expected_rev
        assert snap.config_revision == expected_rev

    # 2) ScheduleSpec / PersistentSchedulePlanner
    planner = PersistentSchedulePlanner(factory)
    spec = ScheduleSpec(
        account_name="acc1",
        task_name="daily",
        schedule_kind="fixed",
        fixed_hhmm="08:30",
        config_revision=normalized_view["revision"],
    )
    plan = planner.ensure_plan(
        spec, now_utc=datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc)
    )
    assert plan is not None
    assert plan.config_revision == expected_rev
    dispatched = planner.dispatch_due_plans(queue, now_ts=plan.planned_run_at + 1.0)
    assert len(dispatched) == 1
    with factory() as db:
        from backend.models.execution import ExecutionQueueItemModel

        plan_job = (
            db.query(ExecutionQueueItemModel)
            .filter_by(job_id=dispatched[0].job_id)
            .one()
        )
        assert plan_job.idempotency_key == f"plan:{plan.plan_key}:{expected_rev}"

    # 3) 未知 revision：三处均使用 CONFIG_REVISION_UNKNOWN
    default_spec = ScheduleSpec(
        account_name="acc2",
        task_name="daily",
        schedule_kind="fixed",
        fixed_hhmm="08:30",
    )
    assert default_spec.config_revision == CONFIG_REVISION_UNKNOWN
    unknown_plan = planner.ensure_plan(
        default_spec, now_utc=datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc)
    )
    assert unknown_plan is not None
    assert unknown_plan.config_revision == CONFIG_REVISION_UNKNOWN
    dispatched_unknown = planner.dispatch_due_plans(
        queue, now_ts=unknown_plan.planned_run_at + 1.0
    )
    assert len(dispatched_unknown) == 1
    with factory() as db:
        from backend.models.execution import ExecutionQueueItemModel

        unknown_plan_job = (
            db.query(ExecutionQueueItemModel)
            .filter_by(job_id=dispatched_unknown[0].job_id)
            .one()
        )
        assert (
            unknown_plan_job.idempotency_key
            == f"plan:{unknown_plan.plan_key}:{CONFIG_REVISION_UNKNOWN}"
        )

    unknown_idem = build_trigger_idempotency_key(
        trigger_source=TriggerSource.SCHEDULED,
        account_name="acc2",
        task_name="daily",
        local_date="2026-12-25",
    )
    assert unknown_idem.split(":")[-1] == CONFIG_REVISION_UNKNOWN
    assert (
        build_trigger_idempotency_key(
            trigger_source=TriggerSource.SCHEDULED,
            account_name="acc2",
            task_name="daily",
            local_date="2026-12-25",
            config_revision="v0",
        )
        == unknown_idem
    )

    admitted_unknown = queue_runtime.enqueue_scheduled_run(
        "acc2",
        "daily",
        trigger_source=TriggerSource.SCHEDULED,
        local_date="2026-12-25",
        config_revision="v0",
    )
    with factory() as db:
        from backend.models.execution import ExecutionQueueItemModel, FlowRunModel

        job_row = (
            db.query(ExecutionQueueItemModel)
            .filter_by(job_id=admitted_unknown.job_id)
            .one()
        )
        run_row = db.query(FlowRunModel).filter_by(run_id=admitted_unknown.run_id).one()
        snap = ExecutionSnapshot.from_json(run_row.snapshot_json)
        assert job_row.idempotency_key == unknown_idem
        assert run_row.config_revision == CONFIG_REVISION_UNKNOWN
        assert snap.config_revision == CONFIG_REVISION_UNKNOWN


def test_backend_has_no_hardcoded_rev1_or_v0_defaults():
    repo_root = Path(__file__).resolve().parents[1]
    backend_dir = repo_root / "backend"
    pattern = re.compile(r"""['"](?:rev1|v0)['"]""")
    offenders: list[str] = []
    for py_file in sorted(backend_dir.rglob("*.py")):
        rel = py_file.relative_to(repo_root).as_posix()
        for lineno, line in enumerate(
            py_file.read_text(encoding="utf-8").splitlines(), start=1
        ):
            # 忽略注释行（允许文档说明历史占位兼容）
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if pattern.search(line):
                offenders.append(f"{rel}:{lineno}: {stripped}")
    assert offenders == [], f"Found hardcoded rev1/v0 in backend/: {offenders}"


def test_sync_task_config_warns_and_counts_on_orm_mirror_conflict(
    tmp_path, monkeypatch, caplog
):
    reset_persistence_diagnostics()
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mirror_conflict.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    bridge = PersistenceBridge(session_factory_provider=lambda: factory)

    cfg = {"sign_at": "08:30", "enabled": True}
    assert bridge.sync_task_config("acc1", "daily", cfg) is True
    assert persistence_diagnostics_snapshot()["task_mirror_conflicts"] == 0

    def _conflict_upsert(self, account_name, task_name, **kwargs):
        existing = self.get_by_key(account_name, task_name)
        return existing, "conflict"

    monkeypatch.setattr(TaskRepository, "upsert", _conflict_upsert)

    with caplog.at_level(logging.WARNING, logger="backend.persistence.bridge"):
        ok = bridge.sync_task_config("acc1", "daily", {**cfg, "sign_at": "09:00"})

    assert ok is False
    snap = persistence_diagnostics_snapshot()
    assert snap["task_mirror_conflicts"] == 1
    assert snap["task_mirror_write_failures"] == 0
    assert any("CAS 冲突" in rec.message for rec in caplog.records)
