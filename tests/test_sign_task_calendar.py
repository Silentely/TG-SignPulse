from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.scheduler as scheduler_module
from backend.api.routes import logs, sign_tasks_v2
from backend.services.sign_task_calendar import build_sign_task_calendar
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_tasks import SignTaskService
from backend.utils.atomic_io import write_json_atomic


def _target(status, thread=None):
    return {"chat_id": "-100123", "thread_id": thread, "business_status": status}


def _run(time, status, *targets, success=False):
    return {
        "time": time,
        "aggregate_status": status,
        "success": success,
        "targets": list(targets),
    }


def test_calendar_counts_already_done_and_keeps_confirmed_day_after_failed_retry():
    result = build_sign_task_calendar(
        [
            _run("2026-11-30T16:01:00Z", "already_done", _target("already_done")),
            _run("2026-12-01T01:00:00Z", "failed", _target("failed")),
            _run("2026-12-01T16:05:00Z", "failed", _target("failed")),
            _run("2026-12-02T16:05:00Z", "unknown", _target("unknown"), success=True),
            _run("2026-12-31T16:00:00Z", "confirmed", _target("confirmed")),
            _run("2026-11-30T15:59:00Z", "failed", _target("failed")),
        ],
        month=date(2026, 12, 1),
        tz=ZoneInfo("Asia/Hong_Kong"),
    )
    assert result["timezone"] == "Asia/Hong_Kong"
    assert len(result["days"]) == 31
    assert [day["status"] for day in result["days"][:4]] == [
        "confirmed",
        "failed",
        "pending",
        "no_record",
    ]
    assert [run["time"] for run in result["days"][0]["runs"]] == [
        "2026-12-01T01:00:00Z",
        "2026-11-30T16:01:00Z",
    ]
    assert result["days"][-1]["status"] == "no_record"


def test_target_confirmation_covers_each_chat_and_thread_individually():
    entries = [
        _run(
            "2026-12-01T00:00:00Z",
            "partial",
            _target("confirmed"),
            _target("failed", 7),
        ),
        _run("2026-12-01T01:00:00Z", "confirmed", _target("confirmed")),
    ]
    month = date(2026, 12, 1)
    tz = ZoneInfo("UTC")
    assert (
        build_sign_task_calendar(entries, month=month, tz=tz)["days"][0]["status"]
        == "pending"
    )
    entries.append(
        _run(
            "2026-12-01T02:00:00Z",
            "partial",
            _target("failed"),
            _target("already_done", 7),
        )
    )
    assert (
        build_sign_task_calendar(entries, month=month, tz=tz)["days"][0]["status"]
        == "confirmed"
    )


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"success": True}, "pending"),
        ({"success": False}, "failed"),
        ({"success": True, "aggregate_status": "not_evaluated"}, "pending"),
        ({"success": False, "aggregate_status": "not_evaluated"}, "failed"),
        ({"success": False, "aggregate_status": "needs_review"}, "pending"),
        ({"success": True, "aggregate_status": "partial"}, "pending"),
        ({"success": True, "aggregate_status": "confirmed"}, "confirmed"),
    ],
)
def test_calendar_handles_history_without_target_evidence(entry, expected):
    result = build_sign_task_calendar(
        [{"time": "2024-02-29T23:59:00", **entry}],
        month=date(2024, 2, 20),
        tz=ZoneInfo("America/New_York"),
    )
    assert result["month"] == date(2024, 2, 1)
    assert result["days"][-1]["status"] == expected


def test_calendar_api_scopes_history_and_links_to_existing_detail(
    tmp_path, monkeypatch
):
    store = SignTaskHistoryStore(tmp_path)
    service = SimpleNamespace(
        get_task=lambda task_name, account_name: (
            {} if account_name == "invalid" else {"name": task_name}
        ),
        history_store=store,
        get_account_chats=AsyncMock(return_value=[]),
        get_history_log_detail=lambda account_name, task_name, created_at: (
            store.get_history_entry(account_name, task_name, created_at)
        ),
    )
    service.get_task_calendar_entries = lambda task_name, account_name: (
        SignTaskService.get_task_calendar_entries(service, task_name, account_name)
    )
    monkeypatch.setattr(sign_tasks_v2, "get_sign_task_service", lambda: service)
    monkeypatch.setattr(logs, "get_sign_task_service", lambda: service)
    monkeypatch.setattr(
        sign_tasks_v2, "sign_task_calendar_timezone", lambda: ZoneInfo("UTC")
    )
    app = FastAPI()
    app.include_router(sign_tasks_v2.router, prefix="/sign-tasks")
    app.include_router(logs.router, prefix="/logs")
    app.dependency_overrides[sign_tasks_v2.get_current_user] = lambda: object()
    client = TestClient(app)
    assert client.get("/sign-tasks/chats/calendar").json() == []
    assert (
        client.get(
            "/sign-tasks/chats/history/calendar",
            params={"account_name": "alice", "month": "2026-12-01"},
        ).json()["days"][0]["status"]
        == "no_record"
    )

    timestamp = "2026-12-01T01:00:00Z"
    store.record_run(
        "alice",
        "daily",
        {
            **_run(timestamp, "confirmed", _target("confirmed")),
            "flow_logs": ["bot reply"],
        },
        publish_event=False,
    )
    store.record_run(
        "bob",
        "daily",
        _run(timestamp, "failed", _target("failed")),
        publish_event=False,
    )
    store.record_run(
        "alice",
        "other",
        _run(timestamp, "failed", _target("failed")),
        publish_event=False,
    )
    url = "/sign-tasks/daily/history/calendar"
    params = {"month": "2026-12-01", "account_name": "alice"}
    response = client.get(url, params=params)
    assert response.status_code == 200
    day = response.json()["days"][0]
    assert day == {
        "date": "2026-12-01",
        "status": "confirmed",
        "runs": [{"time": timestamp, "local_time": "01:00:00", "status": "confirmed"}],
    }
    detail = client.get(
        "/logs/tasks/item",
        params={
            "task_name": "daily",
            "account_name": "alice",
            "created_at": day["runs"][0]["time"],
        },
    )
    assert detail.json()["flow_logs"] == ["bot reply"]
    assert (
        client.get(url, params={**params, "account_name": "invalid"}).status_code == 404
    )
    assert client.get(url, params={**params, "account_name": "*"}).status_code == 422

    store.get_history_file_path("alice", "daily").write_text("{invalid")
    response = client.get(url, params=params)
    assert response.status_code == 500
    assert response.json()["detail"] == "TASK_CALENDAR_LOAD_FAILED"


def test_calendar_api_uses_updated_timezone_without_restarting_scheduler(monkeypatch):
    timestamp = "2026-11-30T16:01:00Z"
    running_scheduler = SimpleNamespace(timezone=ZoneInfo("UTC"))
    monkeypatch.setattr(scheduler_module, "scheduler", running_scheduler)
    configured_timezone = "UTC"
    monkeypatch.setattr(
        scheduler_module, "_read_configured_timezone_name", lambda: configured_timezone
    )
    service = SimpleNamespace(
        get_task=lambda task_name, account_name: {"name": task_name},
        get_task_calendar_entries=lambda task_name, account_name: [
            _run(timestamp, "confirmed", _target("confirmed"))
        ],
    )
    monkeypatch.setattr(sign_tasks_v2, "get_sign_task_service", lambda: service)
    app = FastAPI()
    app.include_router(sign_tasks_v2.router, prefix="/sign-tasks")
    app.dependency_overrides[sign_tasks_v2.get_current_user] = lambda: object()
    client = TestClient(app)

    def get_month(month):
        response = client.get(
            "/sign-tasks/daily/history/calendar",
            params={"account_name": "alice", "month": month},
        )
        assert response.status_code == 200
        return response.json()

    november = get_month("2026-11-01")
    assert november["timezone"] == "UTC"
    assert november["days"][-1]["status"] == "confirmed"

    configured_timezone = "Asia/Hong_Kong"
    december = get_month("2026-12-01")
    assert december["timezone"] == "Asia/Hong_Kong"
    assert december["days"][0] == {
        "date": "2026-12-01",
        "status": "confirmed",
        "runs": [{"time": timestamp, "local_time": "00:01:00", "status": "confirmed"}],
    }
    assert get_month("2026-11-01")["days"][-1]["status"] == "no_record"
    assert running_scheduler.timezone == ZoneInfo("UTC")


def test_task_only_history_requires_account_attribution(tmp_path):
    store = SignTaskHistoryStore(tmp_path)
    alice = {"name": "daily", "account_name": "alice"}
    bob = {"name": "daily", "account_name": "bob"}
    service = SimpleNamespace(
        history_store=store,
        list_tasks=lambda: [alice, bob],
        _normalize_account_names=SignTaskService._normalize_account_names,
    )
    timestamp = "2026-12-01T01:00:00Z"
    tagged = {**_run(timestamp, "confirmed"), "account_name": "bob"}
    untagged = _run(timestamp, "failed")
    write_json_atomic(store.get_history_file_path(task="daily"), [tagged, untagged])
    assert SignTaskService.get_task_calendar_entries(service, "daily", "alice") == []
    assert SignTaskService.get_task_calendar_entries(service, "daily", "bob") == [
        tagged
    ]

    service.list_tasks = lambda: [alice]
    assert SignTaskService.get_task_calendar_entries(service, "daily", "alice") == [
        untagged
    ]
