"""任务配置 ORM 镜像与对账诊断计数模块（线程安全、只暴露聚合计数与安全摘要）。"""

from __future__ import annotations

import threading
from typing import Any, Dict, Optional

from backend.utils.time import utc_now_iso


class PersistenceDiagnostics:
    """线程安全的任务配置镜像写入与对账诊断计数器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task_orm_read_fallbacks = 0
        self._task_mirror_write_failures = 0
        self._task_mirror_conflicts = 0
        self._task_mirror_delete_failures = 0
        self._task_mirror_history_clear_failures = 0
        self._reconcile_runs = 0
        self._reconcile_missing = 0
        self._reconcile_mismatched = 0
        self._reconcile_orphans = 0
        self._reconcile_repaired = 0
        self._last_reconcile_at: Optional[str] = None
        self._last_reconcile_duration_ms: Optional[float] = None
        self._last_reconcile_apply: Optional[bool] = None
        self._last_reconcile_checked = 0
        self._last_reconcile_matched = 0
        self._last_reconcile_missing = 0
        self._last_reconcile_mismatched = 0
        self._last_reconcile_orphans = 0
        self._last_reconcile_repaired = 0
        self._last_reconcile_orm_unavailable = False
        self._task_deletion_sibling_strip_failures = 0
        self._task_deletion_verify_failures = 0
        self._task_deletion_replay_runs = 0
        self._task_deletion_replay_succeeded = 0
        self._task_deletion_replay_failed = 0
        self._last_task_deletion_replay_at: Optional[str] = None

    def record_task_orm_read_fallback(self) -> int:
        with self._lock:
            self._task_orm_read_fallbacks += 1
            return self._task_orm_read_fallbacks

    def record_task_mirror_write_failure(self) -> None:
        with self._lock:
            self._task_mirror_write_failures += 1

    def record_task_mirror_conflict(self) -> None:
        with self._lock:
            self._task_mirror_conflicts += 1

    def record_task_mirror_delete_failure(self) -> None:
        with self._lock:
            self._task_mirror_delete_failures += 1

    def record_task_mirror_history_clear_failure(self) -> None:
        with self._lock:
            self._task_mirror_history_clear_failures += 1

    def record_task_deletion_sibling_strip_failure(self) -> None:
        with self._lock:
            self._task_deletion_sibling_strip_failures += 1

    def record_task_deletion_verify_failure(self) -> None:
        with self._lock:
            self._task_deletion_verify_failures += 1

    def record_task_deletion_replay_result(
        self,
        *,
        succeeded: bool,
        completed_at: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._task_deletion_replay_runs += 1
            if succeeded:
                self._task_deletion_replay_succeeded += 1
            else:
                self._task_deletion_replay_failed += 1
            self._last_task_deletion_replay_at = completed_at or utc_now_iso()

    def task_deletions_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "sibling_strip_failures": self._task_deletion_sibling_strip_failures,
                "verify_failures": self._task_deletion_verify_failures,
                "replay_runs": self._task_deletion_replay_runs,
                "replay_succeeded": self._task_deletion_replay_succeeded,
                "replay_failed": self._task_deletion_replay_failed,
                "last_replay_at": self._last_task_deletion_replay_at,
            }

    def record_reconcile_result(
        self,
        *,
        apply: bool,
        checked: int,
        matched: int,
        missing: int,
        mismatched: int,
        orphans: int,
        repaired: int = 0,
        duration_ms: float = 0.0,
        orm_unavailable: bool = False,
        completed_at: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._reconcile_runs += 1
            self._reconcile_missing += max(0, int(missing))
            self._reconcile_mismatched += max(0, int(mismatched))
            self._reconcile_orphans += max(0, int(orphans))
            self._reconcile_repaired += max(0, int(repaired))
            self._last_reconcile_at = completed_at or utc_now_iso()
            self._last_reconcile_duration_ms = round(max(0.0, float(duration_ms)), 3)
            self._last_reconcile_apply = bool(apply)
            self._last_reconcile_checked = max(0, int(checked))
            self._last_reconcile_matched = max(0, int(matched))
            self._last_reconcile_missing = max(0, int(missing))
            self._last_reconcile_mismatched = max(0, int(mismatched))
            self._last_reconcile_orphans = max(0, int(orphans))
            self._last_reconcile_repaired = max(0, int(repaired))
            self._last_reconcile_orm_unavailable = bool(orm_unavailable)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            last_reconcile: Optional[Dict[str, Any]] = None
            if self._last_reconcile_at is not None:
                last_reconcile = {
                    "completed_at": self._last_reconcile_at,
                    "duration_ms": self._last_reconcile_duration_ms,
                    "apply": self._last_reconcile_apply,
                    "checked": self._last_reconcile_checked,
                    "matched": self._last_reconcile_matched,
                    "missing_in_orm": self._last_reconcile_missing,
                    "mismatched": self._last_reconcile_mismatched,
                    "orphan_in_orm": self._last_reconcile_orphans,
                    "repaired": self._last_reconcile_repaired,
                    "orm_unavailable": self._last_reconcile_orm_unavailable,
                }
            return {
                "task_orm_read_fallbacks": self._task_orm_read_fallbacks,
                "task_mirror_write_failures": self._task_mirror_write_failures,
                "task_mirror_conflicts": self._task_mirror_conflicts,
                "task_mirror_delete_failures": self._task_mirror_delete_failures,
                "task_mirror_history_clear_failures": (
                    self._task_mirror_history_clear_failures
                ),
                "reconcile_runs": self._reconcile_runs,
                "reconcile_missing": self._reconcile_missing,
                "reconcile_mismatched": self._reconcile_mismatched,
                "reconcile_orphans": self._reconcile_orphans,
                "reconcile_repaired": self._reconcile_repaired,
                "last_reconcile_at": self._last_reconcile_at,
                "last_reconcile_duration_ms": self._last_reconcile_duration_ms,
                "last_reconcile": last_reconcile,
            }

    def reset(self) -> None:
        with self._lock:
            self._task_orm_read_fallbacks = 0
            self._task_mirror_write_failures = 0
            self._task_mirror_conflicts = 0
            self._task_mirror_delete_failures = 0
            self._task_mirror_history_clear_failures = 0
            self._reconcile_runs = 0
            self._reconcile_missing = 0
            self._reconcile_mismatched = 0
            self._reconcile_orphans = 0
            self._reconcile_repaired = 0
            self._last_reconcile_at = None
            self._last_reconcile_duration_ms = None
            self._last_reconcile_apply = None
            self._last_reconcile_checked = 0
            self._last_reconcile_matched = 0
            self._last_reconcile_missing = 0
            self._last_reconcile_mismatched = 0
            self._last_reconcile_orphans = 0
            self._last_reconcile_repaired = 0
            self._last_reconcile_orm_unavailable = False
            self._task_deletion_sibling_strip_failures = 0
            self._task_deletion_verify_failures = 0
            self._task_deletion_replay_runs = 0
            self._task_deletion_replay_succeeded = 0
            self._task_deletion_replay_failed = 0
            self._last_task_deletion_replay_at = None


_diagnostics = PersistenceDiagnostics()


def get_persistence_diagnostics() -> PersistenceDiagnostics:
    return _diagnostics


def record_task_mirror_write_failure() -> None:
    _diagnostics.record_task_mirror_write_failure()


def record_task_mirror_conflict() -> None:
    _diagnostics.record_task_mirror_conflict()


def record_task_mirror_delete_failure() -> None:
    _diagnostics.record_task_mirror_delete_failure()


def record_task_mirror_history_clear_failure() -> None:
    _diagnostics.record_task_mirror_history_clear_failure()


def record_reconcile_result(
    *,
    apply: bool,
    checked: int,
    matched: int,
    missing: int,
    mismatched: int,
    orphans: int,
    repaired: int = 0,
    duration_ms: float = 0.0,
    orm_unavailable: bool = False,
    completed_at: Optional[str] = None,
) -> None:
    _diagnostics.record_reconcile_result(
        apply=apply,
        checked=checked,
        matched=matched,
        missing=missing,
        mismatched=mismatched,
        orphans=orphans,
        repaired=repaired,
        duration_ms=duration_ms,
        orm_unavailable=orm_unavailable,
        completed_at=completed_at,
    )


def persistence_diagnostics_snapshot() -> Dict[str, Any]:
    return _diagnostics.snapshot()


def record_task_deletion_sibling_strip_failure() -> None:
    _diagnostics.record_task_deletion_sibling_strip_failure()


def record_task_deletion_verify_failure() -> None:
    _diagnostics.record_task_deletion_verify_failure()


def record_task_deletion_replay_result(
    *, succeeded: bool, completed_at: Optional[str] = None
) -> None:
    _diagnostics.record_task_deletion_replay_result(
        succeeded=succeeded, completed_at=completed_at
    )


def task_deletion_diagnostics_snapshot() -> Dict[str, Any]:
    return _diagnostics.task_deletions_snapshot()


def reset_persistence_diagnostics() -> None:
    _diagnostics.reset()
