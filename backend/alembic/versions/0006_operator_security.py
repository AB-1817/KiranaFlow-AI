"""Operator second factor, password reset and session invalidation.

Revision ID: 0006_operator_security
Revises: 0005_capture_tokens
Create Date: 2026-12-25 00:00:02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_operator_security"
down_revision = "0005_capture_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("operator_users") as batch:
        batch.add_column(sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("totp_secret_enc", sa.String(length=256), nullable=True))
        batch.add_column(sa.Column("totp_last_step", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("reset_token_hash", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("reset_expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_operator_users_reset_token_hash", ["reset_token_hash"])


def downgrade() -> None:
    with op.batch_alter_table("operator_users") as batch:
        batch.drop_index("ix_operator_users_reset_token_hash")
        for name in (
            "reset_expires_at",
            "reset_token_hash",
            "password_changed_at",
            "totp_last_step",
            "totp_secret_enc",
            "mfa_enabled",
        ):
            batch.drop_column(name)
