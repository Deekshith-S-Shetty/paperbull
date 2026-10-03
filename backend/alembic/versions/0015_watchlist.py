"""watchlist

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "watchlist",
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
    )
    # The screen lists one user's stocks; the primary key already covers
    # (user_id, instrument_id), and this index serves the list query.
    op.create_index("ix_watchlist_user", "watchlist", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_watchlist_user", table_name="watchlist")
    op.drop_table("watchlist")
