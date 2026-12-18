from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, String, Text

from backend.core.database import Base
from backend.utils.time import utc_now_naive


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    # TOTP 密钥以 fernet: 密文落盘（兼容旧版明文，校验成功后透明迁移）
    totp_secret = Column(Text, nullable=True)
    # 一次性恢复码哈希记录（JSON：[{salt, hash}]），不保存明文
    totp_recovery_codes = Column(Text, nullable=True)
    # 令牌世代号：改密码/主动登出自增，使此前签发的 JWT 立即失效（吊销）
    token_epoch = Column(Integer, default=1, nullable=False, server_default="1")
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)
