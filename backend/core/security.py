from __future__ import annotations

import logging
from typing import Any

import bcrypt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

logger = logging.getLogger("backend.security")

# 默认使用 OWASP 推荐的 Argon2id 参数（argon2-cffi 默认即 Type.ID）
_ARGON2_HASHER = PasswordHasher()

# 历史 bcrypt 密码最大字节数限制（bcrypt 5.0.0 对 >72 字节直接抛 ValueError；
# 本模块对历史 bcrypt 密文采用显式拒绝策略，绝不静默截断，避免不同超长密码碰撞）。
_BCRYPT_MAX_BYTES = 72


def _is_argon2_hash(hashed_password: str) -> bool:
    return isinstance(hashed_password, str) and hashed_password.startswith("$argon2")


def _is_bcrypt_hash(hashed_password: str) -> bool:
    return isinstance(hashed_password, str) and hashed_password.startswith(
        ("$2a$", "$2b$", "$2y$")
    )


def hash_password(password: str) -> str:
    """使用 Argon2id 对密码进行哈希（默认生成 $argon2id$ 密文，完整支持任意长度密码）。"""
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    return _ARGON2_HASHER.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """校验密码，兼容 Argon2id 与历史 bcrypt 密文。"""
    if (
        not isinstance(plain_password, str)
        or not isinstance(hashed_password, str)
        or not hashed_password
    ):
        return False

    if _is_argon2_hash(hashed_password):
        try:
            return bool(_ARGON2_HASHER.verify(hashed_password, plain_password))
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            return False

    if _is_bcrypt_hash(hashed_password):
        plain_bytes = plain_password.encode("utf-8")
        if len(plain_bytes) > _BCRYPT_MAX_BYTES:
            logger.warning(
                "拒绝超过 %d 字节的明文用于历史 bcrypt 密文校验（不静默截断）",
                _BCRYPT_MAX_BYTES,
            )
            return False
        try:
            return bcrypt.checkpw(plain_bytes, hashed_password.encode("utf-8"))
        except ValueError:
            return False

    return False


def needs_password_rehash(hashed_password: str) -> bool:
    """判断给定密文是否需要透明升级为最新 Argon2id 哈希。"""
    if not isinstance(hashed_password, str) or not hashed_password:
        return False
    if _is_bcrypt_hash(hashed_password):
        return True
    if _is_argon2_hash(hashed_password):
        try:
            return bool(_ARGON2_HASHER.check_needs_rehash(hashed_password))
        except InvalidHashError:
            return False
    return False


def rehash_user_password_if_needed(
    db: Any,
    user: Any,
    plain_password: str,
    *,
    verify_first: bool = False,
) -> bool:
    """若用户仍为历史 bcrypt 或旧参数 Argon2 密文，则透明升级 `user.password_hash`。

    并发写库失败或数据库异常不会阻断已成功的认证流程。
    """
    current_hash = getattr(user, "password_hash", None)
    if not current_hash or not needs_password_rehash(current_hash):
        return False

    if verify_first and not verify_password(plain_password, current_hash):
        return False

    try:
        new_hash = hash_password(plain_password)
        user.password_hash = new_hash
        if db is not None:
            db.commit()
        return True
    except Exception as exc:
        logger.warning(
            "透明升级用户密码哈希失败（不影响本次认证）: %s", type(exc).__name__
        )
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        return False
