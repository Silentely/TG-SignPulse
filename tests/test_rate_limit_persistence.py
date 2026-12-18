from __future__ import annotations

import json
import stat
import time

import pytest
from fastapi import HTTPException

from backend.core.rate_limit import InMemoryRateLimiter


def _trigger_block(limiter: InMemoryRateLimiter, key: str = "1.2.3.4|alice"):
    limiter.hit(
        scope="auth.login",
        key=key,
        max_attempts=1,
        window_seconds=60,
        block_seconds=300,
        detail="too many",
    )
    with pytest.raises(HTTPException) as exc:
        limiter.hit(
            scope="auth.login",
            key=key,
            max_attempts=1,
            window_seconds=60,
            block_seconds=300,
            detail="too many",
        )
    assert exc.value.status_code == 429


def test_active_block_persists_with_0600_and_restores_in_new_instance(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    limiter1 = InMemoryRateLimiter(persist_path=path)
    _trigger_block(limiter1)

    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["blocks"]) == 1
    entry = payload["blocks"][0]
    assert entry["scope"] == "auth.login"
    assert entry["key"] == "1.2.3.4|alice"
    assert entry["until_epoch"] > time.time()

    limiter2 = InMemoryRateLimiter(persist_path=path)
    with pytest.raises(HTTPException) as exc:
        limiter2.hit(
            scope="auth.login",
            key="1.2.3.4|alice",
            max_attempts=1,
            window_seconds=60,
            block_seconds=300,
            detail="too many",
        )
    assert exc.value.status_code == 429
    retry_after = int(exc.value.headers["Retry-After"])
    assert 1 <= retry_after <= 300


def test_expired_persisted_block_is_dropped_and_file_removed(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    path.write_text(
        json.dumps(
            {
                "blocks": [
                    {
                        "scope": "auth.login",
                        "key": "1.2.3.4|expired",
                        "until_epoch": time.time() - 10,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    limiter = InMemoryRateLimiter(persist_path=path)
    limiter.hit(
        scope="auth.login",
        key="1.2.3.4|expired",
        max_attempts=2,
        window_seconds=60,
        block_seconds=300,
        detail="too many",
    )
    assert not path.exists()
    assert ("auth.login", "1.2.3.4|expired") not in limiter._blocked_until


def test_in_memory_expired_block_is_pruned_and_persisted(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    limiter = InMemoryRateLimiter(persist_path=path)
    bucket = ("auth.login", "1.2.3.4|old")
    limiter._blocked_until[bucket] = time.monotonic() - 1
    limiter._loaded_path = path
    limiter._persist_blocks_locked(time.monotonic())
    assert not path.exists()

    limiter._blocked_until[bucket] = time.monotonic() - 1
    limiter._blocked_until[("auth.login", "active")] = time.monotonic() + 300
    limiter._persist_blocks_locked(time.monotonic())
    assert path.exists()

    limiter.hit(
        scope="auth.login",
        key="1.2.3.4|old",
        max_attempts=2,
        window_seconds=60,
        block_seconds=300,
        detail="too many",
    )
    assert bucket not in limiter._blocked_until
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["key"] for entry in payload["blocks"]] == ["active"]


def test_reset_and_reset_all_sync_disk(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    limiter = InMemoryRateLimiter(persist_path=path)
    _trigger_block(limiter, key="key-a")
    _trigger_block(limiter, key="key-b")
    assert len(json.loads(path.read_text(encoding="utf-8"))["blocks"]) == 2

    limiter.reset("auth.login", "key-a")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["key"] for entry in payload["blocks"]] == ["key-b"]

    limiter.reset_all()
    assert not path.exists()
    assert limiter._blocked_until == {}

    # 解除封锁在尚未加载新进程时也应从磁盘移除
    limiter2 = InMemoryRateLimiter(persist_path=path)
    _trigger_block(limiter2, key="key-c")
    limiter3 = InMemoryRateLimiter(persist_path=path)
    limiter3.reset("auth.login", "key-c")
    assert not path.exists()
    limiter4 = InMemoryRateLimiter(persist_path=path)
    limiter4.hit(
        scope="auth.login",
        key="key-c",
        max_attempts=1,
        window_seconds=60,
        block_seconds=300,
        detail="too many",
    )


def test_corrupt_persisted_file_is_tolerated(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    path.write_text("{not-json", encoding="utf-8")

    limiter = InMemoryRateLimiter(persist_path=path)
    limiter.hit(
        scope="auth.login",
        key="ok",
        max_attempts=1,
        window_seconds=60,
        block_seconds=60,
        detail="too many",
    )
    _trigger_block(limiter, key="blocked")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["blocks"][0]["key"] == "blocked"

    # 结构异常（非 dict / blocks 非 list / 非有限时间戳）也静默降级
    for content in (
        "[]",
        '{"blocks": "no"}',
        '{"blocks": [{"scope": "s"}]}',
        '{"blocks": [{"scope": "s", "key": "k", "until_epoch": Infinity}]}',
        '{"blocks": [{"scope": "s", "key": "k", "until_epoch": NaN}]}',
    ):
        path.write_text(content, encoding="utf-8")
        fresh = InMemoryRateLimiter(persist_path=path)
        fresh.hit(
            scope="auth.login",
            key="fresh",
            max_attempts=1,
            window_seconds=60,
            block_seconds=60,
            detail="too many",
        )


def test_persist_io_errors_do_not_break_rate_limiting(tmp_path):
    # 将目录本身作为持久化路径，读取与写入都会失败但限流仍照常工作
    limiter = InMemoryRateLimiter(persist_path=tmp_path)
    limiter.hit(
        scope="auth.login",
        key="io",
        max_attempts=1,
        window_seconds=60,
        block_seconds=60,
        detail="too many",
    )
    with pytest.raises(HTTPException) as exc:
        limiter.hit(
            scope="auth.login",
            key="io",
            max_attempts=1,
            window_seconds=60,
            block_seconds=60,
            detail="too many",
        )
    assert exc.value.status_code == 429
    limiter.reset_all()


def test_persist_caps_active_blocks_at_500(tmp_path):
    path = tmp_path / ".rate_limit_blocks.json"
    limiter = InMemoryRateLimiter(persist_path=path, max_buckets=1000)
    now = time.monotonic()
    limiter._loaded_path = path
    for index in range(520):
        limiter._blocked_until[("auth.login", f"key-{index}")] = now + 300 + index
    limiter._persist_blocks_locked(now)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert len(payload["blocks"]) == 500

    restored = InMemoryRateLimiter(persist_path=path, max_buckets=1000)
    restored._ensure_loaded_locked(time.monotonic())
    assert len(restored._blocked_until) == 500


def test_default_persist_path_uses_data_dir(isolated_env):
    path = isolated_env / ".rate_limit_blocks.json"
    limiter = InMemoryRateLimiter()
    _trigger_block(limiter)
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    limiter.reset_all()
    assert not path.exists()
