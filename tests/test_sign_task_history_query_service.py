"""SignTaskHistoryQueryService 单元测试与 SignTaskService 薄委托一致性验证。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from backend.services.sign_task_history_io import legacy_history_file_path
from backend.services.sign_task_history_query_service import (
    SignTaskHistoryQueryService,
)
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_tasks import SignTaskService
from backend.utils.atomic_io import write_json_atomic


def _make_sign_task_service(tmp_path: Path) -> SignTaskService:
    service = SignTaskService.__new__(SignTaskService)
    service.signs_dir = tmp_path / "signs"
    service.run_history_dir = tmp_path / "history"
    service.signs_dir.mkdir(parents=True, exist_ok=True)
    service.run_history_dir.mkdir(parents=True, exist_ok=True)
    service._history_max_entries = 100
    service._history_max_flow_lines = 5000
    service._history_max_line_chars = 2000
    service._history_store = None
    service.history_store = SignTaskHistoryStore(
        service.run_history_dir,
        service.signs_dir,
        max_entries_per_file=100,
        max_flow_lines=5000,
        max_line_chars=2000,
    )
    service._history_query_service = service._build_history_query_service()
    return service


def test_public_and_private_history_methods_exist_on_sign_task_service():
    """断言所有公开方法与只读私有 helper 仍作为 SignTaskService 上的可调用方法存在。"""
    expected_methods = [
        "get_history",
        "get_history_page",
        "get_task_history",
        "get_recent_history_logs",
        "get_filtered_history_logs",
        "get_account_history_logs",
        "get_history_entry",
        "get_history_detail",
        "get_history_log_detail",
        "get_history_trends",
        "get_task_calendar_entries",
        "get_task_history_logs",
        "_normalize_flow_logs",
        "_load_history_entries",
        "_resolve_existing_history_file",
        "_legacy_history_candidates",
        "_load_history_payload_from_file",
        "_count_history_entries",
    ]
    for name in expected_methods:
        assert hasattr(SignTaskService, name), f"Missing SignTaskService.{name}"
        assert callable(getattr(SignTaskService, name))


def test_history_query_service_matches_store_outputs_and_dynamic_store_swap(
    tmp_path: Path,
):
    """验证分页/过滤/详情/趋势输出一致，且运行期替换 history_store 立即生效。"""
    service = _make_sign_task_service(tmp_path)
    store_a = service.history_store
    assert store_a is not None

    t1 = "2026-12-20T08:00:00Z"
    t2 = "2026-12-21T09:00:00Z"
    store_a.record_run(
        "alice",
        "daily",
        {
            "time": t1,
            "success": True,
            "aggregate_status": "confirmed",
            "flow_logs": ["ok line 1"],
        },
        publish_event=False,
    )
    store_a.record_run(
        "bob",
        "daily",
        {
            "time": t2,
            "success": False,
            "aggregate_status": "failed",
            "flow_logs": ["err line 2"],
        },
        publish_event=False,
    )

    assert service.get_history(limit=10) == store_a.query_history(limit=10)
    assert service.get_history_page(account="alice", limit=10) == store_a.query_history(
        account="alice", limit=10
    )
    assert service.get_task_history("daily", account_name="bob") == (
        store_a.query_history(account="bob", task="daily", limit=50)
    )
    assert service.get_recent_history_logs(limit=5) == store_a.query_history(limit=5)
    assert service.get_filtered_history_logs(
        account_name="alice", date="2026-12-20", limit=20
    ) == store_a.query_history(account="alice", limit=20, date_filter="2026-12-20")
    assert service.get_account_history_logs("bob", limit=5) == store_a.query_history(
        account="bob", limit=5
    )

    detail = service.get_history_entry("alice", "daily", t1)
    assert detail == store_a.get_history_entry("alice", "daily", t1)
    assert service.get_history_detail("alice", "daily", t1) == detail
    assert service.get_history_log_detail("alice", "daily", t1) == detail
    assert service.get_history_trends(days=7) == store_a.get_history_trends(days=7)

    # 私有只读 helper 薄委托
    norm_lines, truncated, total_lines = service._normalize_flow_logs(
        ["line1", "line2"]
    )
    assert norm_lines == ["line1", "line2"]
    assert truncated is False
    assert total_lines == 2
    assert len(service._load_history_entries("daily", account_name="alice")) == 1
    history_file = service._resolve_existing_history_file("daily", account_name="alice")
    assert history_file is not None
    assert (
        service._count_history_entries(
            SignTaskService._load_history_payload_from_file(history_file)
        )
        == 1
    )
    assert isinstance(service._legacy_history_candidates("daily", "alice"), list)

    # 运行期替换 history_store 后必须读取新 store，而非缓存旧 store
    store_b_dir = tmp_path / "history_b"
    store_b_dir.mkdir(parents=True, exist_ok=True)
    store_b = SignTaskHistoryStore(store_b_dir, service.signs_dir)
    t3 = "2026-12-22T10:00:00Z"
    store_b.record_run(
        "charlie",
        "weekly",
        {"time": t3, "success": True, "flow_logs": ["from store b"]},
        publish_event=False,
    )
    service.history_store = store_b
    rows = service.get_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["account_name"] == "charlie"
    assert rows[0]["task_name"] == "weekly"


def test_task_calendar_entries_legacy_attribution_and_unbound_call(tmp_path: Path):
    """验证 legacy 未带 account_name 的历史归属逻辑及 SimpleNamespace unbound 调用兼容。"""
    store = SignTaskHistoryStore(tmp_path)
    legacy_path = legacy_history_file_path(tmp_path, "daily")
    write_json_atomic(
        legacy_path,
        [
            {"time": "2026-12-01T01:00:00Z", "success": True},
            {
                "time": "2026-12-02T01:00:00Z",
                "account_name": "bob",
                "success": True,
            },
        ],
    )

    # 多账号归属同一任务时，未标记 account_name 的 legacy 条目不可归属到任一账号
    multi_owner_ns = SimpleNamespace(
        history_store=store,
        list_tasks=lambda: [
            {"name": "daily", "account_name": "alice"},
            {"name": "daily", "account_name": "bob"},
        ],
        _normalize_account_names=SignTaskService._normalize_account_names,
    )
    assert (
        SignTaskService.get_task_calendar_entries(multi_owner_ns, "daily", "alice")
        == []
    )
    bob_entries = SignTaskService.get_task_calendar_entries(
        multi_owner_ns, "daily", "bob"
    )
    assert [e["time"] for e in bob_entries] == ["2026-12-02T01:00:00Z"]

    # 单一归属者时，未标记条目可归属给该唯一账号
    single_owner_ns = SimpleNamespace(
        history_store=store,
        list_tasks=lambda: [{"name": "daily", "account_name": "alice"}],
        _normalize_account_names=SignTaskService._normalize_account_names,
    )
    alice_entries = SignTaskService.get_task_calendar_entries(
        single_owner_ns, "daily", "alice"
    )
    assert [e["time"] for e in alice_entries] == ["2026-12-01T01:00:00Z"]


def test_get_task_history_logs_merges_keyword_monitor_and_aggregates_accounts(
    tmp_path: Path,
):
    """验证按任务历史日志合并 keyword_monitor、多账号聚合及监控异常降级。"""
    store = SignTaskHistoryStore(tmp_path)
    store.record_run(
        "alice",
        "daily",
        {"time": "2026-12-20T08:00:00Z", "success": True},
        publish_event=False,
    )
    store.record_run(
        "bob",
        "daily",
        {"time": "2026-12-21T08:00:00Z", "success": True},
        publish_event=False,
    )

    class _StubMonitor:
        def get_task_history_entry(
            self, task_name: str, account_name: str
        ) -> dict[str, Any] | None:
            if account_name == "alice":
                return {
                    "time": "2026-12-22T00:00:00Z",
                    "account_name": "alice",
                    "task_name": task_name,
                    "source": "keyword_monitor",
                }
            return None

    query_service = SignTaskHistoryQueryService(
        get_history_store=lambda: store,
        get_task=lambda name, aggregate=True: (
            {"name": name, "account_names": ["alice", "bob"]}
            if name == "daily"
            else None
        ),
        get_keyword_monitor_service=lambda: _StubMonitor(),
    )

    # 指定账号：监控条目置顶 + store 历史
    alice_logs = query_service.get_task_history_logs("daily", account_name="alice")
    assert len(alice_logs) == 2
    assert alice_logs[0]["source"] == "keyword_monitor"
    assert alice_logs[1]["time"] == "2026-12-20T08:00:00Z"

    # 不指定账号：按所有归属账号聚合并按时间倒序
    agg_logs = query_service.get_task_history_logs("daily", account_name=None, limit=10)
    assert [row["time"] for row in agg_logs] == [
        "2026-12-22T00:00:00Z",
        "2026-12-21T08:00:00Z",
        "2026-12-20T08:00:00Z",
    ]

    # 任务不存在返回空
    assert query_service.get_task_history_logs("missing", account_name=None) == []

    # keyword_monitor 抛异常时降级不影响历史返回
    class _BrokenMonitor:
        def get_task_history_entry(self, task_name: str, account_name: str) -> Any:
            raise RuntimeError("monitor unavailable")

    degraded_service = SignTaskHistoryQueryService(
        get_history_store=lambda: store,
        get_keyword_monitor_service=lambda: _BrokenMonitor(),
    )
    degraded_logs = degraded_service.get_task_history_logs(
        "daily", account_name="alice"
    )
    assert len(degraded_logs) == 1
    assert degraded_logs[0]["time"] == "2026-12-20T08:00:00Z"
