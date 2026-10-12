"""exit plans

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "exit_plans",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "holding_id",
            sa.BigInteger(),
            sa.ForeignKey("holdings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stop_loss", sa.Numeric(14, 4), nullable=True),
        sa.Column("target", sa.Numeric(14, 4), nullable=True),
        sa.Column("exit_date", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        # One exit plan per holding (§4.3): two concurrent creates cannot
        # both succeed.
        sa.UniqueConstraint("holding_id", name="uq_exit_plans_holding"),
    )

    # M2a left this column with no FK ("exit_plans arrives in M2b"). SET NULL
    # keeps a filled order's row -- its history -- while letting the plan it
    # fired from go.
    op.create_foreign_key(
        "fk_orders_exit_plan",
        "orders",
        "exit_plans",
        ["exit_plan_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Two ticks a millisecond apart must not both place a sell against the
    # same plan -- that would take the holding short, which §4.1 forbids
    # outright. Partial on status='pending' so a filled or cancelled trigger
    # order never blocks the plan from firing again.
    op.create_index(
        "ix_orders_one_active_trigger",
        "orders",
        ["exit_plan_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND exit_plan_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_orders_one_active_trigger", table_name="orders")
    op.drop_constraint("fk_orders_exit_plan", "orders", type_="foreignkey")

    # Every `orders.exit_plan_id` this milestone wrote points into the table
    # about to be dropped, and `upgrade()` above re-creates the foreign key
    # with Alembic's default validation (no `NOT VALID`), so a leftover value
    # makes the *next* upgrade fail with
    # `Key (exit_plan_id)=(1) is not present in table "exit_plans"`. Without
    # this the downgrade reports success while leaving the database in a
    # state its own upgrade cannot re-enter -- a one-way door, which is the
    # opposite of what a downgrade is for, and the person it strands is the
    # developer stepping a migration back and forth, the only person who ever
    # runs one.
    op.execute("UPDATE orders SET exit_plan_id = NULL WHERE exit_plan_id IS NOT NULL")

    # `trigger_reason` is deliberately NOT cleared with it. It is a 0015
    # column that outlives the plan it names by design -- the reason
    # `orders.exit_plan_id` is `ON DELETE SET NULL` rather than CASCADE is so
    # a filled trigger order's blotter row keeps "why" after the plan is
    # gone. Nulling it here would destroy that history to no purpose: it
    # breaks no constraint, and the re-upgrade could not restore it.
    op.drop_table("exit_plans")
