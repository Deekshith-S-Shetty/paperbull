"""instrument enrichment

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("instruments", sa.Column("upstox_key", sa.String(64), nullable=True))
    op.add_column("instruments", sa.Column("tick_size_paise", sa.Integer(), nullable=True))
    op.add_column("instruments", sa.Column("exchange_token", sa.String(16), nullable=True))
    op.add_column("instruments", sa.Column("short_name", sa.Text(), nullable=True))
    op.add_column(
        "instruments",
        sa.Column("is_suspended", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("instruments", sa.Column("surveillance", sa.String(32), nullable=True))
    op.add_column("instruments", sa.Column("surveillance_as_of", sa.Date(), nullable=True))
    op.create_unique_constraint("uq_instruments_upstox_key", "instruments", ["upstox_key"])


def downgrade() -> None:
    op.drop_constraint("uq_instruments_upstox_key", "instruments", type_="unique")
    for column in (
        "surveillance_as_of",
        "surveillance",
        "is_suspended",
        "short_name",
        "exchange_token",
        "tick_size_paise",
        "upstox_key",
    ):
        op.drop_column("instruments", column)
