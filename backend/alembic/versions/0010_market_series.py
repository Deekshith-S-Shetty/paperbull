"""market series (indices, vix, pcr, flows, global cues)

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_series",
        sa.Column("series_key", sa.String(32), primary_key=True),
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("value", sa.Numeric(20, 6), nullable=False),
        sa.Column("open", sa.Numeric(18, 4), nullable=True),
        sa.Column("high", sa.Numeric(18, 4), nullable=True),
        sa.Column("low", sa.Numeric(18, 4), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_market_series_date", "market_series", ["trade_date"])


def downgrade() -> None:
    op.drop_index("ix_market_series_date", table_name="market_series")
    op.drop_table("market_series")
