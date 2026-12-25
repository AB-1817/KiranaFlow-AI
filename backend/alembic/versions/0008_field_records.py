"""Verified field records for measuring accuracy.

Revision ID: 0008_field_records
Revises: 0007_review_requests
Create Date: 2026-12-25 00:00:04
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_field_records"
down_revision = "0007_review_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "field_records",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assessment_id", sa.String(length=64), nullable=False),
        sa.Column("store_ref", sa.String(length=128), nullable=False),
        sa.Column("city", sa.String(length=80), nullable=False),
        sa.Column("store_size_sqft", sa.Integer(), nullable=False),
        sa.Column("store_category", sa.String(length=40), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=True),
        sa.Column("longitude", sa.Float(), nullable=True),
        sa.Column("verified_monthly_sales", sa.Float(), nullable=False),
        sa.Column("verification_method", sa.String(length=32), nullable=False),
        sa.Column("verification_days", sa.Integer(), nullable=False),
        sa.Column("formula_revenue", sa.Float(), nullable=False),
        sa.Column("model_revenue", sa.Float(), nullable=False),
        sa.Column("features_json", sa.JSON(), nullable=False),
        sa.Column("holdout", sa.Boolean(), nullable=False),
        sa.Column("photo_count", sa.Integer(), nullable=False),
        sa.Column("collected_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("assessment_id", name="uq_field_record_assessment"),
    )
    op.create_index("ix_field_records_tenant_id", "field_records", ["tenant_id"])


def downgrade() -> None:
    op.drop_table("field_records")
