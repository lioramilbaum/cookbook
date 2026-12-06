"""Add profile_import_states table for the import sync point."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261206_01"
down_revision = "20261019_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "profile_import_states",
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("synced_through_taken_at", sa.BigInteger(), nullable=False),
        sa.Column("full_scan_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("username"),
    )


def downgrade() -> None:
    op.drop_table("profile_import_states")
