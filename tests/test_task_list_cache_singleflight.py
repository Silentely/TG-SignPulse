"""PERF-5 verification: explicit task-list snapshot cache, single-flight,
off-loop async scan, incremental/lazy write invalidation, and keyword_monitor
off-loop/version-aware rule loading.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from backend.services.sign_tasks import SignTaskService
from backend.utils.cache import TTLCache


def _make_isolated_service(tmp_path: Path, *, ttl: float = 30.0) -> SignTaskService:
    svc = SignTaskService.__new__(SignTaskService)
    svc.workdir = tmp_path / "workdir"
    svc.signs_dir = svc.workdir / "signs"
    svc.run_history_dir = svc.workdir / "history"
    svc.signs_dir.mkdir(parents=True, exist_ok=True)
    svc.run_history_dir.mkdir(parents=True, exist_ok=True)
    svc._active_logs = {}
    svc._active_logs_by_run = {}
    svc._active_tasks = {}
    svc._cleanup_tasks = {}
    svc._run_statuses = {}
    svc._run_status_cleanup_tasks = {}
    svc._background_run_tasks = {}
    svc._draining = False
    svc._tasks_cache = None
    svc._task_config_epoch = 0
    svc._sync_failures = []
    svc._scheduler_sync_failures = []
    svc._wildcard_removed_cache = {}
    svc._cache_refresh_deferred = 0
    svc._cache_refresh_dirty = False
    svc._cache_refresh_lock = threading.Lock()
    svc._tasks_list_ttl = TTLCache(maxsize=2, ttl=ttl)
    svc._account_locks = {}
    svc._account_last_run_end = {}
    svc._history_max_entries = 100
    svc._history_max_flow_lines = 5000
    svc._history_max_line_chars = 2000
    svc._max_account_last_run_entries = 100
    svc._history_store = None
    svc._history_query_service = svc._build_history_query_service()
    return svc


def _write_task_config(
    svc: SignTaskService,
    account: str,
    task_name: str,
    *,
    sign_at: str = "0 8 * * *",
    enabled: bool = True,
    chats: List[Dict[str, Any]] | None = None,
) -> Path:
    task_dir = svc.signs_dir / account / task_name
    task_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "sign_at": sign_at,
        "chats": chats if chats is not None else [{"chat_id": 10001}],
        "account_name": account,
        "enabled": enabled,
    }
    cfg_path = task_dir / "config.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    return cfg_path


def test_empty_task_list_is_cached_and_hot_hit_without_rescan(tmp_path: Path):
    """0 任务场景：空列表是合法快照，首次扫 1 次，后续热命中不重扫且 <1ms。"""
    svc = _make_isolated_service(tmp_path, ttl=30.0)
    scan_calls = 0
    orig_scan = svc.scan_task_configs

    def counting_scan():
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan()

    svc.scan_task_configs = counting_scan  # type: ignore[method-assign]

    first = svc.list_tasks()
    assert first == []
    assert scan_calls == 1

    t0 = time.perf_counter()
    for _ in range(50):
        assert svc.list_tasks() == []
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert scan_calls == 1
    assert elapsed_ms / 50.0 < 1.0
    stats = svc.get_task_list_cache_stats()
    assert stats["hits"] >= 50
    assert stats["has_snapshot"] is True
    assert stats["snapshot_size"] == 0


def test_ttl_expiry_does_not_fallback_to_stale_tasks_cache(tmp_path: Path):
    """TTL 过期后必须刷新，不得静默回退到无 TTL 的 _tasks_cache 旧值。"""
    svc = _make_isolated_service(tmp_path, ttl=0.05)
    _write_task_config(svc, "acc1", "t1", sign_at="0 8 * * *")

    first = svc.list_tasks()
    assert len(first) == 1
    assert first[0]["sign_at"] == "0 8 * * *"
    assert svc._tasks_cache is not None

    # 外部直接篡改磁盘，但 _tasks_cache 仍持有旧值
    _write_task_config(svc, "acc1", "t1", sign_at="0 9 * * *")
    # 未过期前仍命中缓存
    still_cached = svc.list_tasks()
    assert still_cached[0]["sign_at"] == "0 8 * * *"

    # 等待 TTL 过期
    time.sleep(0.08)
    refreshed = svc.list_tasks()
    assert len(refreshed) == 1
    assert refreshed[0]["sign_at"] == "0 9 * * *"


def test_force_refresh_bypasses_fresh_cache(tmp_path: Path):
    """未过期时 force_refresh=True 强制重扫并返回最新配置。"""
    svc = _make_isolated_service(tmp_path, ttl=30.0)
    _write_task_config(svc, "acc1", "t1", sign_at="0 8 * * *")

    assert svc.list_tasks()[0]["sign_at"] == "0 8 * * *"
    _write_task_config(svc, "acc1", "t1", sign_at="0 10 * * *")

    # 非强制仍命中缓存
    assert svc.list_tasks()[0]["sign_at"] == "0 8 * * *"
    # 强制刷新立即看到最新值
    assert svc.list_tasks(force_refresh=True)[0]["sign_at"] == "0 10 * * *"


def test_concurrent_20_threads_singleflight_triggers_one_scan(tmp_path: Path):
    """20 并发同步请求（冷启动 + TTL 过期后）各自只触发 1 次 scan_task_configs。"""
    svc = _make_isolated_service(tmp_path, ttl=0.05)
    _write_task_config(svc, "acc1", "t1")

    scan_calls = 0
    scan_lock = threading.Lock()
    orig_scan = svc.scan_task_configs

    def slow_scan():
        nonlocal scan_calls
        with scan_lock:
            scan_calls += 1
        time.sleep(0.03)
        return orig_scan()

    svc.scan_task_configs = slow_scan  # type: ignore[method-assign]

    def _run_batch() -> List[List[Dict[str, Any]]]:
        barrier = threading.Barrier(20)
        results: List[List[Dict[str, Any]]] = []
        res_lock = threading.Lock()

        def worker():
            barrier.wait()
            out = svc.list_tasks()
            with res_lock:
                results.append(out)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        return results

    batch1 = _run_batch()
    assert len(batch1) == 20
    assert all(len(r) == 1 and r[0]["name"] == "t1" for r in batch1)
    assert scan_calls == 1

    # TTL 过期后再次 20 并发
    time.sleep(0.08)
    batch2 = _run_batch()
    assert len(batch2) == 20
    assert all(len(r) == 1 and r[0]["name"] == "t1" for r in batch2)
    assert scan_calls == 2


@pytest.mark.asyncio
async def test_async_alist_tasks_20_concurrent_off_loop_singleflight(tmp_path: Path):
    """异步入口 alist_tasks 20 并发仅 1 次扫描，且扫描运行在非事件循环线程。"""
    svc = _make_isolated_service(tmp_path, ttl=30.0)
    _write_task_config(svc, "acc1", "t1")

    loop_tid = threading.get_ident()
    scan_tids: List[int] = []
    orig_scan = svc.scan_task_configs

    def tracking_scan():
        scan_tids.append(threading.get_ident())
        time.sleep(0.02)
        return orig_scan()

    svc.scan_task_configs = tracking_scan  # type: ignore[method-assign]

    results = await asyncio.gather(*(svc.alist_tasks() for _ in range(20)))
    assert len(results) == 20
    assert all(len(r) == 1 and r[0]["name"] == "t1" for r in results)
    assert len(scan_tids) == 1
    assert scan_tids[0] != loop_tid


def test_single_task_write_visible_without_eager_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """单任务写入后不立即全量扫描，且下一次 list_tasks 立即读到新/删除结果。"""
    svc = _make_isolated_service(tmp_path, ttl=30.0)
    monkeypatch.setattr(
        "backend.scheduler.add_or_update_sign_task_job", lambda *a, **kw: None
    )
    monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda *a, **kw: None)

    scan_calls = 0
    orig_scan = svc.scan_task_configs

    def counting_scan():
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan()

    svc.scan_task_configs = counting_scan  # type: ignore[method-assign]

    # 场景 A：冷缓存单任务创建 -> 写后不强制全量扫描，下一次读取扫 1 次即看到新任务
    svc.create_task(
        task_name="cold_task",
        account_name="acc1",
        sign_at="0 8 * * *",
        chats=[],
    )
    assert scan_calls == 0

    listed = svc.list_tasks()
    assert [t["name"] for t in listed] == ["cold_task"]
    assert scan_calls == 1

    # 场景 B：热缓存单任务创建 -> 增量更新缓存，0 次全量扫描，下一次读取立即可见且 0 次扫描
    svc.create_task(
        task_name="hot_task",
        account_name="acc1",
        sign_at="0 9 * * *",
        chats=[],
    )
    assert scan_calls == 1
    listed2 = svc.list_tasks()
    assert [t["name"] for t in listed2] == ["cold_task", "hot_task"]
    assert scan_calls == 1

    # 场景 C：热缓存单任务更新 -> 增量更新缓存，0 次全量扫描，下一次读取立即可见新配置
    svc.update_task(
        task_name="hot_task",
        account_name="acc1",
        sign_at="0 10 * * *",
    )
    assert scan_calls == 1
    listed_updated = svc.list_tasks()
    by_name = {t["name"]: t for t in listed_updated}
    assert by_name["hot_task"]["sign_at"] == "0 10 * * *"
    assert scan_calls == 1

    # 场景 D：热缓存单任务删除 -> 增量移除，0 次全量扫描，下一次读取立即不可见
    deleted = svc.delete_task("hot_task", account_name="acc1")
    assert deleted is True
    assert scan_calls == 1
    listed3 = svc.list_tasks()
    assert [t["name"] for t in listed3] == ["cold_task"]
    assert scan_calls == 1


def test_batch_defer_cache_refresh_coalesces_writes_to_one_scan(tmp_path: Path):
    """批量写使用 defer_cache_refresh 合并为退出时 1 次刷新。"""
    svc = _make_isolated_service(tmp_path, ttl=30.0)
    _write_task_config(svc, "acc1", "t1")

    scan_calls = 0
    orig_scan = svc.scan_task_configs

    def counting_scan():
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan()

    svc.scan_task_configs = counting_scan  # type: ignore[method-assign]

    with svc.defer_cache_refresh():
        svc._refresh_tasks_cache_after_write()
        svc._refresh_tasks_cache_after_write()
        svc._refresh_tasks_cache_after_write()
        assert scan_calls == 0

    assert scan_calls == 1
    # 退出后已预热，再次读取不重复扫描
    assert len(svc.list_tasks()) == 1
    assert scan_calls == 1


@pytest.mark.asyncio
async def test_keyword_monitor_restart_from_tasks_off_loop_and_version_skip(
    tmp_path: Path,
):
    """keyword_monitor.restart_from_tasks 在非事件循环线程加载规则，版本未变时跳过重扫。"""
    from backend.services.keyword_monitor.runtime import KeywordMonitorService

    svc = _make_isolated_service(tmp_path, ttl=30.0)
    _write_task_config(
        svc,
        "acc1",
        "kw_task",
        chats=[
            {
                "chat_id": 12345,
                "name": "grp",
                "actions": [{"action": 8, "keywords": ["hello"]}],
            }
        ],
    )

    loop_tid = threading.get_ident()
    load_tids: List[int] = []
    list_calls = 0
    scan_calls = 0

    orig_scan = svc.scan_task_configs
    orig_list = svc.list_tasks

    def tracking_scan():
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan()

    def tracking_list(*args, **kwargs):
        nonlocal list_calls
        list_calls += 1
        return orig_list(*args, **kwargs)

    svc.scan_task_configs = tracking_scan  # type: ignore[method-assign]
    svc.list_tasks = tracking_list  # type: ignore[method-assign]

    monitor = KeywordMonitorService()
    orig_load_rules = monitor._load_rules

    def tracking_load_rules(*args, **kwargs):
        load_tids.append(threading.get_ident())
        return orig_load_rules(*args, **kwargs)

    monitor._load_rules = tracking_load_rules  # type: ignore[method-assign]
    # 让 _handlers_are_active_for 返回 True，避免真正连接 Telegram 客户端
    monitor._handlers_are_active_for = lambda rules: True  # type: ignore[method-assign]

    with patch(
        "backend.services.sign_tasks.get_sign_task_service",
        return_value=svc,
    ):
        # 先预热一次并模拟已激活该规则集，验证二次调用早退 + 版本跳过
        initial_rules = orig_load_rules()
        assert len(initial_rules) == 1
        assert list_calls == 1
        assert scan_calls == 1
        monitor._active_key = monitor._rules_key(initial_rules)

        # 第一次 restart_from_tasks：在非事件循环线程执行，且版本未变跳过 list_tasks/scan
        await monitor.restart_from_tasks()
        assert len(load_tids) == 1
        assert load_tids[0] != loop_tid
        assert list_calls == 1
        assert scan_calls == 1

        # 写入变更使版本递增，再次 restart_from_tasks 应触发重新加载
        svc.invalidate_tasks_cache()
        await monitor.restart_from_tasks()
        assert len(load_tids) == 2
        assert load_tids[1] != loop_tid
        assert list_calls == 2
        assert scan_calls == 2
