"""Persistent schedule planning for fixed, cron, and random-window tasks (Phase 5b).

Guarantees:
- Random-window tasks persist their chosen ``planned_run_at`` in ``schedule_plans``
  so process restarts reuse the exact planned time instead of re-randomizing.
- Config revision or timezone changes supersede stale plans cleanly.
- Handles midnight-spanning windows, DST transitions via ``ZoneInfo``, offline
  compensation, terminal-for-day skipping, disabled-account skipping/recovery,
  and wildcard task expansion without duplicate scheduling.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Any, Callable, List, Optional, Sequence
from zoneinfo import ZoneInfo

from backend.infrastructure.persistence import UnitOfWork, run_with_sqlite_retry
from backend.infrastructure.queue import (
    AdmittedJob,
    ExecutionQueue,
    TriggerRequest,
    TriggerSource,
)
from backend.scheduler.trigger_idempotency import build_trigger_idempotency_key


@dataclass(frozen=True)
class ScheduleSpec:
    account_name: str
    task_name: str
    schedule_kind: str  # "fixed" | "cron" | "random_window"
    timezone_name: str = "Asia/Hong_Kong"
    config_revision: str = "rev1"
    fixed_hhmm: Optional[str] = None  # e.g. "08:30" or "08:30:15"
    window_start_hhmm: Optional[str] = None  # e.g. "23:50"
    window_end_hhmm: Optional[str] = None  # e.g. "00:30" (supports crossing midnight)
    enabled: bool = True
    account_enabled: bool = True


@dataclass(frozen=True)
class PersistedPlan:
    plan_key: str
    account_name: str
    task_name: str
    local_date: str
    timezone_name: str
    config_revision: str
    schedule_kind: str
    planned_run_at: float
    window_start_at: Optional[float]
    window_end_at: Optional[float]
    status: str
    reused_existing: bool


def _parse_hhmm(raw: str) -> dt_time:
    parts = [int(p) for p in raw.strip().split(":")]
    if len(parts) == 2:
        return dt_time(parts[0], parts[1], 0)
    if len(parts) == 3:
        return dt_time(parts[0], parts[1], parts[2])
    raise ValueError(f"Invalid HH:MM[:SS] time string: {raw!r}")


def compute_window_bounds_utc(
    *,
    local_date: str,
    timezone_name: str,
    start_hhmm: str,
    end_hhmm: str,
) -> tuple[float, float]:
    """Compute UTC timestamps for a local-time window, handling DST and midnight wrap."""
    tz = ZoneInfo(timezone_name)
    day = datetime.strptime(local_date, "%Y-%m-%d").date()
    start_t = _parse_hhmm(start_hhmm)
    end_t = _parse_hhmm(end_hhmm)

    start_local = datetime.combine(day, start_t, tzinfo=tz)
    end_day = day + timedelta(days=1) if end_t <= start_t else day
    end_local = datetime.combine(end_day, end_t, tzinfo=tz)
    return (
        start_local.astimezone(timezone.utc).timestamp(),
        end_local.astimezone(timezone.utc).timestamp(),
    )


def compute_fixed_time_utc(
    *,
    local_date: str,
    timezone_name: str,
    hhmm: str,
) -> float:
    tz = ZoneInfo(timezone_name)
    day = datetime.strptime(local_date, "%Y-%m-%d").date()
    local_dt = datetime.combine(day, _parse_hhmm(hhmm), tzinfo=tz)
    return local_dt.astimezone(timezone.utc).timestamp()


class PersistentSchedulePlanner:
    """Computes, persists, reuses, and dispatches daily/window execution plans."""

    def __init__(
        self,
        session_factory: Any,
        *,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._session_factory = session_factory
        self._rng = rng or random.Random()

    def _run_write(self, fn: Callable[[UnitOfWork], Any]) -> Any:
        def _op() -> Any:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                res = fn(uow)
                uow.commit()
                return res

        return run_with_sqlite_retry(_op)

    @staticmethod
    def build_plan_key(account_name: str, task_name: str, local_date: str) -> str:
        return f"{account_name}::{task_name}::{local_date}"

    def ensure_plan(
        self,
        spec: ScheduleSpec,
        *,
        now_utc: datetime,
        terminal_today: bool = False,
    ) -> Optional[PersistedPlan]:
        """Ensure a persistent plan exists for ``spec`` on its current local date.

        - Disabled task or disabled account -> returns ``None`` (no plan scheduled).
        - Already terminal today -> marks/returns skipped without scheduling.
        - Existing plan with matching ``config_revision`` and ``timezone_name`` ->
          reused verbatim (never re-randomized after restart!).
        - Config or timezone changed -> supersedes and persists a new plan.
        """
        tz = ZoneInfo(spec.timezone_name)
        local_date = now_utc.astimezone(tz).strftime("%Y-%m-%d")
        plan_key = self.build_plan_key(spec.account_name, spec.task_name, local_date)

        if not spec.enabled or not spec.account_enabled:

            def _skip_disabled(uow: UnitOfWork) -> None:
                existing = uow.schedule_plans.get_by_plan_key(plan_key)
                if existing is not None and existing.status == "planned":
                    uow.schedule_plans.mark_status(plan_key, "skipped")

            self._run_write(_skip_disabled)
            return None

        def _tx(uow: UnitOfWork) -> Optional[PersistedPlan]:
            existing = uow.schedule_plans.get_by_plan_key(plan_key)
            if terminal_today:
                if existing is not None and existing.status == "planned":
                    uow.schedule_plans.mark_status(plan_key, "completed")
                return None

            if (
                existing is not None
                and existing.config_revision == spec.config_revision
                and existing.timezone_name == spec.timezone_name
                and existing.schedule_kind == spec.schedule_kind
                and existing.status in {"planned", "dispatched", "completed"}
            ):
                return PersistedPlan(
                    plan_key=existing.plan_key,
                    account_name=existing.account_name,
                    task_name=existing.task_name,
                    local_date=existing.local_date,
                    timezone_name=existing.timezone_name,
                    config_revision=existing.config_revision,
                    schedule_kind=existing.schedule_kind,
                    planned_run_at=existing.planned_run_at,
                    window_start_at=existing.window_start_at,
                    window_end_at=existing.window_end_at,
                    status=existing.status,
                    reused_existing=True,
                )

            window_start: Optional[float] = None
            window_end: Optional[float] = None
            if spec.schedule_kind == "random_window":
                if not spec.window_start_hhmm or not spec.window_end_hhmm:
                    raise ValueError(
                        "random_window schedule requires window_start_hhmm and window_end_hhmm"
                    )
                window_start, window_end = compute_window_bounds_utc(
                    local_date=local_date,
                    timezone_name=spec.timezone_name,
                    start_hhmm=spec.window_start_hhmm,
                    end_hhmm=spec.window_end_hhmm,
                )
                planned_ts = self._rng.uniform(window_start, window_end)
            else:
                if not spec.fixed_hhmm:
                    raise ValueError(
                        f"{spec.schedule_kind} schedule requires fixed_hhmm"
                    )
                planned_ts = compute_fixed_time_utc(
                    local_date=local_date,
                    timezone_name=spec.timezone_name,
                    hhmm=spec.fixed_hhmm,
                )

            row = uow.schedule_plans.save_plan(
                plan_key=plan_key,
                account_name=spec.account_name,
                task_name=spec.task_name,
                local_date=local_date,
                timezone_name=spec.timezone_name,
                config_revision=spec.config_revision,
                schedule_kind=spec.schedule_kind,
                planned_run_at=planned_ts,
                window_start_at=window_start,
                window_end_at=window_end,
                status="planned",
            )
            return PersistedPlan(
                plan_key=row.plan_key,
                account_name=row.account_name,
                task_name=row.task_name,
                local_date=row.local_date,
                timezone_name=row.timezone_name,
                config_revision=row.config_revision,
                schedule_kind=row.schedule_kind,
                planned_run_at=row.planned_run_at,
                window_start_at=row.window_start_at,
                window_end_at=row.window_end_at,
                status=row.status,
                reused_existing=False,
            )

        return self._run_write(_tx)

    def expand_wildcard_specs(
        self,
        template: ScheduleSpec,
        account_names: Sequence[str],
        *,
        disabled_accounts: Sequence[str] = (),
    ) -> List[ScheduleSpec]:
        """Expand a wildcard task template across concrete enabled accounts without duplicates."""
        disabled = set(disabled_accounts)
        seen: set[str] = set()
        expanded: List[ScheduleSpec] = []
        for acct in account_names:
            if not acct or acct in seen:
                continue
            seen.add(acct)
            expanded.append(
                ScheduleSpec(
                    account_name=acct,
                    task_name=template.task_name,
                    schedule_kind=template.schedule_kind,
                    timezone_name=template.timezone_name,
                    config_revision=template.config_revision,
                    fixed_hhmm=template.fixed_hhmm,
                    window_start_hhmm=template.window_start_hhmm,
                    window_end_hhmm=template.window_end_hhmm,
                    enabled=template.enabled,
                    account_enabled=acct not in disabled,
                )
            )
        return expanded

    def dispatch_due_plans(
        self,
        queue: ExecutionQueue,
        *,
        now_ts: float,
        compensation_grace_seconds: float = 60.0,
    ) -> List[AdmittedJob]:
        """Dispatch due persisted plans into ExecutionQueue (distinguishing on-time vs compensation)."""
        with UnitOfWork(self._session_factory) as uow:
            due = uow.schedule_plans.list_due_plans(now_ts)
            due_snapshots = [
                (
                    p.plan_key,
                    p.account_name,
                    p.task_name,
                    p.local_date,
                    p.config_revision,
                    p.schedule_kind,
                    p.planned_run_at,
                )
                for p in due
            ]

        dispatched: List[AdmittedJob] = []
        for (
            plan_key,
            account_name,
            task_name,
            local_date,
            config_revision,
            schedule_kind,
            planned_run_at,
        ) in due_snapshots:
            is_compensation = (now_ts - planned_run_at) > float(
                compensation_grace_seconds
            )
            trigger_source = (
                TriggerSource.COMPENSATION
                if is_compensation
                else (
                    TriggerSource.RANDOM_WINDOW
                    if schedule_kind == "random_window"
                    else TriggerSource.SCHEDULED
                )
            )
            idem_key = build_trigger_idempotency_key(
                trigger_source=trigger_source,
                account_name=account_name,
                task_name=task_name,
                local_date=local_date,
                config_revision=config_revision,
            )
            admitted = queue.admit(
                TriggerRequest(
                    account_name=account_name,
                    task_name=task_name,
                    trigger_source=trigger_source,
                    idempotency_key=idem_key,
                    payload={"plan_key": plan_key, "planned_run_at": planned_run_at},
                )
            )
            self._run_write(
                lambda uow, pk=plan_key, jid=admitted.job_id: (
                    uow.schedule_plans.mark_dispatched(pk, jid)
                )
            )
            dispatched.append(admitted)
        return dispatched
