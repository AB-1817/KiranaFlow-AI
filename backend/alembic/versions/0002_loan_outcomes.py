"""Add loan_outcomes table for dynamic confidence recalibration and NPA feedback.

Revision ID: 0002_loan_outcomes
Revises: 0001_initial_b2b
Create Date: 2026-12-16 02:40:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_loan_outcomes"
down_revision = "0001_initial_b2b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "loan_outcomes",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("assessment_id", sa.String(length=64), nullable=False),
        sa.Column("outcome_status", sa.String(length=32), nullable=False),
        sa.Column("repayment_ratio", sa.Float(), nullable=False),
        sa.Column("dpd_max", sa.Integer(), nullable=False),
        sa.Column("observed_monthly_revenue", sa.Float(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("is_sandbox", sa.Boolean(), nullable=False),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["assessment_id"], ["assessments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_loan_outcomes_assessment_id"), "loan_outcomes", ["assessment_id"], unique=False)
    op.create_index(op.f("ix_loan_outcomes_outcome_status"), "loan_outcomes", ["outcome_status"], unique=False)
    op.create_index(op.f("ix_loan_outcomes_tenant_id"), "loan_outcomes", ["tenant_id"], unique=False)
    op.create_index("ix_outcomes_tenant_reported", "loan_outcomes", ["tenant_id", "reported_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_outcomes_tenant_reported", table_name="loan_outcomes")
    op.drop_index(op.f("ix_loan_outcomes_tenant_id"), table_name="loan_outcomes")
    op.drop_index(op.f("ix_loan_outcomes_outcome_status"), table_name="loan_outcomes")
    op.drop_index(op.f("ix_loan_outcomes_assessment_id"), table_name="loan_outcomes")
    op.drop_table("loan_outcomes")
