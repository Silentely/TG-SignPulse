"""内存监控工具

提供进程内存使用监控、阈值告警和自动垃圾回收能力。
适用于长期运行的后端服务，防止内存泄漏导致 OOM。
"""

from __future__ import annotations

import ctypes
import gc
import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import psutil

logger = logging.getLogger("backend.memory_monitor")


def _trim_process_memory() -> bool:
    """在 Linux glibc 环境下尝试调用 malloc_trim(0) 将空闲堆页归还给操作系统。

    非 Linux 或非 glibc 环境（如 musl / macOS / Windows）静默跳过并返回 False。
    """
    if sys.platform != "linux":
        return False
    try:
        libc = ctypes.CDLL("libc.so.6")
        malloc_trim = libc.malloc_trim
        malloc_trim.argtypes = [ctypes.c_size_t]
        malloc_trim.restype = ctypes.c_int
        return bool(malloc_trim(0))
    except (OSError, AttributeError):
        return False


@dataclass
class MemorySnapshot:
    """某一时刻的内存快照"""

    timestamp: float
    rss_bytes: int
    vms_bytes: int
    percent: float
    available_bytes: int

    @property
    def rss_mb(self) -> float:
        """RSS 内存（MB）"""
        return self.rss_bytes / (1024 * 1024)

    @property
    def vms_mb(self) -> float:
        """虚拟内存（MB）"""
        return self.vms_bytes / (1024 * 1024)

    @property
    def available_mb(self) -> float:
        """系统可用内存（MB）"""
        return self.available_bytes / (1024 * 1024)


@dataclass
class AlertRecord:
    """告警记录"""

    timestamp: float
    rss_mb: float
    threshold_mb: float
    message: str


@dataclass
class GCRecord:
    """垃圾回收记录"""

    timestamp: float
    rss_before_mb: float
    rss_after_mb: float
    freed_mb: float
    collected_objects: int


@dataclass
class MemoryMonitor:
    """内存监控器

    提供以下核心能力：
    - 周期性采集内存快照
    - 基于 RSS 阈值触发告警回调
    - 阈值超限时自动触发垃圾回收
    - 记录告警和 GC 历史

    参数:
        threshold_mb: 告警阈值（MB），超过此值触发告警和自动 GC
        gc_enabled: 是否启用自动垃圾回收
        alert_callback: 告警回调函数，接收 AlertRecord 参数
        max_history: 最大历史记录条数
        check_interval: 检查间隔秒数，用于 start/stop 自动监控
    """

    threshold_mb: float = 512.0
    gc_enabled: bool = True
    alert_callback: Optional[Callable[[AlertRecord], Any]] = None
    max_history: int = 100
    check_interval: float = 30.0
    # 自动 GC 冷却期（秒）：连续超阈值期间避免每轮 collect 阻塞事件循环
    gc_cooldown_seconds: float = 300.0

    def __post_init__(self) -> None:
        """初始化 psutil 进程句柄，校验参数合法性"""
        if self.max_history < 1:
            raise ValueError(f"max_history 必须 >= 1，收到 {self.max_history}")
        self._process = psutil.Process()

    # 内部状态
    _process: Optional[psutil.Process] = field(default=None, init=False, repr=False)
    _snapshots: List[MemorySnapshot] = field(
        default_factory=list, init=False, repr=False
    )
    _alerts: List[AlertRecord] = field(default_factory=list, init=False, repr=False)
    _gc_records: List[GCRecord] = field(default_factory=list, init=False, repr=False)
    _last_gc_forced: bool = field(default=False, init=False, repr=False)
    # 连续超阈值告警去重：True 表示当前处于告警中，回落复位前不再重复告警
    _in_alert: bool = field(default=False, init=False, repr=False)
    # 最近一次自动 GC 的时间戳（单调时钟）；None 表示从未自动执行过，
    # 冷却期仅约束两次自动 GC 之间，首次超阈值必须执行（不依赖机器开机时长）
    _last_gc_at: Optional[float] = field(default=None, init=False, repr=False)

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    def snapshot(self) -> MemorySnapshot:
        """采集当前进程内存快照

        返回:
            包含 RSS、VMS、内存占比和系统可用内存的快照对象
        """
        mem = self._process.memory_info()
        system = psutil.virtual_memory()
        snap = MemorySnapshot(
            timestamp=time.time(),
            rss_bytes=mem.rss,
            vms_bytes=mem.vms,
            percent=system.percent,
            available_bytes=system.available,
        )
        self._append_snapshot(snap)
        return snap

    def check(self) -> Optional[AlertRecord]:
        """执行一次内存检查：采集快照、判断阈值、按需触发 GC

        连续超阈值期间只告警首次：回落到阈值以下后再次超阈值才重新告警，
        避免长期超限时每轮检查（默认 30s）都刷一条告警与回调；
        GC 仍按轮执行（幂等，不因去重而跳过）。
        """
        snap = self.snapshot()
        if snap.rss_mb >= self.threshold_mb:
            alert: Optional[AlertRecord] = None
            if not self._in_alert:
                self._in_alert = True
                alert = self._trigger_alert(snap)
            # GC 冷却：长时间超限时 collect 每轮执行会周期性阻塞事件循环，
            # 距上次自动 GC 不足冷却期则跳过（幂等且避免反复全量扫描）；
            # 首次超阈值（_last_gc_at 为 None）必定执行，不受冷却约束
            if self.gc_enabled and (
                self._last_gc_at is None
                or time.monotonic() - self._last_gc_at >= self.gc_cooldown_seconds
            ):
                self._do_gc(snap)
            return alert
        self._in_alert = False
        return None

    def force_gc(self) -> GCRecord:
        """手动强制执行垃圾回收

        不经过阈值判断，直接执行 GC 并返回回收记录。
        """
        snap_before = self.snapshot()
        return self._do_gc(snap_before)

    @property
    def current_rss_mb(self) -> float:
        """当前 RSS 内存（MB），不产生历史记录"""
        return self._process.memory_info().rss / (1024 * 1024)

    @property
    def snapshots(self) -> List[MemorySnapshot]:
        """历史内存快照列表（只读副本）"""
        return list(self._snapshots)

    @property
    def alerts(self) -> List[AlertRecord]:
        """历史告警记录列表（只读副本）"""
        return list(self._alerts)

    @property
    def gc_records(self) -> List[GCRecord]:
        """历史 GC 记录列表（只读副本）"""
        return list(self._gc_records)

    def clear_history(self) -> None:
        """清空所有历史记录"""
        self._snapshots.clear()
        self._alerts.clear()
        self._gc_records.clear()
        self._in_alert = False

    def get_stats(self) -> Dict[str, Any]:
        """获取监控统计摘要

        返回:
            包含当前内存、阈值、历史快照数、告警数、GC 数等信息的字典
        """
        return {
            "current_rss_mb": round(self.current_rss_mb, 2),
            "threshold_mb": self.threshold_mb,
            "gc_enabled": self.gc_enabled,
            "snapshot_count": len(self._snapshots),
            "alert_count": len(self._alerts),
            "gc_count": len(self._gc_records),
            "in_alert": self._in_alert,
        }

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _append_snapshot(self, snap: MemorySnapshot) -> None:
        """追加快照，超出容量时淘汰最旧记录"""
        self._snapshots.append(snap)
        if len(self._snapshots) > self.max_history:
            self._snapshots = self._snapshots[-self.max_history :]

    def _trigger_alert(self, snap: MemorySnapshot) -> AlertRecord:
        """生成告警记录并调用回调"""
        alert = AlertRecord(
            timestamp=snap.timestamp,
            rss_mb=round(snap.rss_mb, 2),
            threshold_mb=self.threshold_mb,
            message=(
                f"内存使用 {snap.rss_mb:.1f} MB 超过阈值 {self.threshold_mb:.1f} MB"
            ),
        )
        self._alerts.append(alert)
        if len(self._alerts) > self.max_history:
            self._alerts = self._alerts[-self.max_history :]

        logger.warning(alert.message)

        if self.alert_callback is not None:
            try:
                self.alert_callback(alert)
            except Exception:
                logger.exception("告警回调执行失败")

        return alert

    def _do_gc(self, snap_before: MemorySnapshot) -> GCRecord:
        """执行垃圾回收并记录结果"""
        self._last_gc_at = time.monotonic()
        rss_before_mb = snap_before.rss_mb
        collected = gc.collect()
        _trim_process_memory()
        # GC 与堆修剪完成后重新采样
        rss_after_bytes = self._process.memory_info().rss
        rss_after_mb = rss_after_bytes / (1024 * 1024)
        freed_mb = rss_before_mb - rss_after_mb

        record = GCRecord(
            timestamp=time.time(),
            rss_before_mb=round(rss_before_mb, 2),
            rss_after_mb=round(rss_after_mb, 2),
            freed_mb=round(freed_mb, 2),
            collected_objects=collected,
        )
        self._gc_records.append(record)
        if len(self._gc_records) > self.max_history:
            self._gc_records = self._gc_records[-self.max_history :]

        if freed_mb > 0:
            logger.info(
                "GC 完成：回收 %d 个对象，释放 %.2f MB（%.1f -> %.1f MB）",
                collected,
                freed_mb,
                rss_before_mb,
                rss_after_mb,
            )
        else:
            logger.debug(
                "GC 完成：回收 %d 个对象，内存未显著下降（%.1f MB）",
                collected,
                rss_after_mb,
            )

        return record
