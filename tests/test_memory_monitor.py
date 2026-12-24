"""backend.utils.memory_monitor.MemoryMonitor 单元测试"""

from __future__ import annotations

import pytest

from backend.utils.memory_monitor import MemoryMonitor


def test_snapshot_and_stats():
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=10)
    snap = monitor.snapshot()
    assert snap.rss_bytes > 0
    assert snap.rss_mb > 0
    stats = monitor.get_stats()
    assert stats["snapshot_count"] == 1
    assert stats["threshold_mb"] == 10_000
    assert "current_rss_mb" in stats


def test_check_below_threshold_returns_none():
    monitor = MemoryMonitor(threshold_mb=10_000)
    assert monitor.check() is None
    assert monitor.alerts == []


def test_check_above_threshold_alerts_and_gc():
    alerts = []
    monitor = MemoryMonitor(
        threshold_mb=0.000001,  # 几乎必然超限
        gc_enabled=True,
        alert_callback=alerts.append,
        max_history=5,
    )
    alert = monitor.check()
    assert alert is not None
    assert alert.rss_mb >= alert.threshold_mb
    assert len(monitor.alerts) == 1
    assert len(alerts) == 1
    assert len(monitor.gc_records) >= 1


def test_force_gc_and_clear_history():
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=3)
    monitor.snapshot()
    record = monitor.force_gc()
    assert record.collected_objects >= 0
    assert len(monitor.gc_records) == 1
    monitor.clear_history()
    assert monitor.snapshots == []
    assert monitor.alerts == []
    assert monitor.gc_records == []


def test_invalid_max_history():
    with pytest.raises(ValueError):
        MemoryMonitor(max_history=0)


def test_alert_callback_exception_does_not_propagate():
    """告警回调抛异常时不应影响 check 主流程，应被吞掉并记录日志。"""

    def bad_callback(_alert):
        raise RuntimeError("callback boom")

    monitor = MemoryMonitor(
        threshold_mb=0.000001,
        gc_enabled=False,
        alert_callback=bad_callback,
        max_history=5,
    )
    alert = monitor.check()
    assert alert is not None
    assert len(monitor.alerts) == 1


def test_gc_disabled_skips_gc_but_still_alerts():
    """gc_enabled=False 时只告警不回收。"""
    monitor = MemoryMonitor(
        threshold_mb=0.000001,
        gc_enabled=False,
        max_history=5,
    )
    alert = monitor.check()
    assert alert is not None
    assert monitor.gc_records == []


def test_snapshots_evicted_beyond_max_history():
    """快照超过 max_history 应淘汰最旧。"""
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=2)
    s1 = monitor.snapshot()
    monitor.snapshot()
    s3 = monitor.snapshot()
    snaps = monitor.snapshots
    assert len(snaps) == 2
    assert s1 not in snaps
    assert s3 in snaps


def test_repeated_above_threshold_alerts_only_once_until_reset():
    """连续超阈值只告警首次；回落复位后再次超阈值才重新告警（防告警刷屏）。"""
    alerts = []
    monitor = MemoryMonitor(
        threshold_mb=0.000001,  # 几乎必然超限
        gc_enabled=False,
        alert_callback=alerts.append,
        max_history=10,
    )
    assert monitor.check() is not None
    # 仍在超限区间：不再重复告警
    assert monitor.check() is None
    assert monitor.check() is None
    assert len(monitor.alerts) == 1
    assert len(alerts) == 1

    # 回落到阈值以下：状态复位
    monitor.threshold_mb = 10_000
    assert monitor.check() is None
    # 再次超限：重新告警
    monitor.threshold_mb = 0.000001
    assert monitor.check() is not None
    assert len(monitor.alerts) == 2
    assert len(alerts) == 2


def test_gc_still_runs_during_alert_dedup():
    """告警去重不应跳过 GC：超阈值时执行回收（冷却期内跳过重复 collect）。"""
    monitor = MemoryMonitor(
        threshold_mb=0.000001,
        gc_enabled=True,
        max_history=10,
    )
    monitor.check()
    gc_after_first = len(monitor.gc_records)
    assert gc_after_first >= 1
    # 冷却期内（默认 300s）第二轮不再 collect，避免长时间超限反复阻塞事件循环
    monitor.check()
    assert len(monitor.gc_records) == gc_after_first


def test_gc_cooldown_expires_after_interval():
    """冷却期过后再次超阈值会重新 collect。"""
    monitor = MemoryMonitor(
        threshold_mb=0.000001,
        gc_enabled=True,
        max_history=10,
        gc_cooldown_seconds=0.0,  # 冷却关闭：每轮执行
    )
    monitor.check()
    monitor.check()
    assert len(monitor.gc_records) >= 2


def test_current_rss_mb_does_not_record_history():
    """current_rss_mb 不应产生快照历史。"""
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=10)
    before = len(monitor.snapshots)
    _ = monitor.current_rss_mb
    assert len(monitor.snapshots) == before


def test_get_stats_counts():
    monitor = MemoryMonitor(threshold_mb=0.000001, gc_enabled=True, max_history=5)
    monitor.check()
    stats = monitor.get_stats()
    assert stats["snapshot_count"] >= 1
    assert stats["alert_count"] == 1
    assert stats["gc_count"] >= 1
    assert stats["gc_enabled"] is True
    assert stats["in_alert"] is True


def test_force_gc_returns_record_even_without_alert():
    """未超阈值时 force_gc 仍应执行并返回记录。"""
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=5)
    record = monitor.force_gc()
    assert record is not None
    assert record.collected_objects >= 0
    assert len(monitor.gc_records) == 1


def test_snapshot_has_memory_fields():
    """快照字段应含 RSS/VMS/percent/available。"""
    monitor = MemoryMonitor(threshold_mb=10_000, max_history=5)
    snap = monitor.snapshot()
    assert snap.rss_bytes > 0
    assert snap.vms_bytes >= 0
    assert 0 <= snap.percent <= 100
    assert snap.available_bytes >= 0
    assert snap.rss_mb > 0
    assert snap.vms_mb >= 0
    assert snap.available_mb >= 0


def test_do_gc_calls_trim_process_memory_before_resampling(monkeypatch):
    """GC 后应调用 _trim_process_memory 并在其后重新采样 RSS。"""
    from backend.utils import memory_monitor as mm

    calls = []

    def fake_gc_collect():
        calls.append("gc_collect")
        return 7

    def fake_trim():
        calls.append("malloc_trim")
        return True

    monkeypatch.setattr(mm.gc, "collect", fake_gc_collect)
    monkeypatch.setattr(mm, "_trim_process_memory", fake_trim)

    monitor = MemoryMonitor(threshold_mb=10_000, max_history=5)
    original_memory_info = monitor._process.memory_info

    def tracked_memory_info():
        calls.append("memory_info")
        return original_memory_info()

    monkeypatch.setattr(monitor._process, "memory_info", tracked_memory_info)

    record = monitor.force_gc()
    assert record.collected_objects == 7
    assert calls == ["memory_info", "gc_collect", "malloc_trim", "memory_info"]


def test_trim_process_memory_skips_on_non_linux(monkeypatch):
    """非 Linux 平台应静默跳过并返回 False。"""
    from backend.utils import memory_monitor as mm

    monkeypatch.setattr(mm.sys, "platform", "darwin")
    assert mm._trim_process_memory() is False


def test_trim_process_memory_handles_missing_glibc(monkeypatch):
    """缺少 libc.so.6 或 malloc_trim（如 musl）时应安全返回 False。"""
    from types import SimpleNamespace

    from backend.utils import memory_monitor as mm

    monkeypatch.setattr(mm.sys, "platform", "linux")

    def raise_oserror(_name):
        raise OSError("libc.so.6 not found")

    monkeypatch.setattr(mm.ctypes, "CDLL", raise_oserror)
    assert mm._trim_process_memory() is False

    # 覆盖 libc 存在但未导出 malloc_trim 的场景（AttributeError 分支）
    monkeypatch.setattr(mm.ctypes, "CDLL", lambda _name: SimpleNamespace())
    assert mm._trim_process_memory() is False
