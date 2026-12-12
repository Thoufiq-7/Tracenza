"""Persisted obligation alert dispatch records for durability and sweep deduplication."""

import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, ForeignKey, JSON, String, Uuid

from app.core.database import Base


class ObligationAlert(Base):
    __tablename__ = "obligation_alerts"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    dedupe_key = Column(String(255), unique=True, nullable=False, index=True)
    obligation_id = Column(String(128), nullable=False, index=True)
    application_id = Column(Uuid, ForeignKey("applications.id"), nullable=False, index=True)
    application_number = Column(String(64), nullable=False)
    institution_name = Column(String(255), nullable=False)
    obligation_type = Column(String(64), nullable=False)
    title = Column(String(255), nullable=False)
    status = Column(String(32), nullable=False)
    due_date = Column(String(32), nullable=False)
    handbook_reference = Column(String(255), nullable=True)
    channels = Column(JSON, default=dict, nullable=False)
    dispatched_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
