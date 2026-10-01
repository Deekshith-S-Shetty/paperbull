"""portfolios and cash_ledger

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolios",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True
        ),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("strategy_code", sa.String(32), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("starting_capital", sa.Numeric(18, 2), nullable=False),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('user','model')", name="ck_portfolios_kind"),
        sa.CheckConstraint("status IN ('active','archived')", name="ck_portfolios_status"),
        sa.CheckConstraint(
            "(kind = 'user' AND user_id IS NOT NULL) "
            "OR (kind = 'model' AND strategy_code IS NOT NULL)",
            name="ck_portfolios_owner",
        ),
    )
    op.create_index("ix_portfolios_user", "portfolios", ["user_id", "status"])

    op.create_table(
        "cash_ledger",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("ref_type", sa.String(16), nullable=True),
        sa.Column("ref_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_cash_ledger_portfolio", "cash_ledger", ["portfolio_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_cash_ledger_portfolio", table_name="cash_ledger")
    op.drop_table("cash_ledger")
    op.drop_index("ix_portfolios_user", table_name="portfolios")
    op.drop_table("portfolios")
