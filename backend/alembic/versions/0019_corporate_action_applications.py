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
        # The unique index above leads with the action, so it does **not**
        # serve a portfolio-first read -- hence the second index created
        # below. An earlier version of this comment deferred that index and
        # justified it as the house convention, claiming
        # `cash_ledger.portfolio_id` and `holdings.portfolio_id` carry no
        # index either. **That was exactly backwards**, and measuring it is
        # what settled the question. Every other table in this schema that
        # carries a `portfolio_id` indexes it *first*:
        #
        #     cash_ledger          btree (portfolio_id, id)
        #     holdings             btree (portfolio_id, instrument_id)
        #     orders               btree (portfolio_id, status)
        #     portfolio_snapshots  btree (portfolio_id, snapshot_date)
        #
        # Four of four. So omitting it here would have made this table the
        # sole exception, and *uniquely* exposed to the harm rather than
        # conventionally so -- the opposite of what the deferral claimed.
        sa.UniqueConstraint(
            "corporate_action_id",
            "portfolio_id",
            name="uq_corporate_action_applications_action_portfolio",
        ),
    )
    # The portfolio-first index the measurement above argues for. It serves
    # two readers the unique index cannot: a per-portfolio reconciliation
    # (which §4.7's replay wants, once it moves off the global `applied_at`
    # stamp onto this table), and every `DELETE FROM portfolios` cascade --
    # `users.id` cascades to `portfolios`, which cascades here, so account
    # deletion would otherwise sequential-scan a table that grows one row per
    # (action, portfolio) pair the sweep visits and is never pruned.
    op.create_index(
        "ix_corporate_action_applications_portfolio",
        "corporate_action_applications",
        ["portfolio_id"],
    )


def downgrade() -> None:
    # Nothing references this table, so dropping it strands nothing -- the
    # rows go with the table and both foreign keys point *out* of it. That is
    # the distinction `0016` got wrong in the other direction: it dropped a
    # table that a *pre-existing* table's foreign key still pointed at, so its
    # own next upgrade could not re-validate that key.
    op.drop_table("corporate_action_applications")
