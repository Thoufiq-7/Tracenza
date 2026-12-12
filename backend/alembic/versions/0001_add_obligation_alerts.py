"""Add persisted obligation_alerts table for alert durability and sweep deduplication.

Revision ID: 0001_obligation_alerts
Revises:
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa


revision = "0001_obligation_alerts"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "obligation_alerts" not in inspector.get_table_names():
        op.create_table(
            "obligation_alerts",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("dedupe_key", sa.String(length=255), nullable=False),
            sa.Column("obligation_id", sa.String(length=128), nullable=False),
            sa.Column("application_id", sa.Uuid(), sa.ForeignKey("applications.id"), nullable=False),
            sa.Column("application_number", sa.String(length=64), nullable=False),
            sa.Column("institution_name", sa.String(length=255), nullable=False),
            sa.Column("obligation_type", sa.String(length=64), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("due_date", sa.String(length=32), nullable=False),
            sa.Column("handbook_reference", sa.String(length=255), nullable=True),
            sa.Column("channels", sa.JSON(), nullable=False),
            sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("dedupe_key"),
        )
        op.create_index("ix_obligation_alerts_dedupe_key", "obligation_alerts", ["dedupe_key"], unique=True)
        op.create_index("ix_obligation_alerts_obligation_id", "obligation_alerts", ["obligation_id"], unique=False)
        op.create_index("ix_obligation_alerts_application_id", "obligation_alerts", ["application_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_obligation_alerts_application_id", table_name="obligation_alerts")
    op.drop_index("ix_obligation_alerts_obligation_id", table_name="obligation_alerts")
    op.drop_index("ix_obligation_alerts_dedupe_key", table_name="obligation_alerts")
    op.drop_table("obligation_alerts")
