"""运维维护状态与备份操作通过服务层供应用入口使用。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.responses import Response


@pytest.mark.asyncio
async def test_restore_middleware_reads_service_state(monkeypatch):
    from backend.main import restore_maintenance_gate
    from backend.services import backup_restore

    monkeypatch.setattr(backup_restore, "_restore_maintenance", True)
    downstream = AsyncMock(return_value=Response(status_code=204))

    for path in ("/health", "/healthz", "/readyz"):
        request = Request({"type": "http", "path": path, "headers": []})
        result = await restore_maintenance_gate(request, downstream)
        assert result.status_code == 204

    downstream.reset_mock()
    request = Request({"type": "http", "path": "/api/ops/version", "headers": []})
    result = await restore_maintenance_gate(request, downstream)
    assert result.status_code == 503
    assert result.headers["Retry-After"] == "5"
    assert result.body == b'{"detail":"Backup restore maintenance in progress"}'
    downstream.assert_not_called()


def test_restore_middleware_does_not_import_ops_routes():
    main = Path(__file__).resolve().parents[1] / "backend" / "main.py"
    assert "backend.api.routes.ops" not in main.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_restore_middleware_releases_request_slot_when_downstream_fails():
    from backend.main import restore_maintenance_gate
    from backend.services import backup_restore

    old_count = backup_restore._active_restore_requests

    async def downstream(_):
        assert backup_restore._active_restore_requests == old_count + 1
        raise RuntimeError("downstream failed")

    request = Request({"type": "http", "path": "/api/ops/version", "headers": []})
    with pytest.raises(RuntimeError, match="downstream failed"):
        await restore_maintenance_gate(request, downstream)
    assert backup_restore._active_restore_requests == old_count


def test_backup_status_reports_the_five_most_recent_local_archives(tmp_path):
    import os

    from backend.services.backup_operations import get_backup_status

    backups = tmp_path / "backups"
    backups.mkdir()
    expected = []
    for index in range(7):
        archive = backups / f"auto-{index}.spbak"
        archive.write_bytes(b"sample")
        os.utime(archive, (index + 1, index + 1))
        expected.append(archive.name)
    (backups / "auto-unrelated.txt").write_text("ignored")

    status = get_backup_status(tmp_path)
    assert [entry["name"] for entry in status["local_auto_backups"]] == expected[6:1:-1]
    assert all(entry["size_bytes"] == 6 for entry in status["local_auto_backups"])


@pytest.mark.parametrize(
    ("exception_type", "test_message", "list_message"),
    [
        (ValueError, "remote failed", "remote failed"),
        (RuntimeError, "测试失败: remote failed", "列表失败: remote failed"),
    ],
)
def test_webdav_status_errors_remain_structured(
    monkeypatch, exception_type, test_message, list_message
):
    from backend.services import backup_operations, config, webdav_client

    def fail(**kwargs):
        assert kwargs["base_url"] == "https://backup.example.test/dav"
        raise exception_type("remote failed")

    monkeypatch.setattr(
        config.get_config_service(),
        "get_global_settings",
        lambda: {"webdav_url": "https://backup.example.test/dav"},
    )
    monkeypatch.setattr(webdav_client, "check_webdav_connection", fail)
    monkeypatch.setattr(webdav_client, "list_webdav_files", fail)
    check = backup_operations.check_backup_webdav()
    listing = backup_operations.list_backup_webdav_files()
    assert (check.success, check.message, check.status_code) == (
        False,
        test_message,
        None,
    )
    assert (listing.success, listing.message, listing.status_code, listing.files) == (
        False,
        list_message,
        None,
        [],
    )


def test_webdav_list_rejects_entries_that_are_not_mappings(monkeypatch):
    from backend.services import backup_operations, config, webdav_client

    monkeypatch.setattr(
        config.get_config_service(),
        "get_global_settings",
        lambda: {"webdav_url": "https://backup.example.test/dav"},
    )
    monkeypatch.setattr(
        webdav_client,
        "list_webdav_files",
        lambda **_: {"success": True, "files": [[("name", "backup.spbak")]]},
    )

    listing = backup_operations.list_backup_webdav_files()

    assert listing.success is False
    assert listing.files == []
    assert listing.message.startswith("列表失败: ")


def test_webdav_stream_empty_response_reports_gateway_failure(monkeypatch):
    from backend.services import backup_operations, config, webdav_client

    monkeypatch.setattr(
        config.get_config_service(),
        "get_global_settings",
        lambda: {"webdav_url": "https://backup.example.test/dav"},
    )
    monkeypatch.setattr(webdav_client, "iter_webdav_file", lambda **_: iter(()))
    with pytest.raises(backup_operations.BackupRemoteError, match="下载结果为空"):
        backup_operations.open_backup_webdav_stream("backup.spbak")


@pytest.mark.asyncio
async def test_restore_waits_for_existing_api_requests_before_stopping_services(
    tmp_path, monkeypatch
):
    import asyncio

    from backend.services import backup_restore

    data = tmp_path / "data"
    data.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "new").write_text("sample")
    stop = AsyncMock()
    monkeypatch.setattr(backup_restore, "_stop_restore_services", stop)
    monkeypatch.setattr(backup_restore, "_start_restore_services", AsyncMock())
    monkeypatch.setattr(backup_restore, "_active_restore_requests", 2)

    restore = asyncio.create_task(backup_restore._activate_staged_restore(data, stage))
    try:
        await asyncio.sleep(0)
        assert backup_restore.restore_in_progress()
        stop.assert_not_awaited()
    finally:
        backup_restore.track_restore_request(-1)
        await restore

    stop.assert_awaited_once()
    assert not backup_restore.restore_in_progress()
    assert (data / "new").read_text() == "sample"
