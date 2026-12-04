"""历史索引的并发写保护回归测试。

历史索引是「追加写 + 超阈值整体重写」两种写法的组合。重写走
read → write_text_atomic(os.replace)，若追加不持有同一把路径锁，重写读取之后、
替换之前落地的追加行会写进被替换的旧 inode，从索引中永久消失（详情文件仍在，
但 Dashboard/SSE/最近日志会缺记录，且索引已存在时不会自动重建）。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from backend.services.sign_task_history_index import (
    append_index_entry,
    build_index_entry,
    clear_memory_cache,
    index_file_path,
    rebuild_index_from_history_files,
    remove_index_entries_matching,
)
from backend.utils.atomic_io import path_write_lock


def setup_function() -> None:
    clear_memory_cache()


def _entry(index: int, *, account: str = "acc1", task: str = "daily") -> dict:
    return build_index_entry(
        time=f"2026-01-01T00:00:{index:02d}",
        account_name=account,
        task_name=task,
        success=True,
        message="ok",
    )


def _times_in_file(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [
        json.loads(line)["time"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_append_blocks_while_index_lock_held(tmp_path: Path):
    path = index_file_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")

    lock = path_write_lock(path)
    held = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def holder():
        with lock:
            held.set()
            release.wait(timeout=10)

    def writer():
        held.wait(timeout=10)
        append_index_entry(tmp_path, _entry(1))
        finished.set()

    t_hold = threading.Thread(target=holder)
    t_write = threading.Thread(target=writer)
    t_hold.start()
    t_write.start()
    held.wait(timeout=10)

    assert finished.wait(timeout=0.5) is False, "追加未受索引路径锁保护"
    release.set()
    t_hold.join(timeout=10)
    t_write.join(timeout=10)
    assert not t_hold.is_alive() and not t_write.is_alive()
    assert "2026-01-01T00:00:01" in _times_in_file(path)


def test_remove_blocks_while_index_lock_held(tmp_path: Path):
    append_index_entry(tmp_path, _entry(1))
    append_index_entry(tmp_path, _entry(2, task="other"))
    path = index_file_path(tmp_path)

    lock = path_write_lock(path)
    held = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def holder():
        with lock:
            held.set()
            release.wait(timeout=10)

    def remover():
        held.wait(timeout=10)
        remove_index_entries_matching(tmp_path, task_name="other")
        finished.set()

    t_hold = threading.Thread(target=holder)
    t_remove = threading.Thread(target=remover)
    t_hold.start()
    t_remove.start()
    held.wait(timeout=10)

    assert finished.wait(timeout=0.5) is False, "删除未受索引路径锁保护"
    release.set()
    t_hold.join(timeout=10)
    t_remove.join(timeout=10)
    assert not t_hold.is_alive() and not t_remove.is_alive()
    assert "2026-01-01T00:00:02" not in _times_in_file(path)


def test_trim_does_not_drop_concurrent_append(tmp_path: Path, monkeypatch):
    """截断重写与并发追加交错时，追加行不能被 os.replace 覆盖丢失。"""
    import backend.services.sign_task_history_index as index_module

    # 先写入足够大的索引，触发 5 行阈值下的截断路径
    for i in range(30):
        append_index_entry(
            tmp_path,
            build_index_entry(
                time=f"2026-01-01T00:00:{i:02d}",
                account_name="seed",
                task_name="seed",
                success=True,
                message="x" * 250,
            ),
        )

    trim_ready = threading.Event()
    appender_done = threading.Event()
    original = index_module.write_text_atomic
    calls = {"n": 0}

    def slow_write(path, content):
        calls["n"] += 1
        if calls["n"] == 1:
            # 停在「已读全文、尚未替换」的窗口，等并发追加落地
            trim_ready.set()
            appender_done.wait(timeout=0.3)
        return original(path, content)

    monkeypatch.setattr(index_module, "write_text_atomic", slow_write)

    a = _entry(40, account="trimmed")
    b = _entry(41, account="appended")

    def trimmer():
        append_index_entry(tmp_path, a, max_lines=5)

    def appender():
        trim_ready.wait(timeout=10)
        append_index_entry(tmp_path, b, max_lines=5)
        appender_done.set()

    t_trim = threading.Thread(target=trimmer)
    t_append = threading.Thread(target=appender)
    t_trim.start()
    t_append.start()
    t_trim.join(timeout=10)
    t_append.join(timeout=10)
    assert not t_trim.is_alive() and not t_append.is_alive()

    times = _times_in_file(index_file_path(tmp_path))
    assert b["time"] in times, "并发追加的索引行被截断重写覆盖"


def test_rebuild_blocks_while_index_lock_held(tmp_path: Path):
    path = index_file_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")

    lock = path_write_lock(path)
    held = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def holder():
        with lock:
            held.set()
            release.wait(timeout=10)

    def rebuilder():
        held.wait(timeout=10)
        rebuild_index_from_history_files(tmp_path)
        finished.set()

    t_hold = threading.Thread(target=holder)
    t_rebuild = threading.Thread(target=rebuilder)
    t_hold.start()
    t_rebuild.start()
    held.wait(timeout=10)

    assert finished.wait(timeout=0.5) is False, "索引重建未受索引路径锁保护"
    release.set()
    t_hold.join(timeout=10)
    t_rebuild.join(timeout=10)
    assert not t_hold.is_alive() and not t_rebuild.is_alive()
