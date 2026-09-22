"""1-minute candles hypertable

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "candles_1m",
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("ts", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("open", sa.Numeric(14, 4), nullable=False),
        sa.Column("high", sa.Numeric(14, 4), nullable=False),
        sa.Column("low", sa.Numeric(14, 4), nullable=False),
        sa.Column("close", sa.Numeric(14, 4), nullable=False),
        sa.Column("volume", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
    )
    op.execute(
        "SELECT create_hypertable('candles_1m', 'ts', chunk_time_interval => INTERVAL '7 days')"
    )
    op.create_index(
        "ix_candles_1m_instrument_ts", "candles_1m", ["instrument_id", sa.text("ts DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_candles_1m_instrument_ts", table_name="candles_1m")
    op.drop_table("candles_1m")
