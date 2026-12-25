"""Record which officer visit an assessment's photos came from.

Revision ID: 0010_site_visit
Revises: 0009_operator_email_unique
Create Date: 2026-12-25 00:00:06
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0010_site_visit"
down_revision = "0009_operator_email_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assessments", sa.Column("site_visit_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("assessments") as batch:
        batch.drop_column("site_visit_json")
