"""daily candles hypertable and quarantine

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candles_daily",
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("open", sa.Numeric(14, 4), nullable=False),
        sa.Column("high", sa.Numeric(14, 4), nullable=False),
        sa.Column("low", sa.Numeric(14, 4), nullable=False),
        sa.Column("close", sa.Numeric(14, 4), nullable=False),
        sa.Column("prev_close", sa.Numeric(14, 4), nullable=False),
        sa.Column("volume", sa.BigInteger(), nullable=False),
        sa.Column("turnover", sa.Numeric(20, 2), nullable=False),
        sa.Column("trades", sa.Integer(), nullable=True),
        sa.Column("delivery_qty", sa.BigInteger(), nullable=True),
        sa.Column("delivery_pct", sa.Numeric(6, 2), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", "trade_date"),
    )
    op.execute(
        "SELECT create_hypertable('candles_daily', by_range('trade_date', INTERVAL '1 year'))"
    )
    op.create_table(
        "quarantined_rows",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("isin", sa.String(12), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_quarantined_rows_trade_date", "quarantined_rows", ["trade_date"])
    op.create_index("ix_quarantined_rows_created_at", "quarantined_rows", ["created_at"])


def downgrade() -> None:
    op.drop_table("quarantined_rows")
    op.drop_table("candles_daily")
