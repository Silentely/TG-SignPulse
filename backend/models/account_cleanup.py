"""Durable request claims for explicit account cleanup operations."""

from sqlalchemy import Column, DateTime, Integer, String, Text

from backend.core.database import Base


class AccountCleanupReceipt(Base):
    __tablename__ = "account_cleanup_receipts"

    request_id = Column(String(36), primary_key=True)
    user_id = Column(Integer, nullable=False, index=True)
    items_json = Column(Text, nullable=False)
    results_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
