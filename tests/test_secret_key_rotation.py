from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import InvalidToken

from backend.core import auth
from backend.core.config import Settings, get_settings
from backend.services import backup_crypto
from backend.services.backup_manifest import validate_backup_manifest
from tg_signer import security
from tools import rotate_secret_keys as cli


@pytest.fixture
def old_env(isolated_env, monkeypatch):
    monkeypatch.chdir(isolated_env)
    monkeypatch.setenv("APP_SECRET_KEY", "old-" * 10)
    monkeypatch.setenv("APP_SECRET_KEY_ID", "default")
    monkeypatch.setenv("APP_SECRET_KEY_PREVIOUS", "{}")
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return isolated_env


def _switch(monkeypatch):
    monkeypatch.setenv("APP_SECRET_KEY", "new-" * 10)
    monkeypatch.setenv("APP_SECRET_KEY_ID", "v2")
    monkeypatch.setenv("APP_SECRET_KEY_PREVIOUS", json.dumps({"default": "old-" * 10}))
    get_settings.cache_clear()


def _legacy():
    return "fernet:" + security.get_fernet().encrypt(b"legacy").decode()


def test_ring_reads_legacy_and_tagged_and_rejects_wrong_id(old_env, monkeypatch):
    old = security.encrypt_secret("旧数据")
    assert old.startswith("fernet:default:")
    legacy = _legacy()
    _switch(monkeypatch)
    assert security.decrypt_secret(old) == "旧数据"
    assert security.decrypt_secret(legacy) == "legacy"
    assert security.encrypt_secret(old) == old
    assert security.encrypt_secret(legacy) == legacy
    current = security.encrypt_secret("current")
    assert current.startswith("fernet:v2:")
    assert security.get_secret_keyring().rotate(current) == current
    for token in (
        old.replace(":default:", ":unknown:"),
        old.replace(":default:", ":v2:"),
        "fernet:v2:损坏",
        current + ":extra",
    ):
        with pytest.raises(InvalidToken):
            security.decrypt_secret(token)
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS")
    for token in (old, legacy):
        with pytest.raises(InvalidToken):
            security.decrypt_secret(token)
    assert security.decrypt_secret(current) == "current"


@pytest.mark.parametrize(
    "previous",
    [
        "[1]",
        '{"default":"never-leak"}',
        '{"a":"never-leak","a":"b"}',
        '{"id:bad":"never-leak"}',
        '{"id":4}',
        '{"a":" "}',
        "never-leak",
        json.dumps({str(i): "secret" for i in range(9)}),
    ],
)
def test_invalid_config_does_not_expose_secret(old_env, monkeypatch, previous):
    monkeypatch.setenv("APP_SECRET_KEY_PREVIOUS", previous)
    with pytest.raises(security.SecretKeyError) as error:
        Settings.from_environment()
    assert "never-leak" not in str(error.value)


def test_jwt_separation_and_fallback(old_env, monkeypatch):
    monkeypatch.delenv("APP_JWT_SECRET_KEY", raising=False)
    user = SimpleNamespace(token_epoch=1)
    monkeypatch.setattr(auth, "get_user_by_username", lambda db, name: user)
    monkeypatch.setattr(auth, "settings", Settings.from_environment())
    fallback = auth.create_access_token({"sub": "test"})
    assert auth.verify_token(fallback, None) is user
    stored = security.encrypt_secret("data")
    monkeypatch.setenv("APP_JWT_SECRET_KEY", "jwt-" * 10)
    monkeypatch.setattr(auth, "settings", Settings.from_environment())
    assert auth.verify_token(fallback, None) is None
    assert security.decrypt_secret(stored) == "data"
    separate = auth.create_access_token({"sub": "test"})
    _switch(monkeypatch)
    monkeypatch.setattr(auth, "settings", Settings.from_environment())
    assert auth.verify_token(separate, None) is user
    assert auth.verify_token(fallback, None) is None


def _db(path, secret):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, totp_secret TEXT)")
        conn.executemany(
            "INSERT INTO users(totp_secret) VALUES (?)",
            [(secret,), ("plain",), (None,)],
        )


def test_backup_old_data_key_and_totp_preflight(old_env, monkeypatch):
    old = security.encrypt_secret("totp")
    _db(old_env / "db.sqlite", old)
    archive = backup_crypto.encrypt_backup(
        b"old", iterations=backup_crypto.MIN_ITERATIONS
    )
    protected = backup_crypto.encrypt_backup(
        b"custom", password="old-" * 10, iterations=backup_crypto.MIN_ITERATIONS
    )
    _switch(monkeypatch)
    validate_backup_manifest(None, old_env)
    assert backup_crypto.decrypt_backup(archive) == b"old"
    with backup_crypto.open_decrypted_backup(io.BytesIO(archive)) as stream:
        assert stream.read() == b"old"
    with pytest.raises(backup_crypto.BackupDecryptionError):
        backup_crypto.decrypt_backup(protected, password="other")
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS")
    with pytest.raises(ValueError, match="APP_SECRET_KEY"):
        validate_backup_manifest(None, old_env)
    with pytest.raises(backup_crypto.BackupDecryptionError):
        with backup_crypto.open_decrypted_backup(io.BytesIO(archive)):
            pytest.fail("unauthenticated stream was exposed")


def test_offline_rotation_all_stores(old_env, monkeypatch, capsys):
    settings = Settings.from_environment()
    work = old_env / "work"
    sessions = old_env / "clients"
    monkeypatch.setenv("APP_SIGNER_WORKDIR", str(work))
    monkeypatch.setenv("APP_SESSION_DIR", str(sessions))
    work.mkdir()
    sessions.mkdir()
    old = security.encrypt_secret("credential")
    legacy = _legacy()
    files = {
        work / ".global_settings.json": {
            "telegram_bot_token": old,
            "note": "fernet:note",
        },
        work / ".telegram_api.json": {"api_hash": legacy},
        work / ".openai_config.json": {
            "api_key": old,
            "fallback_providers": [{"api_key": legacy}],
        },
        work / ".jev_config.json": {"api_key": old},
        sessions / "accounts.json": {
            "accounts": {
                "one": {"proxy": old, "api_hash": legacy, "session_string": old}
            }
        },
    }
    for path, data in files.items():
        path.write_text(json.dumps(data))
    cache = sessions / "one.session_string"
    cache.write_text(legacy)
    db = settings.resolve_db_path()
    _db(db, old)
    _switch(monkeypatch)
    snapshot = {p: p.read_bytes() for p in old_env.rglob("*") if p.is_file()}
    assert cli.main([]) == 0
    assert "pending=10 rotated=0" in capsys.readouterr().out
    assert snapshot == {p: p.read_bytes() for p in old_env.rglob("*") if p.is_file()}
    assert cli.main(["--apply"]) == 0
    assert "rotated=10" in capsys.readouterr().out
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS")
    assert security.decrypt_secret(cache.read_text()) == "legacy"
    for path in files:
        raw = path.read_text()
        assert old not in raw and legacy not in raw
        assert "fernet:v2:" in raw
    assert (
        json.loads((work / ".global_settings.json").read_text())["note"]
        == "fernet:note"
    )
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("SELECT totp_secret FROM users ORDER BY id").fetchall()
    assert security.decrypt_secret(rows[0][0]) == "credential"
    assert rows[1:] == [("plain",), (None,)]
    after = {p: p.read_bytes() for p in snapshot}
    assert cli.main(["--apply"]) == 0
    assert "checked=10 pending=0 rotated=0" in capsys.readouterr().out
    assert after == {p: p.read_bytes() for p in snapshot}


def test_apply_preflights_database_before_files(old_env, monkeypatch, capsys):
    settings = Settings.from_environment()
    path = settings.resolve_workdir() / ".telegram_api.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"api_hash": _legacy()}))
    raw = path.read_bytes()
    with closing(sqlite3.connect(settings.resolve_db_path())) as conn:
        conn.execute("CREATE TABLE unrelated (id INTEGER)")
    _switch(monkeypatch)
    assert cli.main(["--apply"]) == 1
    assert path.read_bytes() == raw
    assert "api_hash" not in capsys.readouterr().err


def test_rotation_preserves_invalid_tokens_and_rotates_session_backups(
    old_env, monkeypatch, capsys
):
    settings = Settings.from_environment()
    path = settings.resolve_workdir() / ".openai_config.json"
    path.parent.mkdir(exist_ok=True)
    broken = "fernet:broken-sensitive"
    legacy = _legacy()
    path.write_text(
        json.dumps({"api_key": legacy, "fallback_providers": [{"api_key": broken}]})
    )
    backup = settings.resolve_session_dir() / "session_backup" / "account-reset"
    backup.mkdir(parents=True)
    stored = backup / "one.store_session_string"
    stored.write_text(legacy)
    corrupt = backup / "two.session_string"
    corrupt.write_text(broken)
    manifest = backup / "manifest.json"
    original_entries = [
        {
            "name": file.name,
            "size": file.stat().st_size,
            "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
        }
        for file in (stored, corrupt)
    ]
    manifest.write_text(json.dumps({"files": original_entries}))
    db = settings.resolve_db_path()
    _db(db, broken)
    _switch(monkeypatch)
    paths = (path, stored, corrupt, manifest, db)
    snapshot = [file.read_bytes() for file in paths]
    assert cli.main([]) == 1
    assert "pending=2 rotated=0 invalid=3" in capsys.readouterr().out
    assert [file.read_bytes() for file in paths] == snapshot

    assert cli.main(["--apply"]) == 1
    captured = capsys.readouterr()
    assert "pending=2 rotated=2 invalid=3" in captured.out
    assert "broken-sensitive" not in captured.err + captured.out
    config = json.loads(path.read_text())
    assert config["api_key"].startswith("fernet:v2:")
    assert config["fallback_providers"][0]["api_key"] == broken
    assert stored.read_text().startswith("fernet:v2:")
    assert corrupt.read_text() == broken
    assert json.loads(manifest.read_text())["files"] == [
        {
            "name": stored.name,
            "size": stored.stat().st_size,
            "sha256": hashlib.sha256(stored.read_bytes()).hexdigest(),
        },
        original_entries[1],
    ]
    with closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT totp_secret FROM users WHERE id=1").fetchone()
    assert row == (broken,)


def test_offline_does_not_bootstrap_secret_or_database(old_env, monkeypatch):
    monkeypatch.delenv("APP_SECRET_KEY")
    assert cli.main(["--dry-run"]) == 1
    assert not (old_env / ".app_secret_key").exists()
    assert not Path(os.environ["APP_DB_PATH"]).exists()


def test_graceful_pool_close_prepares_sqlite_for_rotation(old_env, monkeypatch):
    from backend.core import database

    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    with database.get_engine().begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER, totp_secret TEXT)")
    wal = Path(os.environ["APP_DB_PATH"] + "-wal")
    assert wal.stat().st_size > 0

    database.dispose_database_connections()

    assert not wal.exists()
    assert cli.main(["--dry-run"]) == 0


def test_rotation_updates_reply_ai_api_key(old_env, monkeypatch):
    old_primary = security.encrypt_secret("primary-key")
    old_reply = security.encrypt_secret("reply-key")
    settings = Settings.from_environment()
    _db(settings.resolve_db_path(), old_primary)
    work = settings.resolve_workdir()
    work.mkdir(exist_ok=True)
    cfg = work / ".openai_config.json"
    cfg.write_text(
        json.dumps(
            {
                "api_key": old_primary,
                "reply_ai": {"enabled": True, "api_key": old_reply},
            }
        )
    )
    _switch(monkeypatch)
    assert cli.main(["--apply"]) == 0
    rotated = json.loads(cfg.read_text())
    assert rotated["api_key"].startswith("fernet:v2:")
    assert rotated["reply_ai"]["api_key"].startswith("fernet:v2:")
    assert security.decrypt_secret(rotated["reply_ai"]["api_key"]) == "reply-key"


def test_interrupted_apply_can_resume(old_env, monkeypatch):
    db = Settings.from_environment().resolve_db_path()
    old = security.encrypt_secret("code")
    _db(db, old)
    work = Settings.from_environment().resolve_workdir()
    work.mkdir(exist_ok=True)
    first = work / ".global_settings.json"
    second = work / ".telegram_api.json"
    first.write_text(json.dumps({"telegram_bot_token": old}))
    second.write_text(json.dumps({"api_hash": old}))
    _switch(monkeypatch)
    write = cli.write_text_atomic

    def interrupt(path, data):
        if path == second:
            raise OSError("simulated write error")
        write(path, data)

    monkeypatch.setattr(cli, "write_text_atomic", interrupt)
    assert cli.main(["--apply"]) == 1
    updated = first.read_bytes()
    assert old not in first.read_text()
    assert old in second.read_text()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT totp_secret FROM users WHERE id=1").fetchone() == (
            old,
        )
    monkeypatch.setattr(cli, "write_text_atomic", write)
    assert cli.main(["--apply"]) == 0
    assert first.read_bytes() == updated
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS")
    assert security.decrypt_secret(json.loads(second.read_text())["api_hash"]) == "code"
    assert cli.rotate(apply=False).pending == 0


def test_env_file_and_database_override(old_env, monkeypatch):
    db = old_env / "custom.sqlite"
    _db(db, _legacy())
    monkeypatch.delenv("APP_SECRET_KEY")
    monkeypatch.delenv("APP_SECRET_KEY_ID")
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS")
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite:///{db}")
    (old_env / ".env").write_text(
        "APP_SECRET_KEY="
        + "new-" * 10
        + "\nAPP_SECRET_KEY_ID=next\nAPP_SECRET_KEY_PREVIOUS="
        + json.dumps({"default": "old-" * 10})
        + "\n"
    )
    with monkeypatch.context() as standalone:
        standalone.setattr(security, "_secret_env_provider", None)
        assert cli.rotate(apply=False).pending == 1
        assert cli.rotate(apply=True).pending == 1
    with closing(sqlite3.connect(db)) as conn:
        encrypted = conn.execute("SELECT totp_secret FROM users WHERE id=1").fetchone()[
            0
        ]
    assert encrypted.startswith("fernet:next:")
    assert security.decrypt_secret(encrypted) == "legacy"
