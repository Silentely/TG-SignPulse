from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import os
import secrets
import stat
import time
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Optional

from cryptography.fernet import Fernet, InvalidToken

_logger = logging.getLogger("tg_signer.security")

_ENCRYPTED_PREFIX = "fernet:"
_MASKED_VALUE = "********"
SECRET_KEY_FILENAME = ".app_secret_key"

# 默认密钥提供者：由宿主应用（backend）启动时注册，避免引擎反向依赖宿主模块
_secret_key_provider = None


def register_secret_key_provider(provider) -> None:
    """注册默认密钥提供者（宿主应用注入，用于 env 缺失时的持久化密钥）。"""
    global _secret_key_provider
    _secret_key_provider = provider


class SecretKeyError(RuntimeError):
    """敏感配置加密密钥不可用。"""


def is_encrypted_secret(value: object) -> bool:
    return isinstance(value, str) and value.startswith(_ENCRYPTED_PREFIX)


def is_masked_secret(value: object) -> bool:
    return isinstance(value, str) and value.strip() == _MASKED_VALUE


def mask_secret(value: Optional[str]) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return _MASKED_VALUE
    return None


def _ensure_secret_file_permissions(secret_file: Path) -> None:
    """校验并修复 .app_secret_key 文件权限为 0o600，发现过宽权限时告警。"""
    if os.name != "posix" or not secret_file.exists() or secret_file.is_symlink():
        return
    try:
        current_mode = stat.S_IMODE(secret_file.stat().st_mode)
        if current_mode != 0o600:
            _logger.warning(
                "密钥文件 %s 权限为 %s（过宽），已自动收紧为 0o600",
                secret_file,
                oct(current_mode),
            )
            os.chmod(secret_file, 0o600)
    except OSError as exc:
        _logger.warning("无法校验或修复密钥文件 %s 权限: %s", secret_file, exc)


def _read_existing_secret_file(secret_file: Path) -> Optional[str]:
    if not secret_file.is_file():
        return None
    _ensure_secret_file_permissions(secret_file)
    try:
        existing = secret_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return existing or None


def load_or_create_secret_key(
    secret_file: Path, *, create_if_missing: bool = False
) -> str:
    """读取既有 .app_secret_key，或以 O_EXCL 0o600 原子创建（create_if_missing=True）。"""
    secret_file = Path(secret_file).expanduser()
    existing = _read_existing_secret_file(secret_file)
    if existing:
        return existing

    if not create_if_missing:
        raise SecretKeyError(
            f"未找到密钥文件 {secret_file}，且未设置 APP_SECRET_KEY。"
            "请设置 APP_SECRET_KEY 环境变量，或通过 APP_DATA_DIR 指向后端数据目录。"
        )

    from tg_signer.atomic_io import ensure_private_dir

    ensure_private_dir(secret_file.parent, 0o700)
    generated = secrets.token_urlsafe(48)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(str(secret_file), flags, 0o600)
    except FileExistsError:
        for _ in range(20):
            existing = _read_existing_secret_file(secret_file)
            if existing:
                return existing
            time.sleep(0.025)
        raise SecretKeyError(
            f"密钥文件 {secret_file} 已存在但内容为空，请检查文件状态或设置 APP_SECRET_KEY。"
        ) from None
    except OSError as exc:
        raise SecretKeyError(
            f"无法原子创建密钥文件 {secret_file}: {exc}；请设置 APP_SECRET_KEY。"
        ) from exc

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(generated)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(secret_file, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            secret_file.unlink()
        raise
    return generated


def resolve_secret_key(
    env: Optional[Mapping[str, str]] = None,
    *,
    data_dir: Optional[Path] = None,
    workdir: Optional[Path] = None,
    create_if_missing: bool = False,
) -> str:
    """统一解析 APP_SECRET_KEY（环境变量 > 统一数据目录 .app_secret_key）。"""
    env_map = env if env is not None else os.environ
    env_secret = str(env_map.get("APP_SECRET_KEY") or "").strip()
    if env_secret:
        return env_secret

    env_data_dir = str(
        env_map.get("APP_DATA_DIR") or env_map.get("TG_SIGNER_DATA_DIR") or ""
    ).strip()

    if create_if_missing:
        target_dir = (
            Path(data_dir).expanduser()
            if data_dir is not None
            else (Path(env_data_dir).expanduser() if env_data_dir else None)
        )
        if target_dir is None:
            raise SecretKeyError(
                "未设置 APP_SECRET_KEY 且未提供数据目录，无法引导生成 .app_secret_key。"
            )
        return load_or_create_secret_key(
            target_dir / SECRET_KEY_FILENAME, create_if_missing=True
        )

    candidates: list[Path] = []
    if data_dir is not None:
        candidates.append(Path(data_dir).expanduser() / SECRET_KEY_FILENAME)
    if env_data_dir:
        candidates.append(Path(env_data_dir).expanduser() / SECRET_KEY_FILENAME)
    if workdir is not None:
        resolved_workdir = Path(workdir).expanduser()
        candidates.append(resolved_workdir.parent / SECRET_KEY_FILENAME)
        candidates.append(resolved_workdir / SECRET_KEY_FILENAME)
    if not data_dir and not env_data_dir:
        candidates.append(Path("/data") / SECRET_KEY_FILENAME)

    seen: set[Path] = set()
    ordered: list[Path] = []
    for candidate in candidates:
        key_path = candidate.resolve(strict=False)
        if key_path in seen:
            continue
        seen.add(key_path)
        ordered.append(candidate)

    for candidate in ordered:
        if candidate.is_file():
            return load_or_create_secret_key(candidate, create_if_missing=False)

    searched = ", ".join(str(p) for p in ordered) if ordered else "(none)"
    raise SecretKeyError(
        "APP_SECRET_KEY 未设置，且未在以下路径找到 .app_secret_key: "
        f"{searched}。请设置 APP_SECRET_KEY 环境变量，或设置 APP_DATA_DIR 指向后端数据目录。"
    )


def _read_app_secret_key() -> str:
    secret = os.getenv("APP_SECRET_KEY", "").strip()
    if secret:
        return secret

    if _secret_key_provider is not None:
        try:
            secret = _secret_key_provider()
        except SecretKeyError:
            raise
        except Exception:
            secret = ""

    if not isinstance(secret, str) or not secret.strip():
        raise SecretKeyError(
            "APP_SECRET_KEY is required to encrypt sensitive local configuration."
        )
    return secret.strip()


@lru_cache(maxsize=8)
def _fernet_for_secret(secret: str) -> Fernet:
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def get_fernet() -> Fernet:
    return _fernet_for_secret(_read_app_secret_key())


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    if not value:
        return value
    if is_encrypted_secret(value):
        # 验证前缀字符串确实可解密，防止伪造前缀绕过加密
        try:
            token = value[len(_ENCRYPTED_PREFIX) :]
            get_fernet().decrypt(token.encode("ascii"))
            return value  # 已正确加密，直接返回
        except InvalidToken:
            pass  # 伪造前缀，重新加密
    token = get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"{_ENCRYPTED_PREFIX}{token}"


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    if not is_encrypted_secret(value):
        return value
    try:
        token = value[len(_ENCRYPTED_PREFIX) :]
        return get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise InvalidToken(
            "Failed to decrypt secret value (wrong APP_SECRET_KEY or corrupted data)"
        )
