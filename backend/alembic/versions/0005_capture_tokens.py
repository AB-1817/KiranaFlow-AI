"""Single-use live capture tokens.

Revision ID: 0005_capture_tokens
Revises: 0004_demo_results
Create Date: 2026-12-25 00:00:01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_capture_tokens"
down_revision = "0004_demo_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "used_capture_tokens",
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("nonce"),
    )


def downgrade() -> None:
    op.drop_table("used_capture_tokens")
