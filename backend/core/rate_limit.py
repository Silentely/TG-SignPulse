from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import time
from collections import OrderedDict, deque
from pathlib import Path
from threading import Lock
from typing import Deque, Dict, Iterable, Tuple

from fastapi import HTTPException, Request, status

from backend.utils.atomic_io import write_json_atomic

logger = logging.getLogger("backend.rate_limit")

BucketKey = Tuple[str, str]

_DEFAULT_MAX_BUCKETS = 10_000
_MIN_MAX_BUCKETS = 100
_MAX_MAX_BUCKETS = 100_000
_MAX_PERSISTED_BLOCKS = 500
_MAX_PERSIST_FILE_BYTES = 1024 * 1024
_RATE_LIMIT_BLOCKS_FILENAME = ".rate_limit_blocks.json"


def _resolve_default_persist_path() -> Path:
    """与现有数据目录解析保持一致；失败时回退到可写基础目录。"""
    from backend.core.config import get_settings

    return get_settings().resolve_base_dir() / _RATE_LIMIT_BLOCKS_FILENAME


def _resolve_max_buckets() -> int:
    raw = os.getenv("RATE_LIMIT_MAX_BUCKETS", "").strip()
    if not raw:
        return _DEFAULT_MAX_BUCKETS
    try:
        val = int(raw)
        return max(_MIN_MAX_BUCKETS, min(val, _MAX_MAX_BUCKETS))
    except (ValueError, TypeError):
        return _DEFAULT_MAX_BUCKETS


class InMemoryRateLimiter:
    # 桶内条目超过该时长即视为过期可清理；远大于业务窗口（≤600s）与封锁（≤1800s）
    _STALE_BUCKET_AGE = 3600.0
    # 每 N 次 hit 触发一次全局清扫，摊薄 O(n) 成本
    _SWEEP_INTERVAL = 256

    def __init__(
        self,
        max_buckets: int | None = None,
        *,
        persist_path: Path | str | None = None,
    ) -> None:
        self._lock = Lock()
        self._attempts: Dict[BucketKey, Deque[float]] = {}
        self._blocked_until: Dict[BucketKey, float] = {}
        self._last_seen: OrderedDict[BucketKey, float] = OrderedDict()
        self._hits_since_sweep = 0
        self._max_buckets = (
            max_buckets if max_buckets is not None else _resolve_max_buckets()
        )
        self._persist_path_override = (
            Path(persist_path) if persist_path is not None else None
        )
        self._loaded_path: Path | None = None

    def _resolve_persist_path(self) -> Path:
        if self._persist_path_override is not None:
            return self._persist_path_override
        return _resolve_default_persist_path()

    def _ensure_loaded_locked(self, now_mono: float) -> None:
        """首次访问（或数据目录切换）时从磁盘恢复仍有效的封锁记录。"""
        try:
            path = self._resolve_persist_path()
        except Exception:
            return
        if self._loaded_path == path:
            return
        self._loaded_path = path
        try:
            if not path.exists() or path.stat().st_size > _MAX_PERSIST_FILE_BYTES:
                return
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        raw_blocks = data.get("blocks")
        if not isinstance(raw_blocks, list):
            return

        now_wall = time.time()
        restored = 0
        dirty = False
        for entry in raw_blocks:
            if not isinstance(entry, dict):
                dirty = True
                continue
            scope = entry.get("scope")
            key = entry.get("key")
            if (
                not isinstance(scope, str)
                or not isinstance(key, str)
                or not scope
                or not key
            ):
                dirty = True
                continue
            try:
                until_epoch = float(entry.get("until_epoch"))
            except (TypeError, ValueError):
                dirty = True
                continue
            if not math.isfinite(until_epoch):
                dirty = True
                continue
            remaining = until_epoch - now_wall
            if remaining <= 0:
                dirty = True
                continue
            if restored >= _MAX_PERSISTED_BLOCKS:
                dirty = True
                break
            bucket = (scope, key)
            until_mono = now_mono + remaining
            prev = self._blocked_until.get(bucket)
            if prev is None or until_mono > prev:
                self._blocked_until[bucket] = until_mono
            self._last_seen[bucket] = now_mono
            restored += 1
        if dirty:
            self._persist_blocks_locked(now_mono)

    def _persist_blocks_locked(self, now_mono: float) -> None:
        """原子持久化活动封锁（0600，最多 500 条）；无活动条目时删除文件。"""
        try:
            path = self._resolve_persist_path()
            now_wall = time.time()
            active = [
                (until_mono - now_mono, bucket)
                for bucket, until_mono in self._blocked_until.items()
                if until_mono > now_mono
            ]
            if not active:
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass
                return
            active.sort(key=lambda item: item[0], reverse=True)
            blocks = [
                {
                    "scope": bucket[0],
                    "key": bucket[1],
                    "until_epoch": math.floor((now_wall + remaining) * 100) / 100,
                }
                for remaining, bucket in active[:_MAX_PERSISTED_BLOCKS]
            ]
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json_atomic(path, {"blocks": blocks})
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            logger.debug("持久化限流封锁记录失败，已忽略", exc_info=True)

    def reset(self, scope: str, key: str) -> None:
        bucket = (scope, key)
        now = time.monotonic()
        with self._lock:
            self._ensure_loaded_locked(now)
            self._attempts.pop(bucket, None)
            removed_block = self._blocked_until.pop(bucket, None) is not None
            self._last_seen.pop(bucket, None)
            if removed_block:
                self._persist_blocks_locked(now)

    def discard_latest_attempt(self, scope: str, key: str) -> None:
        """撤销当前请求的计数，但保留此前失败次数与封锁状态。"""
        bucket = (scope, key)
        with self._lock:
            attempts = self._attempts.get(bucket)
            if not attempts:
                return
            attempts.pop()
            if not attempts:
                self._attempts.pop(bucket, None)

    def reset_all(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._attempts.clear()
            self._blocked_until.clear()
            self._last_seen.clear()
            self._hits_since_sweep = 0
            try:
                self._loaded_path = self._resolve_persist_path()
            except Exception:
                self._loaded_path = None
            if self._loaded_path is not None:
                self._persist_blocks_locked(now)

    def _sweep_expired(self, now: float) -> bool:
        """机会式清理过期桶，防止 (scope, key) 组合随请求数无限增长。"""
        stale = now - self._STALE_BUCKET_AGE
        for bucket, attempts in list(self._attempts.items()):
            if not attempts or attempts[-1] <= stale:
                self._attempts.pop(bucket, None)
        removed_block = False
        for bucket, blocked_until in list(self._blocked_until.items()):
            if blocked_until <= now:
                self._blocked_until.pop(bucket, None)
                removed_block = True
        for bucket in list(self._last_seen.keys()):
            if bucket not in self._attempts and bucket not in self._blocked_until:
                self._last_seen.pop(bucket, None)
        return removed_block

    def _prune_capacity(self, now: float, keep: BucketKey | None = None) -> bool:
        """当桶表达到或超出上限时执行两阶段 LRU 容量修剪。

        keep: 正在计数的当前桶，两阶段修剪中均予以保护，防止饱和态下新 key 计数被连带清零而绕过限流。
        返回是否有封锁记录被清理，供调用方同步落盘。
        """
        blocks_changed = self._sweep_expired(now)
        if len(self._last_seen) < self._max_buckets:
            return blocks_changed

        target_size = int(self._max_buckets * 0.9)
        # 第一阶段：优先淘汰未处于活跃封禁期的普通桶
        for bucket in list(self._last_seen.keys()):
            if len(self._last_seen) <= target_size:
                break
            if bucket == keep:
                continue
            if self._blocked_until.get(bucket, 0.0) > now:
                continue
            self._attempts.pop(bucket, None)
            if self._blocked_until.pop(bucket, None) is not None:
                blocks_changed = True
            self._last_seen.pop(bucket, None)

        # 第二阶段（保底兜底）：若普通桶淘汰完毕后依然达到或超出 max_buckets（说明全量或绝大多数桶均处于活跃封禁），
        # 强制按 LRU 淘汰最老封禁桶，确保进程内存严格有界在 max_buckets 以内
        if len(self._last_seen) >= self._max_buckets:
            for bucket in list(self._last_seen.keys()):
                if len(self._last_seen) <= target_size:
                    break
                if bucket == keep:
                    continue
                self._attempts.pop(bucket, None)
                if self._blocked_until.pop(bucket, None) is not None:
                    blocks_changed = True
                self._last_seen.pop(bucket, None)
        return blocks_changed

    def hit(
        self,
        *,
        scope: str,
        key: str,
        max_attempts: int,
        window_seconds: int,
        block_seconds: int,
        detail: str,
    ) -> None:
        bucket = (scope, key)
        now = time.monotonic()

        with self._lock:
            self._ensure_loaded_locked(now)
            persist_needed = False
            self._hits_since_sweep += 1
            if self._hits_since_sweep >= self._SWEEP_INTERVAL:
                self._hits_since_sweep = 0
                if self._sweep_expired(now):
                    persist_needed = True

            if len(self._last_seen) >= self._max_buckets:
                if self._prune_capacity(now, keep=bucket):
                    persist_needed = True

            self._last_seen[bucket] = now
            self._last_seen.move_to_end(bucket)

            blocked_until = self._blocked_until.get(bucket, 0.0)
            if blocked_until and blocked_until <= now:
                self._blocked_until.pop(bucket, None)
                blocked_until = 0.0
                persist_needed = True
            if blocked_until > now:
                if persist_needed:
                    self._persist_blocks_locked(now)
                retry_after = max(int(math.ceil(blocked_until - now)), 1)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=detail,
                    headers={"Retry-After": str(retry_after)},
                )

            attempts = self._attempts.setdefault(bucket, deque())
            cutoff = now - max(window_seconds, 1)
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()

            attempts.append(now)
            if len(attempts) > max(max_attempts, 1) + 2:
                attempts.popleft()
            if len(attempts) <= max(max_attempts, 1):
                if persist_needed:
                    self._persist_blocks_locked(now)
                return

            retry_after = max(int(block_seconds), 1)
            self._blocked_until[bucket] = now + retry_after
            attempts.clear()
            self._persist_blocks_locked(now)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )


def is_trusted_proxy(client_host: str, trusted_list: Iterable[str]) -> bool:
    """判断 client_host 是否属于受信任的反向代理 IP 或网段。"""
    if not client_host or not isinstance(client_host, str):
        return False
    try:
        client_ip = ipaddress.ip_address(client_host.strip())
        # 归一化 IPv4-mapped IPv6 地址 (例如 ::ffff:127.0.0.1 -> 127.0.0.1)
        if isinstance(client_ip, ipaddress.IPv6Address) and client_ip.ipv4_mapped:
            client_ip = client_ip.ipv4_mapped
    except ValueError:
        return False

    for trusted in trusted_list:
        trusted = str(trusted).strip()
        if not trusted:
            continue
        if trusted in ("*", "all"):
            return True
        try:
            if "/" in trusted:
                net = ipaddress.ip_network(trusted, strict=False)
                if client_ip in net:
                    return True
            else:
                target_ip = ipaddress.ip_address(trusted)
                if (
                    isinstance(target_ip, ipaddress.IPv6Address)
                    and target_ip.ipv4_mapped
                ):
                    target_ip = target_ip.ipv4_mapped
                if client_ip == target_ip:
                    return True
        except ValueError:
            continue
    return False


def get_client_identifier(request: Request) -> str:
    """
    提取安全的客户端标识 IP。
    仅当直连对端处于受信任代理列表时，才解析转发标头；
    采用从右向左逐级回溯跳过可信代理的策略，防止攻击者通过伪造 X-Forwarded-For 最左端 IP 绕过限流。
    """
    raw_host = getattr(getattr(request, "client", None), "host", None)
    client_host = raw_host.strip() if isinstance(raw_host, str) else ""

    trusted: list[str] = ["127.0.0.1", "::1"]
    try:
        from backend.core.config import get_settings

        trusted = get_settings().trusted_proxies
    except Exception:
        pass

    # 若对端为空（如单元测试未伪造 client）或直连对端为可信反向代理，才解析转发头
    if not client_host or is_trusted_proxy(client_host, trusted):
        headers = getattr(request, "headers", {})
        forwarded_for = (
            headers.get("x-forwarded-for", "") if hasattr(headers, "get") else ""
        )
        if isinstance(forwarded_for, str) and forwarded_for.strip():
            hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
            if not client_host:
                # 针对缺少直连客户端信息的测试 Mock 请求，取首跳并截断
                return hops[0][:64]

            # 真实代理场景：从右至左跳过所有受信任的反向代理，取首个不可信的外部客户端 IP
            for hop in reversed(hops):
                if not is_trusted_proxy(hop, trusted):
                    return hop[:64]
            # 若所有跳数都在受信任网段内，回退取最左跳
            if hops:
                return hops[0][:64]

        real_ip = headers.get("x-real-ip", "") if hasattr(headers, "get") else ""
        if isinstance(real_ip, str) and real_ip.strip():
            return real_ip.strip()[:64]

    if client_host:
        return client_host[:64]
    return "unknown"


def compose_rate_limit_key(request: Request, *parts: str) -> str:
    normalized_parts = [
        str(part).strip().lower()[:128]
        for part in parts
        if part is not None and str(part).strip()
    ]
    return "|".join([get_client_identifier(request), *normalized_parts])


_rate_limiter: InMemoryRateLimiter | None = None


def get_rate_limiter() -> InMemoryRateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        _rate_limiter = InMemoryRateLimiter()
    return _rate_limiter
