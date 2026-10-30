"""corporate action applications

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The per-portfolio once-only record for §3.4's "applied once".
    #
    # **Why this exists when `0018` already added `corporate_actions.
    # applied_at`.** `corporate_actions` has no `portfolio_id` and only
    # `uq_corporate_actions_isin_ex_subject`, so `applied_at` is a single
    # *global* stamp: it can say "this action's sweep finished" and nothing
    # else. An application is per portfolio, and it is not one transaction --
    # `cancel_order` commits (`trading/orders.py`), and a sweep must commit
    # per portfolio -- so the state a re-run has to read is "which subset of
    # portfolios has this been applied to", which one timestamp cannot hold.
    # Stamp it last and a crash mid-sweep makes a re-run apply the finished
    # portfolios a second time; stamp it first and the same crash leaves the
    # unfinished ones permanently unapplied behind a stamp claiming
    # otherwise. Hence a row per (action, portfolio), whose *existence* is the
    # evidence and therefore survives any commit boundary.
    #
    # `0018`'s filename anticipated this table and created only the column.
    # It has been renamed to `0018_corporate_action_applied_at.py` to say what
    # it does, so this revision is the only one whose name claims the table.
    op.create_table(
        "corporate_action_applications",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        # CASCADE both ways: an application is meaningless once either side of
        # it is gone, and leaving rows behind would let a deleted portfolio's
        # record block a re-created one. `corporate_actions.instrument_id` is
        # ON DELETE SET NULL for the opposite reason -- an action row outlives
        # its instrument because it is market-data history; an application row
        # is not history, it is a gate.
        sa.Column(
            "corporate_action_id",
            sa.BigInteger(),
            sa.ForeignKey("corporate_actions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # §2.4's injected clock, never the wall clock: the applier passes
        # `clock.now()`. NOT NULL because an application with no time is not a
        # weaker record, it is a corrupt one.
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
        # **The gate itself.** `INSERT ... ON CONFLICT DO NOTHING` needs a
        # unique index to conflict against, and this is it -- the constraint,
        # not the branch in Python, is what makes a second application
        # impossible rather than merely unlikely. Action first because that is
        # the way the sweep reads it back ("which portfolios has this action
        # reached?"); the gate supplies both columns and does not care.
        # **No index leads with `portfolio_id`, and that is a choice.** The
        # unique index above does not serve a per-portfolio read, so a
        # portfolio-first reconciliation and every `DELETE FROM portfolios`
        # cascade will sequential-scan this table. That matches the house
        # convention -- `cash_ledger.portfolio_id` and `holdings.portfolio_id`
        # carry no index either -- and it is free while the table is small,
        # but the row count here is one per (action, portfolio) pair the sweep
        # *visits*, which is the sweep's selection to bound and not this
        # table's. Add `ix_corporate_action_applications_portfolio` the day a
        # portfolio-first reader exists or a cascade delete gets slow.
        sa.UniqueConstraint(
            "corporate_action_id",
            "portfolio_id",
            name="uq_corporate_action_applications_action_portfolio",
        ),
    )


def downgrade() -> None:
    # Nothing references this table, so dropping it strands nothing -- the
    # rows go with the table and both foreign keys point *out* of it. That is
    # the distinction `0016` got wrong in the other direction: it dropped a
    # table that a *pre-existing* table's foreign key still pointed at, so its
    # own next upgrade could not re-validate that key.
    op.drop_table("corporate_action_applications")
