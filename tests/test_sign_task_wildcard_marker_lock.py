"""通配副本剥离标记的加锁回归测试。

删除通配任务后，存活兄弟配置要把 ``account_names`` 里的 ``"*"`` 剥离，
否则下次通配扩展会让已删除副本复活。原实现先在锁外读取 config、判断是
否含 ``"*"``，再在锁内用这份可能过期的快照写回：并发保存任务（例如改
调度）会被旧快照覆盖，表现为保存后的配置莫名回退。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from backend.services.sign_task_crud import SignTaskCrudMixin
from backend.utils.atomic_io import path_write_lock


class _DummyService(SignTaskCrudMixin):
    def __init__(self, signs_dir: Path):
        self.signs_dir = signs_dir


def _write_config(path: Path, account_names: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "account_name": path.parent.parent.name,
                "account_names": account_names,
                "sign_at": "08:00",
                "chats": [],
            }
        ),
        encoding="utf-8",
    )


def test_strip_wildcard_marker_updates_surviving_config(tmp_path: Path):
    service = _DummyService(tmp_path / "signs")
    config_file = service.signs_dir / "accB" / "t" / "config.json"
    _write_config(config_file, ["*", "accB"])

    service._strip_wildcard_marker("t", keep_accounts={"accA"})

    stored = json.loads(config_file.read_text(encoding="utf-8"))
    assert stored["account_names"] == ["accB"]


def test_strip_wildcard_marker_reads_under_lock(tmp_path: Path, monkeypatch):
    service = _DummyService(tmp_path / "signs")
    config_file = service.signs_dir / "accB" / "t" / "config.json"
    _write_config(config_file, ["*", "accB"])

    import backend.services.sign_task_crud as crud_module
    from backend.utils import atomic_io

    probe: dict[str, bool] = {}
    real_read = atomic_io.read_json_safe

    def spy(path, default=None):
        data = real_read(path, default=default)
        if Path(path).resolve() == config_file.resolve():

            def check_held():
                lock = path_write_lock(path)
                acquired = lock.acquire(timeout=0.2)
                probe["held_after_read"] = not acquired
                if acquired:
                    lock.release()

            t = threading.Thread(target=check_held)
            t.start()
            t.join(timeout=5)
        return data

    monkeypatch.setattr(crud_module, "read_json_safe", spy)

    service._strip_wildcard_marker("t", keep_accounts={"accA"})

    assert probe.get("held_after_read") is True, (
        "读取在锁外完成：并发保存的新配置可能被旧快照覆盖"
    )
