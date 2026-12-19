from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)

from backend.core.database import Base
from backend.utils.time import utc_now_naive


class PasskeyCredential(Base):
    __tablename__ = "passkey_credentials"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # WebAuthn credential IDs are at most 1023 bytes before base64url encoding.
    credential_id = Column(String(1364), nullable=False, unique=True)
    public_key = Column(Text, nullable=False)
    sign_count = Column(BigInteger, nullable=False, default=0, server_default="0")
    name = Column(String(100), nullable=False)
    aaguid = Column(String(36), nullable=False)
    transports = Column(JSON, nullable=False, default=list)
    backup_eligible = Column(Boolean, nullable=False)
    backup_state = Column(Boolean, nullable=False)
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)
    last_used_at = Column(DateTime, nullable=True)
