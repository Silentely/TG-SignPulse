import os
import stat
from pathlib import Path

from backend.core.config import Settings
from tg_signer.atomic_io import (
    ensure_private_dir,
    ensure_private_file,
    ensure_sqlite_permissions,
)


def ensure_data_dirs(settings: Settings) -> None:
    base = settings.resolve_base_dir()
    ensure_private_dir(base, 0o700)
    ensure_private_dir(settings.resolve_workdir(), 0o700)
    ensure_private_dir(settings.resolve_session_dir(), 0o700)
    ensure_private_dir(settings.resolve_logs_dir(), 0o700)

    db_path: Path = settings.resolve_db_path()
    ensure_private_dir(db_path.parent, 0o700)


def tighten_data_permissions(settings: Settings) -> int:
    """启动时幂等收敛既有数据卷中的敏感目录与文件权限（目录 0o700，文件 0o600）。"""
    if os.name != "posix":
        return 0

    changed = 0
    base = settings.resolve_base_dir()
    workdir = settings.resolve_workdir()
    session_dir = settings.resolve_session_dir()
    logs_dir = settings.resolve_logs_dir()
    db_path = settings.resolve_db_path()

    for directory in (base, workdir, session_dir, logs_dir, db_path.parent):
        if directory.is_dir() and not directory.is_symlink():
            try:
                if stat.S_IMODE(directory.stat().st_mode) != 0o700:
                    os.chmod(directory, 0o700)
                    changed += 1
            except OSError:
                pass

    sqlite_targets = [
        db_path,
        base / "plugin_storage.db",
        base / "notification_outbox.db",
        workdir / "notification_outbox.db",
    ]
    plugin_storage_env = os.getenv("PLUGIN_STORAGE_PATH")
    if plugin_storage_env:
        sqlite_targets.append(Path(plugin_storage_env))

    seen_sqlite: set[Path] = set()
    for target in sqlite_targets:
        resolved = target.resolve(strict=False)
        if resolved in seen_sqlite:
            continue
        seen_sqlite.add(resolved)
        changed += ensure_sqlite_permissions(target, 0o600)

    if session_dir.is_dir():
        try:
            for entry in session_dir.iterdir():
                name = entry.name
                if (
                    name.endswith(
                        (
                            ".session",
                            ".session-wal",
                            ".session-shm",
                            ".session-journal",
                            ".session_string",
                        )
                    )
                    or name == "accounts.json"
                ):
                    if ensure_private_file(entry, 0o600):
                        changed += 1
        except OSError:
            pass

    for secret_file in (
        base / ".app_secret_key",
        workdir / ".app_secret_key",
        base / ".global_settings.json",
        workdir / ".global_settings.json",
        base / ".telegram_api.json",
        workdir / ".telegram_api.json",
        base / ".openai_config.json",
        workdir / ".openai_config.json",
        base / ".jev_config.json",
        workdir / ".jev_config.json",
    ):
        if ensure_private_file(secret_file, 0o600):
            changed += 1

    return changed


def is_safe_subpath(parent: Path, child: Path) -> bool:
    """检验 child 是否为 parent 内部的安全子路径（防止符号链接逃逸与跨目录穿越）。"""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, RuntimeError):
        return False
