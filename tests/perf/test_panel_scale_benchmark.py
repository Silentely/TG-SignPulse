"""Phase 3 Task 3: 账号日志流式导出回归测试与大规模 JSON 历史查询性能基准。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from backend.core.auth import get_current_user
from backend.main import app


def _override_user():
    user = MagicMock()
    user.id = 1
    user.username = "admin"
    return user


def test_account_log_export_streams_chunks_without_full_string_buffering():
    """账号日志导出应返回 StreamingResponse 并分块流式输出，而非一次性拼接整段内存字符串。"""
    from backend.api.routes.accounts import export_account_logs

    sample_history = [
        {
            "time": f"2026-12-24T08:00:{i % 60:02d}+00:00",
            "task_name": f"task_{i % 10}",
            "success": i % 2 == 0,
            "message": f"log entry #{i} " + ("x" * 120),
        }
        for i in range(600)
    ]

    fake_service = MagicMock()
    fake_service.get_account_history_logs.return_value = sample_history

    with patch(
        "backend.services.sign_tasks.get_sign_task_service",
        return_value=fake_service,
    ):
        resp_obj = export_account_logs("acc_stream", current_user=_override_user())

    assert isinstance(resp_obj, StreamingResponse)
    assert "attachment;" in resp_obj.headers.get("content-disposition", "")
    assert "acc_stream_logs_" in resp_obj.headers.get("content-disposition", "")

    # 通过 TestClient 验证流式端点完整输出
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        with patch(
            "backend.services.sign_tasks.get_sign_task_service",
            return_value=fake_service,
        ):
            http_resp = client.get("/api/accounts/acc_stream/logs/export")
        assert http_resp.status_code == 200
        text = http_resp.text
        assert "账号日志: acc_stream" in text
        assert "log entry #0" in text
        assert "log entry #599" in text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.perf
@pytest.mark.skipif(
    os.getenv("SCALE_BENCH_FULL") != "1",
    reason="Set SCALE_BENCH_FULL=1 to run full panel scale benchmark",
)
def test_history_filter_and_export_scale_benchmark(tmp_path: Path):
    """500 任务 / 40 万事件 JSON 历史查询与流式导出性能基准（仅 SCALE_BENCH_FULL=1 运行）。"""
    from backend.api.routes.accounts import _iter_account_log_export_chunks
    from backend.services.sign_task_history_store import SignTaskHistoryStore

    history_dir = tmp_path / "history"
    signs_dir = tmp_path / "signs"
    history_dir.mkdir(parents=True, exist_ok=True)
    signs_dir.mkdir(parents=True, exist_ok=True)

    task_count = int(os.getenv("SCALE_BENCH_TASKS", "500"))
    events_per_task = int(os.getenv("SCALE_BENCH_EVENTS_PER_TASK", "800"))

    for t_idx in range(task_count):
        acc = f"acc_{t_idx % 20}"
        task = f"task_{t_idx}"
        acc_dir = history_dir / acc
        acc_dir.mkdir(parents=True, exist_ok=True)
        entries = [
            {
                "time": f"2026-12-24T{(e_idx // 3600) % 24:02d}:{(e_idx // 60) % 60:02d}:{e_idx % 60:02d}+00:00",
                "task_name": task,
                "account_name": acc,
                "success": e_idx % 5 != 0,
                "message": f"run {e_idx}",
            }
            for e_idx in range(events_per_task)
        ]
        (acc_dir / f"{task}.json").write_text(json.dumps(entries), encoding="utf-8")

    store = SignTaskHistoryStore(history_dir, signs_dir)
    t0 = time.perf_counter()
    queried = store.query_history(account="acc_0", limit=200)
    query_elapsed = time.perf_counter() - t0
    assert len(queried) == 200

    t1 = time.perf_counter()
    chunk_count = 0
    total_bytes = 0
    for chunk in _iter_account_log_export_chunks("acc_0", queried):
        chunk_count += 1
        total_bytes += len(chunk)
    export_elapsed = time.perf_counter() - t1
    assert chunk_count >= 1
    assert total_bytes > 0
    assert query_elapsed < 30.0
    assert export_elapsed < 5.0
