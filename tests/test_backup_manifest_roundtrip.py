import asyncio
import io
import json
import sqlite3
import tarfile
import threading

import pytest

from backend.services.backup_archive import (
    create_backup_tarball,
    extract_backup_archive,
)


def test_manifest_covers_all_subsystems_and_excludes_wal(tmp_path):
    from backend.services.backup_manifest import build_backup_manifest

    entries = build_backup_manifest(tmp_path)
    paths = {entry.relative_path for entry in entries}
    assert {
        "plugins",
        "plugin_storage.db",
        "notification_outbox.db",
        "run_artifacts",
        "signs",
        "monitors",
        "semantic",
        ".jev_config.json",
        "data_dicts",
        "sessions",
        "history",
    } <= paths
    assert not any(path.endswith(("-wal", "-shm")) for path in paths)


def test_manifest_includes_custom_paths_and_reports_external_paths(
    tmp_path, monkeypatch
):
    from backend.services.backup_manifest import (
        build_backup_manifest,
        external_backup_paths,
    )

    data = tmp_path / "data"
    data.mkdir()
    custom_db = data / "custom.sqlite"
    external_sessions = tmp_path / "sessions-outside"
    monkeypatch.setenv("APP_DB_PATH", str(custom_db))
    monkeypatch.setenv("APP_SESSION_DIR", str(external_sessions))

    paths = {entry.relative_path for entry in build_backup_manifest(data)}

    assert "custom.sqlite" in paths
    assert "APP_SESSION_DIR" in external_backup_paths(data)


def test_archive_snapshots_live_sqlite_and_validates_hashes(tmp_path):
    from backend.services.backup_manifest import validate_backup_manifest

    data = tmp_path / "data"
    data.mkdir()
    db = data / "db.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE values_table(value INTEGER)")
    stop = threading.Event()

    def writer():
        with sqlite3.connect(db) as conn:
            while not stop.is_set():
                conn.execute("INSERT INTO values_table VALUES (1)")
                conn.commit()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        archive = create_backup_tarball(data, tmp_path / "backup.tar.gz")
    finally:
        stop.set()
        thread.join()
    restored = tmp_path / "restored"
    extract_backup_archive(archive, restored)
    report = validate_backup_manifest(archive, restored)
    assert report["version"] == 1
    with sqlite3.connect(restored / "db.sqlite") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with tarfile.open(archive) as tar:
        assert not any(n.endswith(("-wal", "-shm")) for n in tar.getnames())
    (restored / "db.sqlite").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="hash|integrity"):
        validate_backup_manifest(archive, restored)


def test_manifest_rejects_invalid_version_and_missing_required_file(tmp_path):
    from backend.services.backup_manifest import validate_backup_manifest

    manifest = tmp_path / "backup-manifest.json"
    manifest.write_text(json.dumps({"version": 99, "files": []}))
    with pytest.raises(ValueError, match="version"):
        validate_backup_manifest(tmp_path / "unused", tmp_path)
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "files": [{"path": "missing", "sha256": "x", "required": True}],
            }
        )
    )
    with pytest.raises(ValueError, match="missing"):
        validate_backup_manifest(tmp_path / "unused", tmp_path)


def test_legacy_archive_without_database_is_rejected(tmp_path):
    from backend.services.backup_manifest import validate_backup_manifest

    (tmp_path / "notes.txt").write_text("not a backup")

    with pytest.raises(ValueError, match="db.sqlite"):
        validate_backup_manifest(tmp_path / "unused", tmp_path)


def test_manual_and_auto_share_manifest():
    from backend.api.routes.ops import BACKUP_ARCHIVE_PATHS
    from backend.services.backup_archive import DEFAULT_BACKUP_PATHS

    assert BACKUP_ARCHIVE_PATHS == DEFAULT_BACKUP_PATHS


def test_manual_and_automatic_backups_include_same_persistent_files(tmp_path):
    from backend.services.backup_archive import run_auto_backup

    data = tmp_path / "data"
    data.mkdir()
    expected = {
        "sessions/account.session_string",
        "plugins/example.py",
        "signs/account/task/config.json",
        "monitors/account/rule.json",
        "history/account/run.jsonl",
        "semantic/records.json",
        ".jev_config.json",
        "data_dicts/words.json",
        ".signer/run_artifacts/run.json",
    }
    for name in expected:
        path = data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    with sqlite3.connect(data / "plugin_storage.db") as conn:
        conn.execute("CREATE TABLE kv(value TEXT)")
    expected.add("plugin_storage.db")
    for name in ("notification_outbox.db", ".signer/notification_outbox.db"):
        with sqlite3.connect(data / name) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE outbox(value TEXT)")
        expected.add(name)
    manual = create_backup_tarball(data, tmp_path / "manual.tar.gz")
    automatic = run_auto_backup(data)
    assert automatic["success"]
    with tarfile.open(manual) as first, tarfile.open(automatic["path"]) as second:
        assert expected <= set(first.getnames())
        assert set(first.getnames()) == set(second.getnames())


def test_hash_works_without_python311_file_digest(tmp_path, monkeypatch):
    import hashlib

    from backend.services.backup_manifest import file_hash

    payload = b"backup data" * 200000
    path = tmp_path / "large-file"
    path.write_bytes(payload)
    monkeypatch.delattr(hashlib, "file_digest", raising=False)
    assert file_hash(path) == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("WEB_CONCURRENCY", "2"),
        ("UVICORN_WORKERS", "2"),
        ("WEB_CONCURRENCY", "invalid"),
    ],
)
def test_restore_rejects_multiple_workers(variable, value, monkeypatch, client):
    from tests.test_backup_crypto import _auth_headers

    monkeypatch.setenv(variable, value)
    response = client.post(
        "/api/ops/backup/import",
        headers=_auth_headers(),
        files={"file": ("backup.tar.gz", b"x", "application/gzip")},
    )
    assert response.status_code == 409
    assert "single server process" in response.json()["detail"]


@pytest.mark.asyncio
async def test_restore_health_failure_rolls_back_and_reopens_old_data(
    tmp_path, monkeypatch
):
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "marker").write_text("old")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "marker").write_text("new")
    started = []

    async def stop():
        assert ops.restore_in_progress()

    async def start():
        marker = (data / "marker").read_text()
        started.append(marker)
        if marker == "new":
            old = next(tmp_path.glob(".data.restore-old-*"))
            assert (old / "marker").read_text() == "old"
            raise RuntimeError("health failed")

    monkeypatch.setattr(ops, "_stop_restore_services", stop)
    monkeypatch.setattr(ops, "_start_restore_services", start)
    with pytest.raises(RuntimeError, match="health failed"):
        await ops._activate_staged_restore(data, stage)
    assert (data / "marker").read_text() == "old"
    assert started == ["new", "old"]
    assert not ops.restore_in_progress()


@pytest.mark.asyncio
async def test_restore_retains_maintenance_when_rollback_health_also_fails(
    tmp_path, monkeypatch
):
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "marker").write_text("old")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "marker").write_text("new")

    async def stop():
        pass

    async def start():
        raise RuntimeError("unhealthy")

    monkeypatch.setattr(ops, "_stop_restore_services", stop)
    monkeypatch.setattr(ops, "_start_restore_services", start)
    try:
        with pytest.raises(RuntimeError, match="unhealthy"):
            await ops._activate_staged_restore(data, stage)
        assert (data / "marker").read_text() == "old"
        assert ops.restore_in_progress()
    finally:
        ops._restore_maintenance = False


def test_backup_rejects_nested_symlink_escape(tmp_path):
    data = tmp_path / "data"
    (data / "plugins").mkdir(parents=True)
    (data / "plugins" / "safe.py").write_text("safe")
    secret = tmp_path / "secret"
    secret.write_text("secret")
    (data / "plugins" / "escape.py").symlink_to(secret)
    archive = create_backup_tarball(data, tmp_path / "backup.tar.gz")
    with tarfile.open(archive) as tar:
        assert "plugins/safe.py" in tar.getnames()
        assert "plugins/escape.py" not in tar.getnames()


def test_backup_excludes_private_volume_work_directory(tmp_path, monkeypatch):
    from backend.services.backup_operations import get_backup_status

    data = tmp_path / "data"
    work = data / ".tg-signpulse-temp"
    work.mkdir(parents=True)
    (work / "upload").write_bytes(b"temporary upload")
    (data / ".app_secret_key").write_text("instance key")
    (data / ".admin_bootstrap_password").write_text("bootstrap password")
    payload = data / "payload"
    payload.write_bytes(b"persistent")
    monkeypatch.setenv("APP_SIGNER_WORKDIR", str(data))
    monkeypatch.setenv("APP_LOGS_DIR", str(work))

    archive = create_backup_tarball(data, tmp_path / "backup.tar.gz")
    with tarfile.open(archive) as tar:
        names = set(tar.getnames())
    assert names == {".", "payload", "backup-manifest.json"}
    status = get_backup_status(data)
    assert ".tg-signpulse-temp" not in status["recommended_paths"]
    assert status["size_bytes"] == sum(
        path.stat().st_size for path in data.iterdir() if path.is_file()
    )


@pytest.mark.asyncio
async def test_restore_keeps_volume_work_directory(tmp_path, monkeypatch):
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    work = data / ".tg-signpulse-temp"
    work.mkdir(parents=True)
    (work / "upload").write_bytes(b"open upload")
    stage = data / "stage"
    archive_work = stage / work.name
    archive_work.mkdir(parents=True)
    (archive_work / "upload").write_bytes(b"archive content")

    async def runtime_transition():
        pass

    monkeypatch.setattr(ops, "_stop_restore_services", runtime_transition)
    monkeypatch.setattr(ops, "_start_restore_services", runtime_transition)

    assert not ops._can_rename_parent(data)
    await ops._activate_staged_restore(data, stage)
    assert (work / "upload").read_bytes() == b"open upload"


@pytest.mark.asyncio
async def test_cancelled_restore_acknowledges_worker_before_removing_stage(
    tmp_path, monkeypatch
):
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    resume_worker = threading.Event()
    staging_paths = []

    def stage_archive(archive, filename, staging_dir, password):
        staging_paths.append(staging_dir)
        loop.call_soon_threadsafe(started.set)
        assert resume_worker.wait(timeout=5)
        assert not archive.closed
        (staging_dir / "worker-output").touch()

    monkeypatch.setattr(ops, "_stage_uploaded_archive", stage_archive)
    with io.BytesIO(b"synthetic archive") as upload:
        restore = asyncio.create_task(
            ops.restore_archive(
                data_dir=data, filename="archive.spbak", archive=upload, password=None
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            restore.cancel()
            await asyncio.sleep(0)
            assert not restore.done()
            assert staging_paths[0].is_dir()
        finally:
            resume_worker.set()
            with pytest.raises(asyncio.CancelledError):
                await restore
    assert not staging_paths[0].exists()
    assert not ops.restore_in_progress()


def test_restore_validates_session_encryption_key(tmp_path, monkeypatch):
    from backend.services.backup_manifest import validate_backup_manifest
    from tg_signer.security import encrypt_secret

    monkeypatch.setenv("APP_SECRET_KEY", "original-key")
    with sqlite3.connect(tmp_path / "db.sqlite") as conn:
        conn.execute("CREATE TABLE marker(value TEXT)")
    (tmp_path / "account.session_string").write_text(encrypt_secret("session"))
    monkeypatch.setenv("APP_SECRET_KEY", "different-key")
    with pytest.raises(ValueError, match="decrypt|APP_SECRET_KEY"):
        validate_backup_manifest(tmp_path / "unused", tmp_path)


@pytest.mark.asyncio
async def test_activate_staged_restore_mount_point_simulation(tmp_path, monkeypatch):
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "marker").write_text("old")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "marker").write_text("new")

    # Simulate Docker mount point: _can_rename_parent returns False
    monkeypatch.setattr(ops, "_can_rename_parent", lambda _: False)

    async def stop():
        pass

    async def start():
        pass

    monkeypatch.setattr(ops, "_stop_restore_services", stop)
    monkeypatch.setattr(ops, "_start_restore_services", start)

    await ops._activate_staged_restore(data, stage)
    assert (data / "marker").read_text() == "new"
    assert not ops.restore_in_progress()


@pytest.mark.asyncio
@pytest.mark.parametrize("rename_parent", [True, False])
async def test_restore_preserves_local_app_secret_after_restart(
    tmp_path, monkeypatch, rename_parent
):
    from backend.core.config import get_default_secret_key
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    stage = tmp_path / "stage" if rename_parent else data / "stage"
    stage.mkdir(parents=True)
    data.mkdir(exist_ok=True)
    env = {"APP_DATA_DIR": str(data)}
    original_secret = get_default_secret_key(env)
    (stage / ".app_secret_key").write_text("archive-must-not-set-instance-key")

    async def runtime_transition():
        pass

    monkeypatch.setattr(ops, "_can_rename_parent", lambda _: rename_parent)
    monkeypatch.setattr(ops, "_stop_restore_services", runtime_transition)
    monkeypatch.setattr(ops, "_start_restore_services", runtime_transition)

    await ops._activate_staged_restore(data, stage)

    assert get_default_secret_key(env) == original_secret
    assert (data / ".app_secret_key").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("filename", "payload", "message"),
    [
        ("backup.zip", b"x", "仅支持导入"),
        ("backup.tar.gz", b"", "上传的文件为空"),
    ],
)
def test_restore_rejects_invalid_upload_before_maintenance(
    filename, payload, message, client
):
    from backend.services.backup_restore import restore_in_progress
    from tests.test_backup_crypto import _auth_headers

    response = client.post(
        "/api/ops/backup/import",
        headers=_auth_headers(),
        files={"file": (filename, payload, "application/octet-stream")},
    )
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert not restore_in_progress()
