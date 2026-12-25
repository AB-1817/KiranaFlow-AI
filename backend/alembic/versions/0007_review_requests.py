"""Applicant review requests.

Revision ID: 0007_review_requests
Revises: 0006_operator_security
Create Date: 2026-12-25 00:00:03
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_review_requests"
down_revision = "0006_operator_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_requests",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assessment_id", sa.String(length=64), nullable=False),
        sa.Column("contact_encrypted", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_review_tenant_status", "review_requests", ["tenant_id", "status"])


def downgrade() -> None:
    op.drop_table("review_requests")
