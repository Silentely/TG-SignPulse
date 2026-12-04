from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes.sign_tasks_v2 import router
from backend.core.auth import get_current_user


@pytest.fixture
def preview_client(monkeypatch):
    app = FastAPI()
    app.include_router(router, prefix="/sign-tasks")
    app.dependency_overrides[get_current_user] = lambda: {"username": "admin"}

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 6, tzinfo=tz)  # Sunday

    monkeypatch.setattr("backend.api.routes.sign_tasks_v2.datetime", FixedDateTime)
    monkeypatch.setattr(
        "backend.scheduler._read_configured_timezone_name", lambda: "Asia/Shanghai"
    )
    return TestClient(app)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("0 8 * * mon-fri", "2026-12-07T08:00:00+08:00"),
        ("0 8 * * sat,sun", "2026-12-06T08:00:00+08:00"),
        ("0 8 * * wed,sat", "2026-12-09T08:00:00+08:00"),
        ("0 8 5,12 * *", "2026-12-12T08:00:00+08:00"),
        ("  15  0  8 * * 1-5  ", "2026-12-08T08:00:15+08:00"),
        ("08:00", "2026-12-06T08:00:00+08:00"),
        ("0 8 31 feb *", None),
    ],
)
def test_preview_schedule(preview_client, expression, expected):
    response = preview_client.post(
        "/sign-tasks/preview-schedule", json={"expression": expression}
    )
    assert response.status_code == 200
    assert response.json() == {
        "next_fire_time": expected,
        "timezone": "Asia/Shanghai",
    }


def test_preview_schedule_rejects_invalid_cron(preview_client):
    response = preview_client.post(
        "/sign-tasks/preview-schedule", json={"expression": "0 8 * * bad"}
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "INVALID_SCHEDULE"


def test_create_rejects_invalid_fixed_schedule(preview_client):
    response = preview_client.post(
        "/sign-tasks",
        json={
            "name": "bad-cron",
            "account_name": "test",
            "sign_at": "0 8 * * bad",
            "chats": [],
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "INVALID_SCHEDULE"
