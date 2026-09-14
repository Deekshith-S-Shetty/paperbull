"""market calendar

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_calendar",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("is_trading", sa.Boolean(), nullable=False),
        sa.Column("open_time", sa.Time(), nullable=True),
        sa.Column("close_time", sa.Time(), nullable=True),
        sa.Column("session_note", sa.String(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_table("market_calendar")
