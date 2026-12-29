"""停服后检查或轮换已有 Fernet 密文。默认 dry-run，只有 --apply 才写入。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import InvalidToken
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL, Connection, make_url

# 支持从仓库根目录直接执行 python tools/rotate_secret_keys.py
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.config import Settings
from backend.services.global_settings_secrets import GLOBAL_SETTINGS_SECRET_FIELDS
from tg_signer.atomic_io import write_text_atomic
from tg_signer.security import SecretKeyRing, is_encrypted_secret

_SESSION_STRING_SUFFIXES = {".session_string", ".store_session_string"}


def _secret_fields(path: Path, data: dict):
    """仅处理应用实际加解密的字段，其他文本即使有相同前缀也不改写。"""
    if path.name == ".global_settings.json":
        yield data, GLOBAL_SETTINGS_SECRET_FIELDS
    elif path.name == ".telegram_api.json":
        yield data, ("api_hash",)
    elif path.name == "accounts.json":
        for account in data["accounts"].values():
            yield account, ("session_string", "proxy", "api_hash")
    else:
        yield data, ("api_key",)
        if path.name == ".openai_config.json":
            for provider in data.get("fallback_providers") or []:
                yield provider, ("api_key",)
            reply_ai = data.get("reply_ai")
            if isinstance(reply_ai, dict):
                yield reply_ai, ("api_key",)


def _files(settings: Settings):
    workdir = settings.resolve_workdir()
    sessions = settings.resolve_session_dir()
    for filename in (
        ".global_settings.json",
        ".telegram_api.json",
        ".openai_config.json",
        ".jev_config.json",
    ):
        yield workdir / filename
        yield settings.data_dir / filename
    yield sessions / "accounts.json"
    backup_root = sessions / "session_backup"
    if backup_root.is_symlink():
        raise ValueError("symlinked directory")
    directories = list(dict.fromkeys((sessions, workdir, backup_root)))
    if backup_root.is_dir():
        directories.extend(
            path
            for path in sorted(backup_root.iterdir())
            if not path.name.startswith(".tmp-")
            and (path.is_dir() or path.is_symlink())
        )
    for directory in directories:
        if directory.is_symlink():
            raise ValueError("symlinked directory")
        if directory.exists():
            for path in sorted(directory.iterdir()):
                if path.suffix in _SESSION_STRING_SUFFIXES:
                    yield path


def _plan_backup_manifests(
    backup_root: Path, files: dict[Path, tuple[str, str]]
) -> dict[Path, tuple[str, str]]:
    changes = {}
    for directory in sorted(
        {path.parent for path in files if path.parent.parent == backup_root}
    ):
        path = directory / "manifest.json"
        if path.is_symlink():
            raise ValueError("symlinked backup manifest")
        if not path.exists():
            continue
        original = path.read_text(encoding="utf-8")
        manifest = json.loads(original)
        for entry in manifest["files"]:
            name = entry["name"]
            if Path(name).name != name:
                raise ValueError("invalid backup file name")
            change = files.get(directory / name)
            if change is not None:
                payload = change[1].encode("utf-8")
                entry.update(
                    size=len(payload), sha256=hashlib.sha256(payload).hexdigest()
                )
        changes[path] = (original, json.dumps(manifest, ensure_ascii=False, indent=2))
    return changes


@dataclass
class Rotation:
    ring: SecretKeyRing
    checked: int = 0
    pending: int = 0
    invalid: int = 0

    def process(self, value: str) -> str:
        if not is_encrypted_secret(value):
            return value
        try:
            rotated = self.ring.rotate(value)
        except InvalidToken:
            self.invalid += 1
            return value
        self.checked += 1
        self.pending += int(rotated != value)
        return rotated

    def plan_files(self, settings: Settings) -> dict[Path, tuple[str, str]]:
        changes = {}
        for path in dict.fromkeys(_files(settings)):
            if path.is_symlink():
                raise ValueError("symlinked file")
            if not path.exists():
                continue
            original = path.read_text(encoding="utf-8")
            before = self.pending
            if path.suffix in _SESSION_STRING_SUFFIXES:
                replacement = self.process(original.strip())
            else:
                data = json.loads(original)
                if not isinstance(data, dict):
                    raise ValueError("invalid configuration")
                for entry, fields in _secret_fields(path, data):
                    if not isinstance(entry, dict):
                        raise ValueError("invalid credential entry")
                    for field in fields:
                        if field in entry:
                            entry[field] = self.process(entry[field])
                replacement = json.dumps(data, ensure_ascii=False, indent=2)
            if self.pending != before:
                changes[path] = (original, replacement)
        return changes

    def plan_totp(self, conn: Connection) -> list[dict]:
        inspector = inspect(conn)
        if not inspector.has_table("users"):
            raise ValueError("missing users table")
        if not any(
            col["name"] == "totp_secret" for col in inspector.get_columns("users")
        ):
            return []
        changes = []
        for user_id, secret in conn.execute(
            text("SELECT id, totp_secret FROM users WHERE totp_secret IS NOT NULL")
        ):
            rotated = self.process(secret)
            if rotated != secret:
                changes.append({"id": user_id, "old": secret, "new": rotated})
        return changes


def _database_url(settings: Settings, apply: bool) -> URL:
    url = make_url(settings.database_url)
    if not settings.is_sqlite:
        return url
    path = Path(url.database or "")
    if not path.is_file() or path.is_symlink() or path.stat().st_size == 0:
        raise ValueError("SQLite database missing or unsafe")
    # immutable 模式不创建 WAL/SHM。两种模式都拒绝有待合并日志的离线库。
    for suffix in ("-wal", "-journal"):
        journal = Path(str(path) + suffix)
        if journal.exists() and journal.stat().st_size:
            raise ValueError("SQLite journal pending")
    if not apply:
        return url.set(
            database=path.resolve().as_uri(),
            query={"mode": "ro", "immutable": "1", "uri": "true"},
        )
    return url.set(
        database=path.resolve().as_uri(), query={"mode": "rw", "uri": "true"}
    )


def rotate(*, apply: bool) -> Rotation:
    settings = Settings.from_environment(offline=True)
    plan = Rotation(settings.data_keyring)
    files = plan.plan_files(settings)
    manifests = _plan_backup_manifests(
        settings.resolve_session_dir() / "session_backup", files
    )
    engine = create_engine(_database_url(settings, apply), hide_parameters=True)
    try:
        with engine.begin() as conn:
            updates = plan.plan_totp(conn)
            if apply:
                for update in updates:
                    result = conn.execute(
                        text(
                            "UPDATE users SET totp_secret=:new WHERE id=:id AND totp_secret=:old"
                        ),
                        update,
                    )
                    if result.rowcount != 1:
                        raise RuntimeError("TOTP changed during rotation")
                # 先更新清单。中断后，仍使用旧密钥的文件会在重试时重新生成清单条目。
                for path, (original, replacement) in (manifests | files).items():
                    if (
                        path.is_symlink()
                        or path.read_text(encoding="utf-8") != original
                    ):
                        raise RuntimeError("file changed during rotation")
                    write_text_atomic(path, replacement)
    finally:
        engine.dispose()
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只读预检（默认）")
    mode.add_argument("--apply", action="store_true", help="预检通过后执行轮换")
    args = parser.parse_args(argv)
    try:
        plan = rotate(apply=args.apply)
    except Exception as exc:
        # 异常详情可能包含 SQL 参数、URI、路径、账号或损坏的密文。
        print(
            f"轮换失败 ({type(exc).__name__})，请检查密钥环、配置文件与数据库，保留新旧密钥后重试。",
            file=sys.stderr,
        )
        return 1
    mode_name = "apply" if args.apply else "dry-run"
    print(
        f"{mode_name}: checked={plan.checked} pending={plan.pending} rotated={plan.pending if args.apply else 0} invalid={plan.invalid}"
    )
    if plan.invalid:
        print("存在无法解密的密文，已保留原值，请保留新旧密钥并排查。", file=sys.stderr)
    return int(bool(plan.invalid))


if __name__ == "__main__":
    raise SystemExit(main())
