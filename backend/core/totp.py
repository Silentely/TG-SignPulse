"""TOTP 密钥静态加密与一次性恢复码工具。

- 密钥落盘复用 ``tg_signer.security.encrypt_secret/decrypt_secret``（``fernet:`` 前缀），
  旧版明文密钥保持可读，校验成功后由调用方透明迁移。
- 恢复码只保存带随机 salt 的 HMAC-SHA256 摘要，使用 ``hmac.compare_digest`` 常量时间比较；
  消费通过数据库 CAS 更新保证单次有效、并发不重用。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Dict, List, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.models.user import User
from tg_signer.security import decrypt_secret, encrypt_secret, is_encrypted_secret

logger = logging.getLogger("backend.totp")

# 无歧义字符集：去掉 I/O/0/1，便于手抄
RECOVERY_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RECOVERY_CODE_COUNT = 8
RECOVERY_CODE_LENGTH = 8
_RECOVERY_SALT_BYTES = 16
_RECOVERY_CONSUME_RETRIES = 5
_RECOVERY_SEPARATORS_RE = re.compile(r"[\s-]+")


class TotpSecretError(RuntimeError):
    """TOTP 密钥加解密失败（APP_SECRET_KEY 缺失或不匹配）。"""


def is_legacy_plaintext_totp_secret(stored: Optional[str]) -> bool:
    """是否为尚未加密的旧版明文 TOTP 密钥。"""
    return isinstance(stored, str) and bool(stored) and not is_encrypted_secret(stored)


def encrypt_totp_secret(secret: str) -> str:
    """把 TOTP 密钥加密为可落盘密文。"""
    if not isinstance(secret, str) or not secret:
        raise TotpSecretError("TOTP secret is empty")
    try:
        encrypted = encrypt_secret(secret)
    except Exception as exc:
        raise TotpSecretError("TOTP secret encryption failed") from exc
    if not encrypted:
        raise TotpSecretError("TOTP secret encryption failed")
    return encrypted


def decrypt_totp_secret(stored: Optional[str]) -> Optional[str]:
    """读取落盘 TOTP 密钥；兼容旧明文，密文解密失败时抛出 TotpSecretError。"""
    if stored is None:
        return None
    if not isinstance(stored, str):
        stored = str(stored)
    if not stored:
        return None
    if not is_encrypted_secret(stored):
        return stored
    try:
        decrypted = decrypt_secret(stored)
    except Exception as exc:
        raise TotpSecretError("TOTP secret decryption failed") from exc
    return decrypted or None


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> List[str]:
    """生成带分隔符的一次性恢复码（默认 8 个，XXXX-XXXX）。"""
    codes: List[str] = []
    seen: set[str] = set()
    while len(codes) < count:
        raw = "".join(
            secrets.choice(RECOVERY_CODE_ALPHABET) for _ in range(RECOVERY_CODE_LENGTH)
        )
        code = f"{raw[:4]}-{raw[4:]}"
        if code in seen:
            continue
        seen.add(code)
        codes.append(code)
    return codes


def normalize_recovery_code(value: str) -> str:
    """归一化恢复码输入：去除空白与连字符并转大写。"""
    if not isinstance(value, str):
        return ""
    return _RECOVERY_SEPARATORS_RE.sub("", value).upper()


def parse_recovery_code(value: object) -> Optional[str]:
    """校验并返回归一化后的恢复码；格式不合法返回 None。"""
    if not isinstance(value, str):
        return None
    normalized = normalize_recovery_code(value)
    if len(normalized) != RECOVERY_CODE_LENGTH:
        return None
    if any(ch not in RECOVERY_CODE_ALPHABET for ch in normalized):
        return None
    return normalized


def _hash_recovery_code(normalized: str, salt: bytes) -> str:
    return hmac.new(salt, normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def build_recovery_records(codes: List[str]) -> List[Dict[str, str]]:
    """把明文恢复码转换为带随机 salt 的哈希记录（不可逆）。"""
    records: List[Dict[str, str]] = []
    for code in codes:
        normalized = parse_recovery_code(code)
        if normalized is None:
            raise ValueError("Invalid recovery code")
        salt = secrets.token_bytes(_RECOVERY_SALT_BYTES)
        records.append(
            {"salt": salt.hex(), "hash": _hash_recovery_code(normalized, salt)}
        )
    return records


def serialize_recovery_records(records: List[Dict[str, str]]) -> str:
    return json.dumps(records, separators=(",", ":"), sort_keys=True)


def parse_recovery_records(stored: Optional[str]) -> List[Dict[str, str]]:
    """解析库内恢复码哈希 JSON；损坏或非法条目静默忽略，不抛异常。"""
    if not stored or not isinstance(stored, str):
        return []
    try:
        data = json.loads(stored)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    records: List[Dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        salt_hex = item.get("salt")
        digest = item.get("hash")
        if not isinstance(salt_hex, str) or not isinstance(digest, str):
            continue
        if len(digest) != 64:
            continue
        try:
            salt = bytes.fromhex(salt_hex)
            int(digest, 16)
        except ValueError:
            continue
        if len(salt) < 8:
            continue
        records.append({"salt": salt_hex.lower(), "hash": digest.lower()})
    return records


def recovery_codes_remaining(stored: Optional[str]) -> int:
    """返回库内仍可用的恢复码数量；损坏数据按 0 处理。"""
    return len(parse_recovery_records(stored))


def _find_matching_index(
    normalized_code: str, records: List[Dict[str, str]]
) -> Optional[int]:
    """常量时间遍历全部记录，返回首个匹配下标（不提前退出）。"""
    matched: Optional[int] = None
    for index, record in enumerate(records):
        try:
            salt = bytes.fromhex(record["salt"])
            expected = record["hash"]
        except (KeyError, ValueError):
            continue
        actual = _hash_recovery_code(normalized_code, salt)
        if hmac.compare_digest(actual, expected) and matched is None:
            matched = index
    return matched


def verify_recovery_code(raw_code: object, stored: Optional[str]) -> bool:
    """仅校验恢复码是否匹配（不消费，用于测试或预检查）。"""
    normalized = parse_recovery_code(raw_code)
    if normalized is None:
        return False
    return _find_matching_index(normalized, parse_recovery_records(stored)) is not None


def consume_recovery_code(db: Session, user_id: int, raw_code: object) -> bool:
    """原子消费一枚恢复码：单次有效，并发请求不会复用同一枚码。"""
    normalized = parse_recovery_code(raw_code)
    if normalized is None:
        return False

    for attempt in range(_RECOVERY_CONSUME_RETRIES):
        try:
            stored = db.execute(
                select(User.totp_recovery_codes).where(User.id == user_id)
            ).scalar_one_or_none()
            records = parse_recovery_records(stored)
            if not records:
                return False
            index = _find_matching_index(normalized, records)
            if index is None:
                return False
            remaining = records[:index] + records[index + 1 :]
            result = db.execute(
                update(User)
                .where(User.id == user_id, User.totp_recovery_codes == stored)
                .values(totp_recovery_codes=serialize_recovery_records(remaining))
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 1:
                db.commit()
                return True
            # 其他并发请求已修改恢复码列表：回滚后重新读取并再次校验
            db.rollback()
        except OperationalError:
            logger.warning("恢复码消费遇到数据库锁冲突，重试 user_id=%s", user_id)
            db.rollback()
            time.sleep(0.01 * (attempt + 1))
    return False


def migrate_legacy_totp_secret(db: Session, user: User, plaintext_secret: str) -> bool:
    """在校验成功后把旧版明文密钥透明迁移为密文；失败不影响本次登录。"""
    if not is_legacy_plaintext_totp_secret(plaintext_secret):
        return False
    user_id = user.id
    try:
        result = db.execute(
            update(User)
            .where(User.id == user_id, User.totp_secret == plaintext_secret)
            .values(totp_secret=encrypt_totp_secret(plaintext_secret))
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.rollback()
            return False
        db.commit()
        return True
    except Exception:
        logger.warning(
            "旧明文 TOTP 密钥迁移失败，保留原值 user_id=%s",
            user_id,
        )
        try:
            db.rollback()
        except Exception:
            pass
        return False
