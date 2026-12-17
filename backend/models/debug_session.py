from sqlalchemy import JSON, BigInteger, Column, Float, Integer, String

from backend.core.database import Base


class DebugSessionModel(Base):
    __tablename__ = "flow_debug_sessions"

    id = Column(String(32), primary_key=True)
    owner_id = Column(Integer, nullable=False)
    account_name = Column(String(128), nullable=False)
    account_storage_id = Column(String(128), nullable=False)
    telegram_user_id = Column(BigInteger, nullable=True)
    # 可空唯一键同时支持 SQLite 和 PostgreSQL。结束后释放账号槽位。
    active_account = Column(String(128), nullable=True, unique=True)
    chat_id = Column(BigInteger, nullable=False)
    target_username = Column(String(32), nullable=True)
    status = Column(String(16), nullable=False)
    version = Column(Integer, nullable=False)
    next_index = Column(Integer, nullable=False)
    expires_at = Column(Float, nullable=False, index=True)
    claim_deadline = Column(Float, nullable=True, index=True)
    actions = Column(JSON, nullable=False)
    checkpoint = Column(JSON, nullable=False)
    last_result = Column(JSON, nullable=True)
