"""portfolio snapshots

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolio_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("total_value", sa.Numeric(18, 4), nullable=False),
        # Never a source the engine reads back -- see
        # `PortfolioSnapshot.cash`'s comment in trading/models.py.
        sa.Column("cash", sa.Numeric(18, 4), nullable=False),
        sa.Column("invested", sa.Numeric(18, 4), nullable=False),
        sa.Column("realised_pnl", sa.Numeric(18, 4), nullable=False),
        sa.Column("unrealised_pnl", sa.Numeric(18, 4), nullable=False),
        # One row per portfolio per trading day (§9.1 idempotent re-runs):
        # the snapshot job's upsert replaces this day's row rather than
        # duplicating it.
        sa.UniqueConstraint(
            "portfolio_id", "snapshot_date", name="uq_portfolio_snapshots_portfolio_date"
        ),
    )


def downgrade() -> None:
    # Nothing references this table, so dropping it is the whole downgrade.
    op.drop_table("portfolio_snapshots")
