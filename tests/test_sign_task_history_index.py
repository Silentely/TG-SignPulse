"""签到历史轻量索引测试。"""

from __future__ import annotations

import json
from pathlib import Path

from backend.services.sign_task_history_index import (
    append_index_entry,
    build_index_entry,
    clear_index,
    clear_memory_cache,
    entry_from_history_item,
    index_file_path,
    list_recent_from_index,
    read_index_entries,
    rebuild_index_from_history_files,
    remove_index_entries_matching,
)


def setup_function() -> None:
    clear_memory_cache()


def test_build_and_append_roundtrip(tmp_path: Path):
    entry = build_index_entry(
        time="2026-07-26T10:00:00",
        account_name="acc1",
        task_name="daily",
        success=True,
        message="ok",
        failure_category="",
    )
    append_index_entry(tmp_path, entry)
    append_index_entry(
        tmp_path,
        build_index_entry(
            time="2026-07-26T11:00:00",
            account_name="acc1",
            task_name="daily",
            success=False,
            message="fail",
            failure_category="network",
        ),
    )
    path = index_file_path(tmp_path)
    assert path.exists()
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2

    recent = read_index_entries(tmp_path, limit=10)
    assert len(recent) == 2
    assert recent[0]["time"] == "2026-07-26T11:00:00"
    assert recent[0]["success"] is False
    assert recent[1]["success"] is True


def test_list_recent_prefers_memory_after_append(tmp_path: Path):
    append_index_entry(
        tmp_path,
        build_index_entry(
            time="t1",
            account_name="a",
            task_name="t",
            success=True,
        ),
    )
    items = list_recent_from_index(tmp_path, limit=5)
    assert len(items) == 1
    assert items[0]["task_name"] == "t"


def test_filter_by_account_and_date(tmp_path: Path):
    for acc, ts in [
        ("a1", "2026-01-01T01:00:00"),
        ("a2", "2026-01-02T01:00:00"),
        ("a1", "2026-01-02T02:00:00"),
    ]:
        append_index_entry(
            tmp_path,
            build_index_entry(
                time=ts,
                account_name=acc,
                task_name="x",
                success=True,
            ),
        )
    only_a1 = read_index_entries(tmp_path, limit=10, account_name="a1")
    assert len(only_a1) == 2
    assert all(e["account_name"] == "a1" for e in only_a1)

    day2 = read_index_entries(tmp_path, limit=10, date_prefix="2026-01-02")
    assert len(day2) == 2


def test_remove_and_clear(tmp_path: Path):
    append_index_entry(
        tmp_path,
        build_index_entry(time="t1", account_name="a", task_name="task", success=True),
    )
    append_index_entry(
        tmp_path,
        build_index_entry(time="t2", account_name="a", task_name="task", success=False),
    )
    n = remove_index_entries_matching(
        tmp_path, account_name="a", task_name="task", created_at="t1"
    )
    assert n == 1
    left = read_index_entries(tmp_path, limit=10)
    assert len(left) == 1
    assert left[0]["time"] == "t2"

    clear_index(tmp_path)
    assert not index_file_path(tmp_path).exists()
    assert read_index_entries(tmp_path, limit=5) == []


def test_rebuild_from_history_json(tmp_path: Path):
    hist = tmp_path / "acc1__daily.json"
    hist.write_text(
        json.dumps(
            [
                {
                    "time": "2026-03-01T00:00:00",
                    "account_name": "acc1",
                    "success": True,
                    "message": "m1",
                },
                {
                    "time": "2026-03-02T00:00:00",
                    "account_name": "acc1",
                    "success": False,
                    "message": "m2",
                    "failure_category": "timeout",
                },
            ]
        ),
        encoding="utf-8",
    )
    n = rebuild_index_from_history_files(tmp_path)
    assert n == 2
    recent = list_recent_from_index(tmp_path, limit=10, prefer_memory=False)
    assert recent[0]["time"] == "2026-03-02T00:00:00"
    assert recent[0]["failure_category"] == "timeout"


def test_entry_from_history_item():
    e = entry_from_history_item(
        {"time": "t", "success": 1, "message": "hi", "failure_category": "x"},
        task_name="tn",
        account_name="an",
    )
    assert e["task_name"] == "tn"
    assert e["account_name"] == "an"
    assert e["success"] is True


def test_list_recent_from_index_does_not_rebuild_if_index_exists_and_empty(
    tmp_path: Path, monkeypatch
):
    # Setup: an index exists with an entry for acc1, and there is a history file on disk
    entry = build_index_entry(
        time="t1", account_name="acc1", task_name="t", success=True
    )
    append_index_entry(tmp_path, entry)

    # Also create a history json file
    hist_file = tmp_path / "acc1__t.json"
    hist_file.write_text(
        json.dumps([{"time": "t1", "account_name": "acc1", "success": True}]),
        encoding="utf-8",
    )

    rebuild_called = False

    def fake_rebuild(*args, **kwargs):
        nonlocal rebuild_called
        rebuild_called = True
        return 0

    monkeypatch.setattr(
        "backend.services.sign_task_history_index.rebuild_index_from_history_files",
        fake_rebuild,
    )

    # Query for nonexistent account acc2
    results = list_recent_from_index(tmp_path, account_name="acc2", prefer_memory=False)
    assert results == []
    assert not rebuild_called, (
        "rebuild_index_from_history_files should NOT be called when index exists"
    )


def test_partial_memory_snapshot_does_not_cap_larger_query(tmp_path: Path):
    """内存镜像可能只缓存了局部条数，更大 limit 必须回退读盘而非被截断。"""
    for i in range(10):
        append_index_entry(
            tmp_path,
            build_index_entry(
                time=f"2026-01-01T00:00:{i:02d}",
                account_name="acc1",
                task_name="daily",
                success=True,
                message="ok",
            ),
        )
    # 模拟进程重启：磁盘索引仍在，内存缓存为空
    clear_memory_cache()

    first = list_recent_from_index(tmp_path, limit=5)
    assert len(first) == 5
    # 首次查询会把 5 条写进内存镜像；更大的 limit 不能被镜像截断
    assert len(list_recent_from_index(tmp_path, limit=10)) == 10
    assert len(list_recent_from_index(tmp_path, limit=None)) >= 10


def test_read_index_entries_keeps_workflow_path_and_metrics(tmp_path: Path):
    """索引行已保存 workflow_path/metrics，读取侧必须透传。"""
    append_index_entry(
        tmp_path,
        build_index_entry(
            time="2026-01-01T00:00:01",
            account_name="acc1",
            task_name="daily",
            success=True,
            message="ok",
            workflow_path=["start", "done"],
            metrics={"points": 12},
        ),
    )

    recent = read_index_entries(tmp_path, limit=1)
    assert recent[0]["workflow_path"] == ["start", "done"]
    assert recent[0]["metrics"] == {"points": 12}
