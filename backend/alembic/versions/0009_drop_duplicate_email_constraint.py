"""Drop the second uniqueness rule on operator email.

Migration 0003 created both a unique constraint and a unique index. The index stays.
SQLite cannot drop an unnamed constraint and does not report it, so this runs on PostgreSQL only.

Revision ID: 0009_operator_email_unique
Revises: 0008_field_records
Create Date: 2026-12-25 00:00:05
"""

from __future__ import annotations

from alembic import op

revision = "0009_operator_email_unique"
down_revision = "0008_field_records"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint("operator_users_email_key", "operator_users", type_="unique")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.create_unique_constraint("operator_users_email_key", "operator_users", ["email"])
