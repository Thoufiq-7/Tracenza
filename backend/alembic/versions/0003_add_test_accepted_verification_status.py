"""Add TEST_ACCEPTED value to verificationstatus enum for PostgreSQL deployments.

Revision ID: 0003_test_accepted_status
Revises: 0002_demo_document_runs
Create Date: 2026-12-13
"""

from alembic import op


revision = "0003_test_accepted_status"
down_revision = "0002_demo_document_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE verificationstatus ADD VALUE IF NOT EXISTS 'TEST_ACCEPTED'")


def downgrade() -> None:
    # PostgreSQL enum value removal is intentionally avoided to preserve existing audit records.
    pass
