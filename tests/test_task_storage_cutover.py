from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend.infrastructure.persistence import bridge
from backend.infrastructure.persistence.migration import StorageMigrationOrchestrator
from backend.infrastructure.persistence.uow import UnitOfWork
from backend.scheduler import _compute_range_task_compensation
from backend.services import sign_tasks
from backend.services.persistence_diagnostics import PersistenceDiagnostics
from backend.services.sign_task_backend import BackendUserSigner
from backend.services.sign_task_runner import (
    _runner_instantiate_signer,
    _runner_load_config,
)
from backend.utils.atomic_io import write_json_atomic


@pytest.fixture
def task_storage(memory_session_local, monkeypatch):
    service = sign_tasks.SignTaskService()
    mirror = bridge.PersistenceBridge(
        session_factory_provider=lambda: memory_session_local
    )
    monkeypatch.setattr(bridge, "_DEFAULT_BRIDGE", mirror)
    monkeypatch.setattr(sign_tasks, "_sign_task_service", service)
    orch = StorageMigrationOrchestrator(
        service.signs_dir, session_factory_provider=lambda: memory_session_local
    )
    path = service.signs_dir / "acc" / "task" / "config.json"
    config = {
        "version": 3,
        "account_name": "acc",
        "execution_mode": "range",
        "range_start": "08:00",
        "range_end": "09:30",
        "sign_at": "08:00",
        "random_seconds": 0,
        "chats": [{"chat_id": 100, "sign_text": "hello"}],
        "last_run": {"time": "2026-12-08T08:01:00+00:00", "success": True},
    }
    write_json_atomic(path, config)
    assert mirror.sync_task_config("acc", "task", config, source_path=path)
    return service, orch, mirror, path, config


@pytest.mark.asyncio
async def test_cutover_reads_orm_for_list_detail_runner_and_scheduler(
    task_storage, monkeypatch
):
    service, orch, _, path, config = task_storage
    original_list = service.list_tasks()
    original_task = service.get_task("task", "acc")
    original_scan = service.scan_one_task_config("task", "acc")
    assert original_scan is not None and original_scan.matches_disk()
    assert orch.cutover("verified", apply=True)["ok"]
    assert not original_scan.matches_disk()

    real_read = sign_tasks.read_json_safe
    config_reads = []

    def record_config_read(file, default=None):
        if file == path:
            config_reads.append(file)
        return real_read(file, default)

    monkeypatch.setattr(sign_tasks, "read_json_safe", record_config_read)
    assert service.list_tasks() == original_list
    assert await service.alist_tasks(force_refresh=True) == original_list
    assert service.get_task("task", "acc") == original_task
    scan = service.scan_one_task_config("task", "acc")
    assert scan.tasks == original_scan.tasks and scan.matches_disk()
    scheduler_config = {**original_task, "last_run": None}
    tz = ZoneInfo("UTC")
    assert (
        _compute_range_task_compensation(
            scheduler_config, tz=tz, now=datetime(2026, 12, 8, 8, 30, tzinfo=tz)
        )
        is None
    )

    signer = BackendUserSigner.__new__(BackendUserSigner)
    state = {
        "svc": service,
        "account_name": "acc",
        "task_name": "task",
        "BackendUserSigner": lambda **_: signer,
        "proxy_dict": None,
        "session_string": None,
        "session_dir": "",
        "use_in_memory": True,
        "api_id": 1,
        "api_hash": "test",
    }
    await _runner_load_config(state)
    await _runner_instantiate_signer(state)
    assert signer.raw_task_config == config

    def unexpected_config_file(_):
        pytest.fail("有效快照不应访问磁盘配置")

    monkeypatch.setattr(
        BackendUserSigner, "config_file", property(unexpected_config_file)
    )
    assert signer.load_config().chats[0].chat_id == 100
    assert config_reads == []

    orch.revert()
    assert not scan.matches_disk()
    assert service.list_tasks() == original_list
    assert config_reads == [path]
    assert path.is_file()


@pytest.mark.parametrize("failure", ["unavailable", "missing", "malformed", "stale"])
def test_cutover_orm_read_degrades_to_json(
    task_storage, memory_session_local, monkeypatch, caplog, failure
):
    service, orch, mirror, path, config = task_storage
    assert orch.cutover("verified", apply=True)["ok"]

    if failure == "unavailable":

        def unavailable(*_):
            raise RuntimeError("sensitive-database-error")

        monkeypatch.setattr(mirror, "read_task_config_rows", unavailable)
    elif failure == "stale":
        config["sign_at"] = "09:00"
        write_json_atomic(path, config)
    else:
        with UnitOfWork(memory_session_local) as uow:
            if failure == "missing":
                uow.tasks.delete_by_key("acc", "task")
            else:
                row = uow.tasks.get_by_key("acc", "task")
                uow.tasks.cas_update(row.id, row.revision, config_json="[]")
            uow.commit()

    assert service.get_task("task", "acc")["sign_at"] == config["sign_at"]
    assert service.list_tasks(force_refresh=True)[0]["sign_at"] == config["sign_at"]
    records = [
        record.message for record in caplog.records if "ORM 读取降级" in record.message
    ]
    assert len(records) == 2
    assert all("累计" in message for message in records)
    assert "sensitive-database-error" not in caplog.text
    assert service.get_task_storage_mode() == "orm"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_mirror",
    ["{}", '{"sign_at":"08:00"}', '{"sign_at":"08:00","chats":[{}]}'],
)
async def test_invalid_orm_config_falls_back_on_all_read_paths(
    task_storage, memory_session_local, monkeypatch, caplog, invalid_mirror
):
    service, orch, _, _, config = task_storage
    diagnostics = PersistenceDiagnostics()
    monkeypatch.setattr(sign_tasks, "get_persistence_diagnostics", lambda: diagnostics)
    assert orch.cutover("verified", apply=True)["ok"]
    with UnitOfWork(memory_session_local) as uow:
        row = uow.tasks.get_by_key("acc", "task")
        assert uow.tasks.cas_update(row.id, row.revision, config_json=invalid_mirror)
        uow.commit()

    listed = service.list_tasks(force_refresh=True)[0]
    assert "镜像配置无效，累计 1 次" in caplog.text
    detail = service.get_task("task", "acc")
    scan = service.scan_one_task_config("task", "acc")
    state = {"svc": service, "account_name": "acc", "task_name": "task"}
    await _runner_load_config(state)
    assert state["raw_task_cfg"] == config

    for result in (listed, detail, scan.tasks[0], state["task_cfg"]):
        assert result["sign_at"] == config["sign_at"]
        assert result["chats"][0]["chat_id"] == 100

    records = [
        record
        for record in caplog.records
        if record.levelname == "WARNING" and "镜像配置无效" in record.message
    ]
    assert len(records) == 4
    assert [record.args[1] for record in records] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_runner_rejects_invalid_orm_and_unreadable_json(
    task_storage, memory_session_local, caplog
):
    service, orch, _, path, _ = task_storage
    assert orch.cutover("verified", apply=True)["ok"]
    path.write_text("{", encoding="utf-8")
    with UnitOfWork(memory_session_local) as uow:
        row = uow.tasks.get_by_key("acc", "task")
        assert uow.tasks.cas_update(
            row.id,
            row.revision,
            config_json="{}",
            updated_at=datetime.now(ZoneInfo("UTC")),
        )
        uow.commit()

    state = {"svc": service, "account_name": "acc", "task_name": "task"}
    with pytest.raises(
        ValueError, match="Task task does not exist or cannot be loaded"
    ):
        await _runner_load_config(state)
    assert "镜像配置无效" in caplog.text


def test_cutover_excludes_orphan_mirrors_and_preserves_legacy_layout(task_storage):
    service, orch, _, path, _ = task_storage
    write_json_atomic(
        service.signs_dir / "legacy" / "config.json",
        {"account_name": "acc", "sign_at": "10:00"},
    )
    assert orch.cutover("verified", apply=True)["ok"]
    path.unlink()
    assert service.get_task("task", "acc") is None
    assert service.scan_one_task_config("task", "acc") is None
    assert [task["name"] for task in service.list_tasks()] == ["legacy"]


def test_cutover_last_run_write_is_visible_in_both_stores(task_storage, monkeypatch):
    service, orch, _, path, _ = task_storage
    assert orch.cutover("verified", apply=True)["ok"]
    last_run = {"time": "2026-12-09T08:01:00+00:00", "success": True}
    service._persist_task_last_run_metadata("task", "acc", last_run)

    real_read = sign_tasks.read_json_safe
    config_reads = []

    def record_config_read(file, default=None):
        if file == path:
            config_reads.append(file)
        return real_read(file, default)

    monkeypatch.setattr(sign_tasks, "read_json_safe", record_config_read)
    assert service.get_task("task", "acc")["last_run"] == last_run
    assert config_reads == []

    orch.revert()
    assert service.get_task("task", "acc")["last_run"] == last_run
    assert config_reads == [path]
