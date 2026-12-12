"""PostgreSQL metadata model tracking per-tenant Cloudflare R2 demo document verification runs."""

import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Uuid

from app.core.database import Base


class DemoDocumentRun(Base):
    __tablename__ = "demo_document_runs"

    id = Column(Uuid, primary_key=True, default=uuid.uuid4)
    demo_document_id = Column(String(64), nullable=False, index=True)
    institution_id = Column(Uuid, ForeignKey("users.id"), nullable=False, index=True)
    application_id = Column(Uuid, ForeignKey("applications.id"), nullable=False, index=True)
    document_id = Column(Uuid, ForeignKey("documents.id"), nullable=True, index=True)
    document_name = Column(String(255), nullable=False)
    category = Column(String(64), nullable=False)
    object_key = Column(String(512), nullable=False)
    file_type = Column(String(128), nullable=False)
    file_size = Column(Integer, default=0, nullable=False)
    status = Column(String(32), default="pending", nullable=False)
    verification_outcome = Column(String(32), default="pending", nullable=False)
    error_message = Column(String(512), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
