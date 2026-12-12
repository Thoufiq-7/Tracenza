"""Add demo_document_runs table for tracking R2-backed demo verifications.

Revision ID: 0002_demo_document_runs
Revises: 0001_obligation_alerts
Create Date: 2026-12-11
"""

from alembic import op
import sqlalchemy as sa


revision = "0002_demo_document_runs"
down_revision = "0001_obligation_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "demo_document_runs" not in inspector.get_table_names():
        op.create_table(
            "demo_document_runs",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("demo_document_id", sa.String(length=64), nullable=False),
            sa.Column("institution_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("application_id", sa.Uuid(), sa.ForeignKey("applications.id"), nullable=False),
            sa.Column("document_id", sa.Uuid(), sa.ForeignKey("documents.id"), nullable=True),
            sa.Column("document_name", sa.String(length=255), nullable=False),
            sa.Column("category", sa.String(length=64), nullable=False),
            sa.Column("object_key", sa.String(length=512), nullable=False),
            sa.Column("file_type", sa.String(length=128), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("verification_outcome", sa.String(length=32), nullable=False),
            sa.Column("error_message", sa.String(length=512), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_demo_document_runs_demo_document_id", "demo_document_runs", ["demo_document_id"], unique=False)
        op.create_index("ix_demo_document_runs_institution_id", "demo_document_runs", ["institution_id"], unique=False)
        op.create_index("ix_demo_document_runs_application_id", "demo_document_runs", ["application_id"], unique=False)
        op.create_index("ix_demo_document_runs_document_id", "demo_document_runs", ["document_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_demo_document_runs_document_id", table_name="demo_document_runs")
    op.drop_index("ix_demo_document_runs_application_id", table_name="demo_document_runs")
    op.drop_index("ix_demo_document_runs_institution_id", table_name="demo_document_runs")
    op.drop_index("ix_demo_document_runs_demo_document_id", table_name="demo_document_runs")
    op.drop_table("demo_document_runs")
