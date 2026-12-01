from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest


def test_list_scheduled_jobs_primary_empty_is_authoritative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.api.routes.ops as ops_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod

    fake_sched = MagicMock()
    fake_sched.get_jobs.return_value = []
    fake_sched.timezone = "Asia/Shanghai"

    monkeypatch.setattr(sched_mod, "scheduler", fake_sched)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: True)

    res = ops_mod.list_scheduled_jobs(current_user=MagicMock())
    assert res.jobs == []
    assert res.total == 0
    assert res.timezone == "Asia/Shanghai"
    assert res.scheduler_role == "primary"
    assert res.scheduler_lock_held is True
    assert res.scheduler_initialized is True
    assert res.authoritative is True
    assert res.visibility_state == "authoritative"


def test_list_scheduled_jobs_replica_marks_non_authoritative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.api.routes.ops as ops_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod

    fake_sched = MagicMock()
    fake_sched.get_jobs.return_value = []
    fake_sched.timezone = "Asia/Shanghai"

    monkeypatch.setattr(sched_mod, "scheduler", fake_sched)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: False)

    res = ops_mod.list_scheduled_jobs(current_user=MagicMock())
    assert res.jobs == []
    assert res.total == 0
    assert res.timezone == "Asia/Shanghai"
    assert res.scheduler_role == "replica"
    assert res.scheduler_lock_held is False
    assert res.scheduler_initialized is True
    assert res.authoritative is False
    assert res.visibility_state == "replica_unavailable"


def test_list_scheduled_jobs_uninitialized_marks_uninitialized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.api.routes.ops as ops_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod

    monkeypatch.setattr(sched_mod, "scheduler", None)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: False)

    res = ops_mod.list_scheduled_jobs(current_user=MagicMock())
    assert res.jobs == []
    assert res.total == 0
    assert res.timezone == ""
    assert res.scheduler_role == "replica"
    assert res.scheduler_lock_held is False
    assert res.scheduler_initialized is False
    assert res.authoritative is False
    assert res.visibility_state == "uninitialized"


def test_list_scheduled_jobs_primary_with_jobs_returns_authoritative_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import backend.api.routes.ops as ops_mod
    import backend.scheduler as sched_mod
    import backend.scheduler.instance_lock as lock_mod

    fake_job = MagicMock()
    fake_job.id = "sign-acc1-daily"
    fake_job.name = "daily"
    fake_job.next_run_time = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
    fake_job.trigger = "cron[hour='8', minute='0']"
    fake_job.args = ("acc1", "daily")

    fake_sched = MagicMock()
    fake_sched.get_jobs.return_value = [fake_job]
    fake_sched.timezone = "UTC"

    monkeypatch.setattr(sched_mod, "scheduler", fake_sched)
    monkeypatch.setattr(lock_mod, "has_scheduler_lock", lambda: True)

    res = ops_mod.list_scheduled_jobs(current_user=MagicMock())
    assert res.total == 1
    assert res.jobs[0].id == "sign-acc1-daily"
    assert res.scheduler_role == "primary"
    assert res.authoritative is True
    assert res.visibility_state == "authoritative"
