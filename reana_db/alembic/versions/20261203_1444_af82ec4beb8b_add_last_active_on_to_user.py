"""Add last_active_on column to user table.

Revision ID: af82ec4beb8b
Revises: 8f24fcf45930
Create Date: 2026-12-03 14:44:00.000000
"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "af82ec4beb8b"
down_revision = "8f24fcf45930"
branch_labels = None
depends_on = None


def upgrade():
    """Add last_active_on column to user table.

    Existing users stay unset until their next authenticated request.
    """
    op.add_column(
        "user_",
        sa.Column("last_active_on", sa.Date(), nullable=True),
        schema="__reana",
    )


def downgrade():
    """Remove last_active_on column from user table."""
    op.drop_column("user_", "last_active_on", schema="__reana")
