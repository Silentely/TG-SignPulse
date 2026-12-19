#!/usr/bin/env python3
"""重置指定用户的 Passkey。用法：python -m scripts.reset_user_passkeys <username>"""

from __future__ import annotations

import argparse

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.auth import get_user_by_username, revoke_user_tokens
from backend.core.database import get_session_local
from backend.services import passkeys


def _reset(db: Session, username: str) -> bool:
    with passkeys.protect_database(db):
        user = get_user_by_username(db, username)
        if user is None:
            return False

        user_id = user.id
        user = passkeys.lock_user(db, user_id)
        passkeys.delete_user_passkeys(db, user_id)
        # 服务进程使用新 token_epoch 拒绝旧注册挑战，未消费的挑战按 TTL 过期。
        revoke_user_tokens(db, user)
    return True


def reset_passkeys_for_user(username: str, db: Session | None = None) -> bool:
    if db is not None:
        return _reset(db, username)
    with get_session_local()() as session:
        return _reset(session, username)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="清除指定用户的全部 Passkey 并吊销 JWT"
    )
    parser.add_argument("username")
    username = parser.parse_args().username.strip()
    if not username:
        parser.error("用户名不能为空")
    try:
        found = reset_passkeys_for_user(username)
    except (passkeys.PasskeyDatabaseError, SQLAlchemyError):
        print("重置 Passkey 失败")
        return 1
    if not found:
        print("未找到指定用户")
        return 1
    print("已清除该用户的全部 Passkey 并吊销 JWT")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
