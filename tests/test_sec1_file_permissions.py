"""SEC-1 敏感目录与 SQLite/会话文件权限统一收紧回归测试。"""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from backend.core.config import Settings
from backend.utils.paths import ensure_data_dirs

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="POSIX file permission assertions only"
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_ensure_data_dirs_creates_0700_directories(tmp_path: Path):
    old_umask = os.umask(0o022)
    try:
        settings = Settings(
            data_dir=tmp_path / "data",
            workdir=tmp_path / "data" / ".signer",
            session_dir=tmp_path / "data" / "sessions",
            logs_dir=tmp_path / "data" / "logs",
            database_url=f"sqlite:///{tmp_path / 'data' / 'db.sqlite'}",
        )
        ensure_data_dirs(settings)
    finally:
        os.umask(old_umask)

    for directory in (
        settings.resolve_base_dir(),
        settings.resolve_workdir(),
        settings.resolve_session_dir(),
        settings.resolve_logs_dir(),
    ):
        assert directory.is_dir()
        assert _mode(directory) == 0o700, (
            f"{directory} expected 0700, got {oct(_mode(directory))}"
        )


def test_connect_session_sqlite_sets_0600_on_session_and_wal(tmp_path: Path):
    from tg_signer.core.kurigram_compat import connect_session_sqlite

    session_file = tmp_path / "alice.session"
    old_umask = os.umask(0o022)
    try:
        conn = connect_session_sqlite(str(session_file))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS sessions (dc_id INTEGER)")
            conn.execute("INSERT INTO sessions VALUES (1)")
            conn.commit()
        finally:
            conn.close()
        # Re-open or ensure permissions applied after WAL creation
        conn2 = connect_session_sqlite(str(session_file))
        conn2.close()
    finally:
        os.umask(old_umask)

    assert _mode(session_file) == 0o600
    for suffix in ("-wal", "-shm", "-journal"):
        aux = Path(str(session_file) + suffix)
        if aux.exists():
            assert _mode(aux) == 0o600, f"{aux} expected 0600, got {oct(_mode(aux))}"


def test_replace_session_file_tightens_target_and_aux_permissions(tmp_path: Path):
    from backend.utils.tg_session import replace_session_file

    staging = tmp_path / "staging" / "alice.session"
    staging.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(staging))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    os.chmod(staging, 0o644)

    wal = Path(str(staging) + "-wal")
    wal.write_bytes(b"wal")
    os.chmod(wal, 0o644)

    session_dir = tmp_path / "sessions"
    old_umask = os.umask(0o022)
    try:
        replace_session_file(staging, "alice", session_dir)
    finally:
        os.umask(old_umask)

    assert _mode(session_dir) == 0o700
    target = session_dir / "alice.session"
    assert _mode(target) == 0o600
    target_wal = Path(str(target) + "-wal")
    if target_wal.exists():
        assert _mode(target_wal) == 0o600


def test_sqlite_databases_have_0600_permissions(tmp_path: Path, monkeypatch):
    from backend.core import database as db_mod
    from backend.services.notification_outbox import NotificationOutbox
    from tg_signer.core.plugin_storage import PluginStore

    data_dir = tmp_path / "data"
    db_path = data_dir / "db.sqlite"
    outbox_path = data_dir / ".signer" / "notification_outbox.db"
    plugin_db_path = data_dir / "plugin_storage.db"

    settings = Settings(
        data_dir=data_dir,
        workdir=data_dir / ".signer",
        session_dir=data_dir / "sessions",
        logs_dir=data_dir / "logs",
        database_url=f"sqlite:///{db_path}",
    )
    ensure_data_dirs(settings)

    old_umask = os.umask(0o022)
    old_engine = db_mod._engine
    old_session = db_mod._SessionLocal
    try:
        monkeypatch.setattr(db_mod, "get_settings", lambda: settings)
        db_mod._engine = None
        db_mod._SessionLocal = None
        db_mod.init_engine()
        with db_mod.get_engine().connect() as conn:
            conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS _perm_probe (id INTEGER)")

        outbox = NotificationOutbox(path=outbox_path)
        assert outbox.path.exists()

        storage = PluginStore(db_path=plugin_db_path)
        storage.set("ns", "k", "v")
    finally:
        if db_mod._engine is not None:
            db_mod._engine.dispose()
        db_mod._engine = old_engine
        db_mod._SessionLocal = old_session
        os.umask(old_umask)

    for path in (db_path, outbox_path, plugin_db_path):
        assert path.exists()
        assert _mode(path) == 0o600, f"{path} expected 0600, got {oct(_mode(path))}"
        for suffix in ("-wal", "-shm", "-journal"):
            aux = Path(str(path) + suffix)
            if aux.exists():
                assert _mode(aux) == 0o600


def test_tighten_data_permissions_converges_legacy_0644_files(tmp_path: Path):
    from backend.utils.paths import tighten_data_permissions

    data_dir = tmp_path / "data"
    workdir = data_dir / ".signer"
    session_dir = data_dir / "sessions"
    logs_dir = data_dir / "logs"
    for d in (data_dir, workdir, session_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o755)

    legacy_files = [
        data_dir / "db.sqlite",
        data_dir / "db.sqlite-wal",
        data_dir / "plugin_storage.db",
        workdir / "notification_outbox.db",
        session_dir / "alice.session",
        session_dir / "alice.session-wal",
        session_dir / "alice.session-shm",
        session_dir / "alice.session_string",
        session_dir / "accounts.json",
        data_dir / ".app_secret_key",
        data_dir / ".openai_config.json",
        workdir / ".openai_config.json",
        data_dir / ".jev_config.json",
        workdir / ".jev_config.json",
    ]
    for f in legacy_files:
        f.write_bytes(b"legacy")
        os.chmod(f, 0o644)

    settings = Settings(
        data_dir=data_dir,
        workdir=workdir,
        session_dir=session_dir,
        logs_dir=logs_dir,
        database_url=f"sqlite:///{data_dir / 'db.sqlite'}",
    )

    changed = tighten_data_permissions(settings)
    assert changed > 0

    for d in (data_dir, workdir, session_dir, logs_dir):
        assert _mode(d) == 0o700
    for f in legacy_files:
        assert _mode(f) == 0o600

    # Idempotent second run
    assert tighten_data_permissions(settings) == 0


@pytest.mark.parametrize("in_memory", [False, True])
def test_database_override_only_tightens_connected_file(
    tmp_path, monkeypatch, in_memory
):
    from backend.core import database

    default = tmp_path / "default.sqlite"
    default.touch(mode=0o644)
    default.chmod(0o644)
    actual = tmp_path / "override.sqlite"
    url = "sqlite:///:memory:" if in_memory else f"sqlite:///{actual}"
    settings = Settings(db_path=default, database_url_override=url)
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    engine = database.get_engine()
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE probe (id INTEGER)")
            assert _mode(default) == 0o644
            if not in_memory:
                for suffix in ("", "-wal", "-shm"):
                    assert _mode(Path(str(actual) + suffix)) == 0o600
    finally:
        engine.dispose()
