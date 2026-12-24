"""Phase 3 Task 4: 密码哈希升级至 Argon2id 与透明 bcrypt 迁移测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

import bcrypt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.core.auth import authenticate_user
from backend.core.database import Base
from backend.models.user import User


def _make_memory_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return SessionLocal()


def test_new_hash_uses_argon2id_and_verifies():
    """新生成的密码哈希必须默认使用 $argon2id$ 并正确校验。"""
    from backend.core.security import (
        hash_password,
        needs_password_rehash,
        verify_password,
    )

    hashed = hash_password("MyStrongP@ssw0rd!")
    assert hashed.startswith("$argon2id$")
    assert verify_password("MyStrongP@ssw0rd!", hashed) is True
    assert verify_password("WrongPassword!", hashed) is False
    assert needs_password_rehash(hashed) is False


def test_legacy_bcrypt_verifies_and_flags_rehash_while_wrong_password_never_mutates():
    """历史 bcrypt 密文应兼容校验并标记 needs_rehash，错误密码绝不改库。"""
    from backend.core.security import (
        needs_password_rehash,
        rehash_user_password_if_needed,
        verify_password,
    )

    legacy_hash = bcrypt.hashpw(b"legacy-secret-123", bcrypt.gensalt()).decode("utf-8")
    assert legacy_hash.startswith("$2")
    assert verify_password("legacy-secret-123", legacy_hash) is True
    assert verify_password("wrong-secret", legacy_hash) is False
    assert needs_password_rehash(legacy_hash) is True

    db = _make_memory_db()
    try:
        user = User(username="alice", password_hash=legacy_hash)
        db.add(user)
        db.commit()
        db.refresh(user)

        # 错误密码认证：返回 None，且数据库 password_hash 不变
        assert authenticate_user(db, "alice", "wrong-secret") is None
        db.refresh(user)
        assert user.password_hash == legacy_hash

        # 显式传入错误密码调用 rehash_user_password_if_needed 也不会修改
        user_mock = MagicMock()
        user_mock.password_hash = legacy_hash
        assert (
            rehash_user_password_if_needed(
                db, user_mock, "wrong-secret", verify_first=True
            )
            is False
        )
        assert user_mock.password_hash == legacy_hash
    finally:
        db.close()


def test_login_and_user_password_verify_transparently_migrate_password_hash():
    """正确密码通过 authenticate_user 校验后，user.password_hash 应透明升级为 $argon2id$。"""
    from backend.core.security import verify_password

    legacy_hash = bcrypt.hashpw(b"migrate-me-2026", bcrypt.gensalt()).decode("utf-8")
    db = _make_memory_db()
    try:
        user = User(username="bob", password_hash=legacy_hash)
        db.add(user)
        db.commit()
        db.refresh(user)

        authed = authenticate_user(db, "bob", "migrate-me-2026")
        assert authed is not None
        db.refresh(user)
        assert user.password_hash.startswith("$argon2id$")
        assert verify_password("migrate-me-2026", user.password_hash) is True
        assert verify_password("other-pass", user.password_hash) is False
    finally:
        db.close()


def test_over_72_byte_password_behavior_pinned_for_argon2_and_legacy_bcrypt():
    """固定 >72 字节密码策略：Argon2id 完整校验不截断；历史 bcrypt 显式拒绝 >72 字节不静默截断。"""
    from backend.core.security import hash_password, verify_password

    prefix_72 = "a" * 72
    pwd_a = prefix_72 + "-tail-A"
    pwd_b = prefix_72 + "-tail-B"

    # Argon2id 完整支持 >72 字节并精确区分尾部差异
    argon_hash = hash_password(pwd_a)
    assert argon_hash.startswith("$argon2id$")
    assert verify_password(pwd_a, argon_hash) is True
    assert verify_password(pwd_b, argon_hash) is False
    assert verify_password(prefix_72, argon_hash) is False

    # 历史 bcrypt 对 >72 字节明文显式返回 False（避免 bcrypt 5.0 ValueError 与静默截断碰撞）
    legacy_bcrypt_72 = bcrypt.hashpw(
        prefix_72.encode("utf-8"), bcrypt.gensalt()
    ).decode("utf-8")
    assert verify_password(prefix_72, legacy_bcrypt_72) is True
    assert verify_password(pwd_a, legacy_bcrypt_72) is False
