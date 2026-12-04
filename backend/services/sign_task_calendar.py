"""Daily business outcomes from retained sign-task execution history."""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, tzinfo
from typing import Any, Literal

from backend.utils.time import UTC
from tg_signer.core.run_results import BusinessStatus

RunStatus = Literal["confirmed", "failed", "pending"]
DayStatus = Literal["confirmed", "failed", "pending", "no_record"]
TargetKey = tuple[str, str | None]

_CONFIRMED = {BusinessStatus.CONFIRMED, BusinessStatus.ALREADY_DONE}


def _run_evidence(
    entry: dict[str, Any],
) -> tuple[RunStatus, set[TargetKey], set[TargetKey]]:
    confirmed: set[TargetKey] = set()
    observed: set[TargetKey] = set()
    target_statuses = set()
    targets = entry.get("targets") or []
    if not isinstance(targets, list) or any(
        not isinstance(target, dict) for target in targets
    ):
        raise ValueError("Invalid history targets")
    for target in targets:
        chat_id = target.get("chat_id")
        thread_id = target.get("thread_id")
        status = str(target.get("business_status") or "")
        target_statuses.add(status)
        if chat_id is not None:
            key = (str(chat_id), str(thread_id) if thread_id is not None else None)
            observed.add(key)
            if status in _CONFIRMED:
                confirmed.add(key)

    aggregate = str(entry.get("aggregate_status") or "")
    if entry.get("unknown_side_effects"):
        status = "pending"
    elif target_statuses and target_statuses <= _CONFIRMED and aggregate in _CONFIRMED:
        status = "confirmed"
    elif target_statuses == {BusinessStatus.FAILED} and aggregate in (
        BusinessStatus.FAILED,
        BusinessStatus.NOT_EVALUATED,
        "",
    ):
        status = "failed"
    elif target_statuses:
        status = "pending"
    elif aggregate in _CONFIRMED:
        status = "confirmed"
    elif aggregate == BusinessStatus.FAILED or (
        aggregate in ("", "legacy_aggregate", BusinessStatus.NOT_EVALUATED)
        and entry.get("success") is False
    ):
        status = "failed"
    else:
        status = "pending"
    return status, observed, confirmed


def _build_day(day: date, entries: list[tuple[datetime, str, dict]]) -> dict[str, Any]:
    runs = []
    observed: set[TargetKey] = set()
    confirmed: set[TargetKey] = set()
    opaque_pending = False
    for moment, timestamp, entry in sorted(
        entries, key=lambda row: row[0].astimezone(UTC), reverse=True
    ):
        status, run_targets, confirmed_targets = _run_evidence(entry)
        runs.append(
            {
                "time": timestamp,
                "local_time": moment.strftime("%H:%M:%S"),
                "status": status,
            }
        )
        observed.update(run_targets)
        confirmed.update(confirmed_targets)
        # Some pending runs provide no target that later evidence can resolve.
        opaque_pending |= status == "pending" and not (run_targets - confirmed_targets)

    statuses = {run["status"] for run in runs}
    day_status: DayStatus
    if not statuses:
        day_status = "no_record"
    elif statuses == {"failed"}:
        day_status = "failed"
    elif not (observed - confirmed) and (
        "confirmed" in statuses or (confirmed and not opaque_pending)
    ):
        day_status = "confirmed"
    else:
        day_status = "pending"
    return {"date": day, "status": day_status, "runs": runs}


def build_sign_task_calendar(
    entries: list[dict[str, Any]], *, month: date, tz: tzinfo
) -> dict[str, Any]:
    grouped = defaultdict(list)
    for entry in entries:
        timestamp = str(entry.get("time") or entry.get("created_at") or "")
        moment = datetime.fromisoformat(
            timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
        )
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        local_moment = moment.astimezone(tz)
        local_day = local_moment.date()
        if (local_day.year, local_day.month) == (month.year, month.month):
            grouped[local_day.day].append((local_moment, timestamp, entry))

    year, month_number = month.year, month.month
    return {
        "month": month.replace(day=1),
        "timezone": str(tz),
        "days": [
            _build_day(date(year, month_number, day), grouped[day])
            for day in range(1, monthrange(year, month_number)[1] + 1)
        ],
    }
