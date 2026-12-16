"""Add profile_imports table."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261216_01"
down_revision = "20261019_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "profile_imports",
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("backfill_complete", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("username"),
    )


def downgrade() -> None:
    op.drop_table("profile_imports")
