"""签到历史写入与幂等诊断计数模块（线程安全、只暴露聚合计数）。"""

from __future__ import annotations

import threading
from typing import Dict


class SignTaskHistoryDiagnostics:
    """线程安全的签到历史写入诊断计数器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._index_write_failures = 0
        self._mirror_write_failures = 0
        self._last_run_write_failures = 0
        self._missing_run_id_writes = 0
        self._duplicate_run_skips = 0

    def record_index_write_failure(self) -> None:
        with self._lock:
            self._index_write_failures += 1

    def record_mirror_write_failure(self) -> None:
        with self._lock:
            self._mirror_write_failures += 1

    def record_last_run_write_failure(self) -> None:
        with self._lock:
            self._last_run_write_failures += 1

    def record_missing_run_id_write(self) -> None:
        with self._lock:
            self._missing_run_id_writes += 1

    def record_duplicate_run_skip(self) -> None:
        with self._lock:
            self._duplicate_run_skips += 1

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {
                "index_write_failures": self._index_write_failures,
                "mirror_write_failures": self._mirror_write_failures,
                "last_run_write_failures": self._last_run_write_failures,
                "missing_run_id_writes": self._missing_run_id_writes,
                "duplicate_run_skips": self._duplicate_run_skips,
            }

    def reset(self) -> None:
        with self._lock:
            self._index_write_failures = 0
            self._mirror_write_failures = 0
            self._last_run_write_failures = 0
            self._missing_run_id_writes = 0
            self._duplicate_run_skips = 0


_diagnostics = SignTaskHistoryDiagnostics()


def get_history_diagnostics() -> SignTaskHistoryDiagnostics:
    return _diagnostics


def record_index_write_failure() -> None:
    _diagnostics.record_index_write_failure()


def record_mirror_write_failure() -> None:
    _diagnostics.record_mirror_write_failure()


def record_last_run_write_failure() -> None:
    _diagnostics.record_last_run_write_failure()


def record_missing_run_id_write() -> None:
    _diagnostics.record_missing_run_id_write()


def record_duplicate_run_skip() -> None:
    _diagnostics.record_duplicate_run_skip()


def history_diagnostics_snapshot() -> Dict[str, int]:
    return _diagnostics.snapshot()


def reset_history_diagnostics() -> None:
    _diagnostics.reset()
