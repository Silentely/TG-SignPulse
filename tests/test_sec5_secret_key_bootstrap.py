"""SEC-5 .app_secret_key 原子引导、权限修复与 backend/CLI 路径统一回归测试。"""

from __future__ import annotations

import logging
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tg_signer import security as security_mod
from tg_signer.security import (
    SecretKeyError,
    decrypt_secret,
    encrypt_secret,
    register_secret_key_provider,
)


@pytest.fixture(autouse=True)
def _restore_secret_provider():
    previous = security_mod._secret_key_provider
    previous_env = security_mod._secret_env_provider
    try:
        yield
    finally:
        security_mod._secret_key_provider = previous
        security_mod._secret_env_provider = previous_env


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_concurrent_first_boot_creates_single_0600_secret_key(tmp_path: Path):
    from tg_signer.security import load_or_create_secret_key

    secret_file = tmp_path / "data" / ".app_secret_key"
    old_umask = os.umask(0o022) if os.name == "posix" else None
    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(
                pool.map(
                    lambda _: load_or_create_secret_key(
                        secret_file, create_if_missing=True
                    ),
                    range(12),
                )
            )
    finally:
        if old_umask is not None:
            os.umask(old_umask)

    assert len(set(results)) == 1
    assert results[0] == secret_file.read_text(encoding="utf-8").strip()
    if os.name == "posix":
        assert _mode(secret_file) == 0o600


def test_legacy_0644_secret_key_is_repaired_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    from tg_signer.security import load_or_create_secret_key

    secret_file = tmp_path / ".app_secret_key"
    secret_file.write_text("legacy-secret-key-value", encoding="utf-8")
    if os.name == "posix":
        os.chmod(secret_file, 0o644)

    with caplog.at_level(logging.WARNING):
        key = load_or_create_secret_key(secret_file, create_if_missing=False)

    assert key == "legacy-secret-key-value"
    if os.name == "posix":
        assert _mode(secret_file) == 0o600
        assert any(
            "0o600" in rec.message or "权限" in rec.message for rec in caplog.records
        )


def test_backend_and_cli_share_same_key_and_decrypt_session_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from backend.core.config import get_default_secret_key
    from tg_signer.cli.signer import _register_cli_secret_key

    data_dir = tmp_path / "shared_data"
    workdir = data_dir / ".signer"
    workdir.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_DATA_DIR", str(data_dir))

    # Backend bootstraps key in data_dir/.app_secret_key
    backend_key = get_default_secret_key({"APP_DATA_DIR": str(data_dir)})
    register_secret_key_provider(lambda: backend_key)
    encrypted = encrypt_secret("1BVtsOHwBu-sample-session-string")
    assert encrypted is not None and encrypted.startswith("fernet:")

    # CLI registers provider using the same APP_DATA_DIR / workdir
    _register_cli_secret_key(str(workdir))
    decrypted = decrypt_secret(encrypted)
    assert decrypted == "1BVtsOHwBu-sample-session-string"
    # CLI must not create a second divergent key in workdir
    assert not (workdir / ".app_secret_key").exists()


def test_cli_fails_closed_when_secret_key_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tg_signer.cli.signer import _register_cli_secret_key

    isolated_data = tmp_path / "empty_data"
    isolated_workdir = isolated_data / ".signer"
    isolated_workdir.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    monkeypatch.setenv("APP_DATA_DIR", str(isolated_data))

    _register_cli_secret_key(str(isolated_workdir))
    with pytest.raises(SecretKeyError, match="APP_SECRET_KEY"):
        encrypt_secret("must-fail-closed")

    assert not (isolated_data / ".app_secret_key").exists()
    assert not (isolated_workdir / ".app_secret_key").exists()
