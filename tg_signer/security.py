from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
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
DEFAULT_SECRET_KEY_ID = "default"
_KEY_ID_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,32}")
_MAX_PREVIOUS_KEYS = 8

# 默认密钥提供者：由宿主应用（backend）启动时注册，避免引擎反向依赖宿主模块
_secret_key_provider = None
_secret_env_provider = None


def register_secret_key_provider(provider, *, env_provider=None) -> None:
    """注册默认密钥提供者（宿主应用注入，用于 env 缺失时的持久化密钥）。"""
    global _secret_key_provider, _secret_env_provider
    _secret_key_provider = provider
    _secret_env_provider = env_provider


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


def _unique_keys(pairs: list[tuple[str, str]]) -> dict[str, str]:
    keys = dict(pairs)
    if len(keys) != len(pairs):
        raise ValueError("duplicate key ID")
    return keys


class SecretKeyRing:
    """当前数据密钥用于写入，历史数据密钥仅用于解密。"""

    def __init__(self, secret: str, key_id: str, previous: dict[str, str]) -> None:
        self.key_id = key_id
        self._keys = {key_id: secret, **previous}

    @property
    def secrets(self) -> tuple[str, ...]:
        """兼容没有密钥 ID 的密文，按当前、历史密钥顺序尝试。"""
        return tuple(dict.fromkeys(self._keys.values()))

    def encrypt(self, plaintext: str) -> str:
        token = (
            _fernet_for_secret(self._keys[self.key_id])
            .encrypt(plaintext.encode("utf-8"))
            .decode("ascii")
        )
        return f"{_ENCRYPTED_PREFIX}{self.key_id}:{token}"

    def decrypt(self, value: str) -> str:
        payload = value.removeprefix(_ENCRYPTED_PREFIX)
        key_id, separator, token = payload.partition(":")
        if separator:
            if ":" in token:
                raise InvalidToken("Invalid APP_SECRET_KEY envelope")
            secret = self._keys.get(key_id)
            candidates = (secret,) if secret is not None else ()
        else:
            token = payload
            candidates = self.secrets

        try:
            data = token.encode("ascii")
            for secret in candidates:
                try:
                    return _fernet_for_secret(secret).decrypt(data).decode("utf-8")
                except InvalidToken:
                    continue
        except UnicodeError:
            pass
        raise InvalidToken(
            "Failed to decrypt secret value (wrong APP_SECRET_KEY, unknown key ID or corrupted data)"
        )

    def rotate(self, value: str) -> str:
        """验证已有密文并按需更新到当前 ID，保留已更新密文的原始字节。"""
        plaintext = self.decrypt(value)
        if value.startswith(f"{_ENCRYPTED_PREFIX}{self.key_id}:"):
            return value
        return self.encrypt(plaintext)


@lru_cache(maxsize=8)
def _parse_keyring(secret: str, key_id: str, previous_json: str) -> SecretKeyRing:
    if not secret:
        raise SecretKeyError("APP_SECRET_KEY is required")
    if not _KEY_ID_PATTERN.fullmatch(key_id):
        raise SecretKeyError("APP_SECRET_KEY_ID must match [a-zA-Z0-9_-]{1,32}")
    try:
        previous = json.loads(previous_json, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise SecretKeyError(
            "APP_SECRET_KEY_PREVIOUS must be a JSON object with unique key IDs"
        ) from None
    if not isinstance(previous, dict) or len(previous) > _MAX_PREVIOUS_KEYS:
        raise SecretKeyError(
            "APP_SECRET_KEY_PREVIOUS must map up to 8 key IDs to secrets"
        )
    if key_id in previous or any(
        not _KEY_ID_PATTERN.fullmatch(name)
        or not isinstance(value, str)
        or not value.strip()
        for name, value in previous.items()
    ):
        raise SecretKeyError(
            "APP_SECRET_KEY_PREVIOUS contains an invalid ID, the current ID or an empty secret"
        )
    return SecretKeyRing(
        secret, key_id, {name: value.strip() for name, value in previous.items()}
    )


def get_secret_keyring(
    secret: Optional[str] = None, *, env: Optional[Mapping[str, str]] = None
) -> SecretKeyRing:
    if env is None:
        env = _secret_env_provider() if _secret_env_provider is not None else os.environ
    return _parse_keyring(
        secret.strip()
        if secret is not None
        else (env.get("APP_SECRET_KEY", "").strip() or _read_app_secret_key()),
        env.get("APP_SECRET_KEY_ID", "").strip() or DEFAULT_SECRET_KEY_ID,
        env.get("APP_SECRET_KEY_PREVIOUS", "").strip() or "{}",
    )


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = str(value)
    if not value:
        return value
    keyring = get_secret_keyring()
    if is_encrypted_secret(value):
        # 验证前缀字符串确实可解密，防止伪造前缀绕过加密。
        try:
            keyring.decrypt(value)
            return value
        except InvalidToken:
            pass
    return keyring.encrypt(value)


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = str(value)
    if not is_encrypted_secret(value):
        return value
    return get_secret_keyring().decrypt(value)
