from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest


def _seed_synthetic_data_dir(base: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(base / "db.sqlite") as conn:
        conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT INTO items(val) VALUES ('synthetic-backup-row')")
    (base / ".global_settings.json").write_text('{"timezone": "UTC"}', encoding="utf-8")


def test_backup_export_ticket_auth_encrypt_single_use_and_cleanup(
    client, db_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.core.auth import create_access_token
    from backend.core.config import get_settings
    from backend.models.user import User
    from backend.services import backup_operations as backup_ops
    from backend.services.backup_archive import extract_backup_archive
    from backend.services.config import get_config_service

    data_dir = Path(get_settings().resolve_base_dir())
    _seed_synthetic_data_dir(data_dir)
    monkeypatch.setattr(
        get_config_service(),
        "get_global_settings",
        lambda: {"backup_target": "auto", "webdav_url": ""},
    )

    # 1. Unauthenticated export must be rejected
    unauth = client.post("/api/ops/backup/export?target=download&delivery=ticket")
    assert unauth.status_code == 401

    user = db_session.query(User).first()
    token = create_access_token({"sub": user.username})
    headers = {"Authorization": f"Bearer {token}"}

    # 2. Authenticated export with password in FormData body (NOT URL) returns ticket JSON
    prep = client.post(
        "/api/ops/backup/export?target=download&format=spbak&delivery=ticket",
        headers=headers,
        data={"password": "strong-test-password"},
    )
    assert prep.status_code == 200
    body = prep.json()
    assert body["success"] is True
    assert body["mode"] == "download"
    assert body["filename"].endswith(".spbak")
    assert body["size_bytes"] > 0
    ticket = body["download_ticket"]
    assert ticket
    assert "strong-test-password" not in body["download_url"]

    # Record tmp_dir so we can verify cleanup after download
    with backup_ops._backup_downloads_lock:
        entry = backup_ops._backup_downloads[ticket]
        tmp_dir = entry.tmp_dir
    assert tmp_dir.exists()

    # 3. Single-use streaming download returns exact encrypted archive and cleans up tmp_dir
    dl = client.get(body["download_url"])
    assert dl.status_code == 200
    assert f'filename="{body["filename"]}"' in dl.headers.get("content-disposition", "")
    assert dl.headers.get("cache-control") == "no-store"
    assert len(dl.content) == body["size_bytes"]
    assert not tmp_dir.exists()

    # Verify archive decrypts with the body password
    downloaded_file = tmp_path / body["filename"]
    downloaded_file.write_bytes(dl.content)
    extract_dir = tmp_path / "extracted"
    extracted = extract_backup_archive(
        downloaded_file, extract_dir, password="strong-test-password"
    )
    assert extracted >= 1
    assert (extract_dir / "db.sqlite").exists()

    # 4. Reusing the same ticket must fail with 404
    replay = client.get(body["download_url"])
    assert replay.status_code == 404


def test_backup_export_direct_stream_and_webdav_json_preserved(
    client, db_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import backend.services.webdav_client as wd_mod
    from backend.core.auth import create_access_token
    from backend.core.config import get_settings
    from backend.models.user import User
    from backend.services.config import get_config_service

    data_dir = Path(get_settings().resolve_base_dir())
    _seed_synthetic_data_dir(data_dir)

    user = db_session.query(User).first()
    token = create_access_token({"sub": user.username})
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Default export (without delivery=ticket) still returns binary FileResponse directly
    monkeypatch.setattr(
        get_config_service(),
        "get_global_settings",
        lambda: {"backup_target": "auto", "webdav_url": ""},
    )
    direct = client.post(
        "/api/ops/backup/export?target=download&format=tar.gz",
        headers=headers,
    )
    assert direct.status_code == 200
    assert "application/gzip" in direct.headers.get("content-type", "")
    assert ".tar.gz" in direct.headers.get("content-disposition", "")

    # 2. WebDAV target still returns JSON even when delivery=ticket is sent
    monkeypatch.setattr(
        get_config_service(),
        "get_global_settings",
        lambda: {
            "backup_target": "webdav",
            "webdav_url": "https://dav.example.com/remote.php/dav/files/u",
            "webdav_username": "u",
            "webdav_password": "p",
        },
    )
    monkeypatch.setattr(
        wd_mod,
        "upload_file_to_webdav",
        MagicMock(
            return_value={
                "remote_url": "https://dav.example.com/backups/b.tar.gz",
                "filename": "b.tar.gz",
                "size_bytes": 1234,
            }
        ),
    )
    wd = client.post(
        "/api/ops/backup/export?target=webdav&format=tar.gz&delivery=ticket",
        headers=headers,
    )
    assert wd.status_code == 200
    wd_body = wd.json()
    assert wd_body["success"] is True
    assert wd_body["mode"] == "webdav"
    assert wd_body["filename"] == "b.tar.gz"


def test_expired_backup_download_ticket_is_pruned_and_cleaned_up() -> None:
    from backend.services import backup_operations as backup_ops

    tmp_dir = Path(tempfile.mkdtemp(prefix="tg-signpulse-expire-test-"))
    archive = tmp_dir / "expired.spbak"
    archive.write_bytes(b"synthetic")
    try:
        token = backup_ops._register_backup_download(
            tmp_dir=tmp_dir,
            archive_path=archive,
            filename="expired.spbak",
            media_type="application/octet-stream",
            external_paths="",
            ttl_seconds=0.05,
        )
        assert tmp_dir.exists()
        backup_ops._prune_expired_backup_downloads(now=time.monotonic() + 1.0)
        assert not tmp_dir.exists()
        with backup_ops._backup_downloads_lock:
            assert token not in backup_ops._backup_downloads
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_missing_backup_download_file_consumes_ticket_and_cleans_up(
    client, tmp_path: Path
) -> None:
    from backend.services import backup_operations as backup_ops

    download_dir = tmp_path / "download"
    download_dir.mkdir()
    token = backup_ops._register_backup_download(
        tmp_dir=download_dir,
        archive_path=download_dir / "missing.spbak",
        filename="missing.spbak",
        media_type="application/octet-stream",
        external_paths="",
    )
    response = client.get(f"/api/ops/backup/download/{token}")
    assert response.status_code == 404
    assert response.json()["detail"] == "备份文件已不存在，请重新导出"
    assert not download_dir.exists()
    response = client.get(f"/api/ops/backup/download/{token}")
    assert response.status_code == 404
    assert response.json()["detail"] == "备份下载票据无效或已过期，请重新导出"
