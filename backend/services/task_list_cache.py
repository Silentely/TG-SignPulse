"""任务列表显式快照缓存与 single-flight 协调器（PERF-5）。

设计要点：
1. 显式区分 cache miss / TTL 过期 与 合法空列表（`TaskListSnapshot(tasks=[])`），
   不再用 `[]` 兼作未命中，避免 0 任务部署反复全盘扫描。
2. TTL 过期后必须触发刷新，绝不回退到无 TTL 的旧缓存。
3. single-flight：同一时刻只允许一个扫描在途，并发同步/异步请求共享该次扫描结果；
   异步入口通过 `asyncio.to_thread` 卸载扫描与等待，不阻塞事件循环。
4. 支持单任务写后的增量更新（upsert / remove）与显式失效，保持外部 `config.json`
   修改在原 TTL 过期后可见。
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional


@dataclass(frozen=True)
class TaskListSnapshot:
    """不可变元信息 + 任务条目列表快照。"""

    tasks: list[dict[str, Any]]
    epoch: int
    created_at: float
    expires_at: float
    version: int


class _InFlightScan:
    """单次在途扫描的协调对象，避免跨轮复用 Event 产生 ABA 竞态。"""

    __slots__ = ("epoch", "event", "tasks", "error", "completed")

    def __init__(self, epoch: int) -> None:
        self.epoch = epoch
        self.event = threading.Event()
        self.tasks: Optional[list[dict[str, Any]]] = None
        self.error: Optional[BaseException] = None
        self.completed = False


class TaskListCache:
    """线程安全的任务列表快照缓存 + single-flight 协调器。"""

    def __init__(
        self,
        *,
        ttl: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(float(ttl), 0.001)
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot: Optional[TaskListSnapshot] = None
        self._version = 0
        self._inflight: Optional[_InFlightScan] = None

        # 内部诊断计数器
        self._hits = 0
        self._misses = 0
        self._expired_misses = 0
        self._scans = 0
        self._singleflight_waits = 0
        self._incremental_updates = 0
        self._invalidations = 0

    @property
    def ttl(self) -> float:
        return self._ttl

    def set_ttl(self, ttl: float) -> None:
        with self._lock:
            self._ttl = max(float(ttl), 0.001)

    def _next_version_locked(self) -> int:
        self._version += 1
        return self._version

    def _get_fresh_locked(self) -> Optional[TaskListSnapshot]:
        snap = self._snapshot
        if snap is None:
            return None
        if self._clock() >= snap.expires_at:
            return None
        return snap

    def get_fresh(self) -> Optional[TaskListSnapshot]:
        """返回未过期快照；未填充或已过期返回 None（合法空列表返回非 None 快照）。"""
        with self._lock:
            return self._get_fresh_locked()

    def get_version_token(self) -> Optional[tuple[int, int]]:
        """返回当前未过期快照的 `(epoch, version)`，miss 或过期返回 None。"""
        with self._lock:
            snap = self._get_fresh_locked()
            if snap is None:
                return None
            return (snap.epoch, snap.version)

    def publish(self, tasks: list[dict[str, Any]], epoch: int) -> TaskListSnapshot:
        """发布一次完整扫描结果，刷新 TTL（空列表同样为合法快照）。"""
        now = self._clock()
        items = list(tasks)
        with self._lock:
            snap = TaskListSnapshot(
                tasks=items,
                epoch=epoch,
                created_at=now,
                expires_at=now + self._ttl,
                version=self._next_version_locked(),
            )
            self._snapshot = snap
            return snap

    def invalidate(self) -> None:
        """显式失效快照（下次读取将触发 single-flight 扫描）。"""
        with self._lock:
            self._snapshot = None
            self._invalidations += 1

    def upsert_tasks(
        self, entries: Iterable[dict[str, Any]], *, epoch: int
    ) -> Optional[TaskListSnapshot]:
        """在热快照有效时增量更新/插入条目，不触发全量扫描，且保留原 TTL 截止时间。"""
        incoming = [dict(item) for item in entries if isinstance(item, dict)]
        if not incoming:
            return None
        with self._lock:
            snap = self._get_fresh_locked()
            if snap is None:
                self._snapshot = None
                return None
            by_key: dict[tuple[str, str], dict[str, Any]] = {
                (str(t.get("account_name") or ""), str(t.get("name") or "")): t
                for t in snap.tasks
            }
            for item in incoming:
                key = (str(item.get("account_name") or ""), str(item.get("name") or ""))
                by_key[key] = item
            merged = sorted(
                by_key.values(),
                key=lambda item: (
                    str(item.get("account_name") or ""),
                    str(item.get("name") or ""),
                ),
            )
            new_snap = TaskListSnapshot(
                tasks=merged,
                epoch=epoch,
                created_at=snap.created_at,
                expires_at=snap.expires_at,
                version=self._next_version_locked(),
            )
            self._snapshot = new_snap
            self._incremental_updates += 1
            return new_snap

    def remove_tasks(
        self, keys: Iterable[tuple[str, str]], *, epoch: int
    ) -> Optional[TaskListSnapshot]:
        """在热快照有效时增量移除条目（删空后仍为合法空快照），保留原 TTL 截止时间。"""
        remove_set = {(str(acc or ""), str(name or "")) for acc, name in keys}
        if not remove_set:
            return None
        with self._lock:
            snap = self._get_fresh_locked()
            if snap is None:
                self._snapshot = None
                return None
            remaining = [
                t
                for t in snap.tasks
                if (str(t.get("account_name") or ""), str(t.get("name") or ""))
                not in remove_set
            ]
            new_snap = TaskListSnapshot(
                tasks=remaining,
                epoch=epoch,
                created_at=snap.created_at,
                expires_at=snap.expires_at,
                version=self._next_version_locked(),
            )
            self._snapshot = new_snap
            self._incremental_updates += 1
            return new_snap

    def get_or_load(
        self,
        loader: Callable[[], Optional[list[dict[str, Any]]]],
        *,
        force_refresh: bool = False,
        current_epoch_fn: Optional[Callable[[], int]] = None,
    ) -> list[dict[str, Any]]:
        """获取任务列表，未命中/过期/强制刷新时经 single-flight 执行 `loader`。

        `loader` 负责调用 `scan_task_configs` + `accept_task_config_scan`（或自行 publish），
        成功返回任务列表（可为空列表），失败返回 None。
        """
        while True:
            cur_epoch = current_epoch_fn() if current_epoch_fn is not None else 0
            wait_flight: Optional[_InFlightScan] = None
            leader_flight: Optional[_InFlightScan] = None

            with self._lock:
                if not force_refresh:
                    snap = self._get_fresh_locked()
                    if snap is not None and snap.epoch == cur_epoch:
                        self._hits += 1
                        return list(snap.tasks)

                if self._inflight is not None:
                    # 若在途扫描基于最新 epoch（或非强制刷新），等待共享结果
                    wait_flight = self._inflight
                    self._singleflight_waits += 1
                else:
                    if not force_refresh:
                        if self._snapshot is not None:
                            self._expired_misses += 1
                        else:
                            self._misses += 1
                    else:
                        self._misses += 1
                    leader_flight = _InFlightScan(epoch=cur_epoch)
                    self._inflight = leader_flight
                    self._scans += 1

            if wait_flight is not None:
                wait_flight.event.wait()
                if wait_flight.error is not None:
                    raise wait_flight.error
                # 若等待到的扫描对应的 epoch 落后于当前写入 epoch，重新检查/发起新扫描
                latest_epoch = current_epoch_fn() if current_epoch_fn is not None else 0
                if wait_flight.completed and wait_flight.epoch >= latest_epoch:
                    return list(wait_flight.tasks or [])
                # 旧 epoch 扫描结果或失败扫描，如果只是非强制刷新且已有新快照，下一轮会直接命中
                force_refresh = False
                continue

            assert leader_flight is not None
            try:
                loaded = loader()
                if loaded is not None:
                    leader_flight.tasks = list(loaded)
                    leader_flight.completed = True
                    return list(loaded)
                leader_flight.tasks = []
                leader_flight.completed = True
                return []
            except BaseException as exc:
                leader_flight.error = exc
                raise
            finally:
                with self._lock:
                    if self._inflight is leader_flight:
                        self._inflight = None
                leader_flight.event.set()

    async def aget_or_load(
        self,
        loader: Callable[[], Optional[list[dict[str, Any]]]],
        *,
        force_refresh: bool = False,
        current_epoch_fn: Optional[Callable[[], int]] = None,
    ) -> list[dict[str, Any]]:
        """异步入口：热命中零线程切换直接返回，未命中/过期/强制刷新 off-loop 执行。"""
        if not force_refresh:
            cur_epoch = current_epoch_fn() if current_epoch_fn is not None else 0
            with self._lock:
                snap = self._get_fresh_locked()
                if snap is not None and snap.epoch == cur_epoch:
                    self._hits += 1
                    return list(snap.tasks)
        return await asyncio.to_thread(
            self.get_or_load,
            loader,
            force_refresh=force_refresh,
            current_epoch_fn=current_epoch_fn,
        )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            snap = self._get_fresh_locked()
            return {
                "hits": self._hits,
                "misses": self._misses,
                "expired_misses": self._expired_misses,
                "scans": self._scans,
                "singleflight_waits": self._singleflight_waits,
                "incremental_updates": self._incremental_updates,
                "invalidations": self._invalidations,
                "has_snapshot": snap is not None,
                "snapshot_size": len(snap.tasks) if snap is not None else 0,
                "epoch": snap.epoch if snap is not None else None,
                "version": self._version,
                "ttl": self._ttl,
            }
