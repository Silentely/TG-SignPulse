"""Phase 3 Task 2: 损坏任务 sync_failures 采集与 /readyz 降级暴露测试。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.main import app
from backend.services.sign_tasks import SignTaskService


def _make_service(tmp_path: Path) -> SignTaskService:
    svc = object.__new__(SignTaskService)
    import threading

    from backend.utils.cache import TTLCache

    svc.workdir = tmp_path / "workdir"
    svc.signs_dir = svc.workdir / "signs"
    svc.run_history_dir = svc.workdir / "history"
    svc.signs_dir.mkdir(parents=True, exist_ok=True)
    svc.run_history_dir.mkdir(parents=True, exist_ok=True)
    svc._tasks_cache = None
    svc._task_config_epoch = 0
    svc._cache_refresh_lock = threading.Lock()
    svc._tasks_list_ttl = TTLCache(maxsize=2, ttl=30.0)
    svc._sync_failures = []
    return svc


def test_scan_task_configs_records_sync_failures_without_blocking_valid_tasks(
    tmp_path: Path,
):
    """单条损坏任务应被记录到 sync_failures，且不阻塞其余合法任务扫描。"""
    svc = _make_service(tmp_path)

    bad_dir = svc.signs_dir / "acc1" / "corrupt_task"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "config.json").write_text("{broken json", encoding="utf-8")

    good_dir = svc.signs_dir / "acc1" / "healthy_task"
    good_dir.mkdir(parents=True, exist_ok=True)
    (good_dir / "config.json").write_text(
        json.dumps(
            {
                "sign_at": "0 8 * * *",
                "chats": [{"chat_id": 12345}],
                "account_name": "acc1",
            }
        ),
        encoding="utf-8",
    )

    scan = svc.scan_task_configs()
    assert scan is not None
    assert svc.accept_task_config_scan(scan) is True

    assert [t["name"] for t in scan.tasks] == ["healthy_task"]
    failures = svc.get_sync_failures()
    assert len(failures) == 1
    assert failures[0]["task_name"] == "corrupt_task"
    assert failures[0]["account_name"] == "acc1"
    assert failures[0]["error"]
    assert failures[0]["detected_at"]

    # 修复损坏文件后重新扫描，sync_failures 应清零
    (bad_dir / "config.json").write_text(
        json.dumps(
            {
                "sign_at": "0 9 * * *",
                "chats": [{"chat_id": 54321}],
                "account_name": "acc1",
            }
        ),
        encoding="utf-8",
    )
    scan2 = svc.scan_task_configs()
    assert scan2 is not None
    assert svc.accept_task_config_scan(scan2) is True
    assert len(scan2.tasks) == 2
    assert svc.get_sync_failures() == []


def test_readyz_returns_200_degraded_with_sync_failures_and_recovers_after_fix(
    tmp_path: Path,
):
    """单条损坏任务下 /readyz 返回 HTTP 200 + status=degraded + sync_failures=1，修复后恢复 ready/0。"""
    svc = _make_service(tmp_path)

    bad_dir = svc.signs_dir / "acc1" / "broken_one"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "config.json").write_text("not-json", encoding="utf-8")

    scan = svc.scan_task_configs()
    assert scan is not None
    svc.accept_task_config_scan(scan)

    orig_ready = getattr(app.state, "ready", False)
    orig_completed = getattr(app.state, "startup_completed", False)
    orig_auto = getattr(app.state, "automation_status", None)

    app.state.ready = True
    app.state.startup_completed = True
    app.state.automation_status = "ok"
    try:
        client = TestClient(app)
        with patch(
            "backend.services.sign_tasks.get_sign_task_service", return_value=svc
        ):
            resp = client.get("/readyz")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["sync_failures"] == 1

        # 修复损坏任务并重新扫描
        (bad_dir / "config.json").write_text(
            json.dumps(
                {
                    "sign_at": "0 8 * * *",
                    "chats": [{"chat_id": 999}],
                    "account_name": "acc1",
                }
            ),
            encoding="utf-8",
        )
        scan_fixed = svc.scan_task_configs()
        assert scan_fixed is not None
        svc.accept_task_config_scan(scan_fixed)

        with patch(
            "backend.services.sign_tasks.get_sign_task_service", return_value=svc
        ):
            resp_ok = client.get("/readyz")
        assert resp_ok.status_code == 200
        body_ok = resp_ok.json()
        assert body_ok["status"] == "ready"
        assert body_ok["sync_failures"] == 0
    finally:
        app.state.ready = orig_ready
        app.state.startup_completed = orig_completed
        app.state.automation_status = orig_auto
