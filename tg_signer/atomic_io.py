from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import tempfile
import threading
import weakref
from pathlib import Path
from typing import Any

_logger = logging.getLogger("tg_signer.atomic_io")

SQLITE_AUX_SUFFIXES = ("-wal", "-shm", "-journal")


def ensure_private_dir(path: Any, mode: int = 0o700) -> Path:
    """创建目录并将权限收敛为仅属主可访问（默认 0o700，POSIX 下跳过符号链接）。"""
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and not target.is_symlink():
        with contextlib.suppress(OSError):
            if stat.S_IMODE(target.stat().st_mode) != mode:
                os.chmod(target, mode)
    return target


def ensure_private_file(path: Any, mode: int = 0o600) -> bool:
    """将既有普通文件权限收敛为仅属主可读写（默认 0o600）；发生变更返回 True。"""
    target = Path(path)
    if os.name != "posix" or not target.exists() or target.is_symlink():
        return False
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode):
            return False
        if stat.S_IMODE(st.st_mode) != mode:
            os.chmod(target, mode)
            return True
    except OSError:
        return False
    return False


def ensure_sqlite_permissions(db_path: Any, mode: int = 0o600) -> int:
    """收敛 SQLite 主库及 -wal/-shm/-journal 辅助文件权限为 mode，返回变更数量。"""
    raw = str(db_path)
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return 0
    base = Path(raw)
    changed = 0
    if ensure_private_file(base, mode):
        changed += 1
    for suffix in SQLITE_AUX_SUFFIXES:
        if ensure_private_file(Path(raw + suffix), mode):
            changed += 1
    return changed


# 按路径的写锁注册表：保护「读-改-写」序列的原子性。
# 仅靠单次原子 rename 只能保证不写坏文件，但两个线程各自 read→mutate→write
# 时后写者会覆盖先写者的字段（丢失更新）；调用方用 path_write_lock 包住整个
# 读-改-写序列即可串行化。


class _PathRLock:
    """支持弱引用的进程内可重入锁封装。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self._lock.__enter__()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return self._lock.__exit__(exc_type, exc_val, exc_tb)


_path_locks: weakref.WeakValueDictionary[str, _PathRLock] = (
    weakref.WeakValueDictionary()
)
_path_locks_guard = threading.Lock()


def path_write_lock(path: Any) -> _PathRLock:
    """返回指定路径的进程内写锁（同一路径全局互斥，线程安全）。

    用于包住「读配置 → 改字段 → 写回」的完整序列，防止进程内并发更新丢失。
    基于 WeakValueDictionary 管理生命周期：仅当存在外部活跃引用或上下文持有锁时驻留，
    无持有方时自动由 GC 回收，天然杜绝海量动态路径导致内存泄露，同时保证并发互斥绝对安全。
    """
    key = str(Path(path).resolve())
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = _PathRLock()
            _path_locks[key] = lock
        return lock


@contextlib.contextmanager
def _atomic_temp_file(path: Any, mode: str, encoding: str | None = None):
    """原子写入临时文件上下文：写入 + fsync + 权限收敛(0600) + rename，异常时清理临时文件。

    内部除全局 _lock 外还会取该路径的 path_write_lock，使调用方在锁内完成的
    读-改-写不会被其他线程的写入插队。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path_write_lock(path):
        actual_tmp = None
        replaced = False
        try:
            kwargs: dict[str, Any] = {
                "mode": mode,
                "dir": str(path.parent),
                "prefix": f".{path.name}.tmp-",
                "delete": False,
            }
            if encoding is not None:
                kwargs["encoding"] = encoding
            with tempfile.NamedTemporaryFile(**kwargs) as tmp:
                actual_tmp = Path(tmp.name)
                yield tmp
                tmp.flush()
                os.fsync(tmp.fileno())
            with contextlib.suppress(OSError):
                actual_tmp.chmod(0o600)
            os.replace(actual_tmp, path)
            replaced = True
        finally:
            if not replaced:
                with contextlib.suppress(OSError):
                    if actual_tmp is not None and actual_tmp.exists():
                        actual_tmp.unlink()


def write_json_atomic(path: Any, data: Any) -> None:
    """原子写入 JSON：临时文件 + 权限收敛(0600) + fsync + rename，崩溃不留下半截文件。"""
    with _atomic_temp_file(path, "w", encoding="utf-8") as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)


def write_text_atomic(path: Any, text: str, encoding: str = "utf-8") -> None:
    """原子写入纯文本：临时文件 + 权限收敛(0600) + fsync + rename，崩溃不留下半截文件。"""
    with _atomic_temp_file(path, "w", encoding=encoding) as tmp:
        tmp.write(text)


def write_bytes_atomic(path: Any, data: bytes) -> None:
    """原子写入二进制数据：临时文件 + 权限收敛(0600) + fsync + rename，崩溃不留下半截文件。"""
    with _atomic_temp_file(path, "wb") as tmp:
        tmp.write(data)


def read_json_safe(path: Any, default: Any = None) -> Any:
    """读取 JSON 文件；文件缺失或内容损坏时返回 default。

    在路径锁保护下安全检查与读取，消除进程内协作线程间的读写竞争与撕裂状态。
    """
    path = Path(path)
    try:
        with path_write_lock(path):
            if not path.exists():
                return default
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except (
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        _logger.warning("读取 %s 失败，回退为默认值: %s", path, exc)
        return default


def read_text_safe(path: Any, default: str = "", encoding: str = "utf-8") -> str:
    """读取文本文件；文件缺失或发生 I/O 错误时返回 default（线程安全）。"""
    path = Path(path)
    try:
        with path_write_lock(path):
            if not path.exists():
                return default
            with open(path, "r", encoding=encoding) as f:
                return f.read()
    except (OSError, UnicodeDecodeError) as exc:
        _logger.warning("读取文本 %s 失败，回退为默认值: %s", path, exc)
        return default
