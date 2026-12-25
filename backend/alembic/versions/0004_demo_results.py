"""Server-side storage for public demo results.

Revision ID: 0004_demo_results
Revises: 0003_enterprise_hardening
Create Date: 2026-12-25 00:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_demo_results"
down_revision = "0003_enterprise_hardening"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "demo_results",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index("ix_demo_results_expires_at", "demo_results", ["expires_at"], unique=False)


def downgrade() -> None:
    op.drop_table("demo_results")
