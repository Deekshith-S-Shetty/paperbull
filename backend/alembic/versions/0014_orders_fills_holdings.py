"""orders, fills and holdings

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orders",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("type", sa.String(6), nullable=False),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("limit_price", sa.Numeric(14, 4), nullable=True),
        sa.Column("validity", sa.String(3), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("reserved_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("trigger_reason", sa.String(16), nullable=True),
        # No FKs yet: exit_plans arrives in M2b, recommendations in M3.
        sa.Column("exit_plan_id", sa.BigInteger(), nullable=True),
        sa.Column("recommendation_id", sa.BigInteger(), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("side IN ('buy','sell')", name="ck_orders_side"),
        sa.CheckConstraint("type IN ('market','limit')", name="ck_orders_type"),
        sa.CheckConstraint(
            "status IN ('pending','filled','cancelled','rejected','expired')",
            name="ck_orders_status",
        ),
        sa.CheckConstraint("validity IN ('DAY','GTC')", name="ck_orders_validity"),
        sa.CheckConstraint("qty > 0", name="ck_orders_qty_positive"),
        sa.CheckConstraint(
            "(type = 'limit' AND limit_price IS NOT NULL) "
            "OR (type = 'market' AND limit_price IS NULL)",
            name="ck_orders_limit_price",
        ),
    )
    op.create_index("ix_orders_portfolio", "orders", ["portfolio_id", "status"])
    op.create_index("ix_orders_open", "orders", ["status", "instrument_id"])

    op.create_table(
        "fills",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "order_id",
            sa.BigInteger(),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,  # all-or-nothing: one fill per order, enforced here
        ),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("price", sa.Numeric(14, 4), nullable=False),
        sa.Column("charges", JSONB(), nullable=False),
        sa.Column("charges_total", sa.Numeric(18, 2), nullable=False),
        sa.Column("data_quality", sa.String(10), nullable=False),
        sa.Column("filled_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "data_quality IN ('live','delayed','reconciled')", name="ck_fills_data_quality"
        ),
    )

    op.create_table(
        "holdings",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "instrument_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("qty", sa.Numeric(18, 8), nullable=False),
        sa.Column("avg_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("realised_pnl", sa.Numeric(18, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "portfolio_id", "instrument_id", name="uq_holdings_portfolio_instrument"
        ),
        sa.CheckConstraint("qty >= 0", name="ck_holdings_qty_non_negative"),
    )


def downgrade() -> None:
    op.drop_table("holdings")
    op.drop_table("fills")
    op.drop_index("ix_orders_open", table_name="orders")
    op.drop_index("ix_orders_portfolio", table_name="orders")
    op.drop_table("orders")
