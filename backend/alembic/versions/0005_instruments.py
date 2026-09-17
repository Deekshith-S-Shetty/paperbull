"""instruments

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instruments",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("isin", sa.String(12), nullable=False, unique=True),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("series", sa.String(4), nullable=False),
        sa.Column("listing_date", sa.Date(), nullable=True),
        sa.Column("face_value", sa.Numeric(12, 2), nullable=True),
        sa.Column("market_lot", sa.Integer(), nullable=True),
        sa.Column("in_equity_master", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("symbol_as_of", sa.Date(), nullable=False),
        sa.Column("last_traded_on", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_instruments_symbol", "instruments", ["symbol"])
    op.create_table(
        "instrument_symbol_changes",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("old_symbol", sa.String(32), nullable=False),
        sa.Column("new_symbol", sa.String(32), nullable=False),
        sa.Column("changed_on", sa.Date(), nullable=False),
    )
    op.create_index(
        "ix_instrument_symbol_changes_instrument_id", "instrument_symbol_changes", ["instrument_id"]
    )


def downgrade() -> None:
    op.drop_table("instrument_symbol_changes")
    op.drop_table("instruments")
