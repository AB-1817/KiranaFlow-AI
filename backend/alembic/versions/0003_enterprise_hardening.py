"""Add enterprise RBAC users, maker-checker approvals, DB rate limiting, async jobs, and consent fields.

Revision ID: 0003_enterprise_hardening
Revises: 0002_loan_outcomes
Create Date: 2026-12-16 11:30:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_enterprise_hardening"
down_revision = "0002_loan_outcomes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("assessments") as batch_op:
        batch_op.add_column(sa.Column("consent_id", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("consent_granted", sa.Boolean(), nullable=False, server_default=sa.true())
        )
        batch_op.add_column(sa.Column("media_erased_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "operator_users",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=True),
        sa.Column("email", sa.String(length=160), nullable=False),
        sa.Column("full_name", sa.String(length=120), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("password_hash", sa.String(length=256), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_index("ix_operator_tenant_role", "operator_users", ["tenant_id", "role"], unique=False)
    op.create_index(op.f("ix_operator_users_email"), "operator_users", ["email"], unique=True)
    op.create_index(op.f("ix_operator_users_tenant_id"), "operator_users", ["tenant_id"], unique=False)

    op.create_table(
        "decision_approval_requests",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("assessment_id", sa.String(length=64), nullable=False),
        sa.Column("requested_by_actor_id", sa.String(length=64), nullable=False),
        sa.Column("requested_by_role", sa.String(length=32), nullable=False),
        sa.Column("proposed_status", sa.String(length=40), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reviewed_by_actor_id", sa.String(length=64), nullable=True),
        sa.Column("review_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["assessment_id"], ["assessments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_override_req_tenant_status", "decision_approval_requests", ["tenant_id", "status"], unique=False
    )
    op.create_index(
        op.f("ix_decision_approval_requests_assessment_id"),
        "decision_approval_requests",
        ["assessment_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_decision_approval_requests_status"),
        "decision_approval_requests",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_decision_approval_requests_tenant_id"),
        "decision_approval_requests",
        ["tenant_id"],
        unique=False,
    )

    op.create_table(
        "rate_limit_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("key_id", sa.String(length=64), nullable=False),
        sa.Column("created_epoch", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ratelimit_key_epoch", "rate_limit_events", ["key_id", "created_epoch"], unique=False)
    op.create_index(op.f("ix_rate_limit_events_key_id"), "rate_limit_events", ["key_id"], unique=False)

    op.create_table(
        "async_jobs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("job_type", sa.String(length=48), nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=True),
        sa.Column("resource_id", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("run_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_async_jobs_status_run_after", "async_jobs", ["status", "run_after"], unique=False)
    op.create_index(op.f("ix_async_jobs_job_type"), "async_jobs", ["job_type"], unique=False)
    op.create_index(op.f("ix_async_jobs_resource_id"), "async_jobs", ["resource_id"], unique=False)
    op.create_index(op.f("ix_async_jobs_status"), "async_jobs", ["status"], unique=False)
    op.create_index(op.f("ix_async_jobs_tenant_id"), "async_jobs", ["tenant_id"], unique=False)


def downgrade() -> None:
    op.drop_table("async_jobs")
    op.drop_table("rate_limit_events")
    op.drop_table("decision_approval_requests")
    op.drop_table("operator_users")
    with op.batch_alter_table("assessments") as batch_op:
        batch_op.drop_column("media_erased_at")
        batch_op.drop_column("consent_granted")
        batch_op.drop_column("consent_id")
