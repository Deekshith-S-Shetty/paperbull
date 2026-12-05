"""instrument successions and their per-portfolio applications

Revision ID: 0022
Revises: 0021

**Why this exists.** `instruments` is keyed by ISIN, and NSE usually issues a
new ISIN when a face-value split takes effect. The bhavcopy then carries the
same symbol under the new ISIN, `ensure_from_bhavcopy` creates a second
instrument for it, and one company's price history is cut in two. This table
records that the old listing is continued by the new one, so research can read
one series and the engine can move holdings across. It never rewrites an ISIN
or merges `instruments` rows: history keyed by each id must survive.

`instrument_successions` holds one row per predecessor (the PK) and one per
successor (UNIQUE), so a chain A -> B -> C is two rows and can never fork.
`rule` says how the pair was accepted: `auto` by the rule in
`market_data/instruments/successions.py` (same symbol or issuer, adjacent
sessions, same 9-character ISIN prefix, both `nse_equity`), or `manual` from the
committed reviewed file. **Price is never the acceptance rule.**
`status = 'needs_factor'` marks a switch whose price jumps with no corporate
action to explain it: research does not stitch it and the engine does not apply
it until the reviewed file gives a factor. `price_factor` is the same reciprocal
`corporate_actions.price_factor` uses (`qty / factor`, `avg_cost * factor`),
hence the same `NUMERIC(20,10)`, and it is NULL whenever a linked action covers
the switch, so a factor is never applied twice. That holds after the first
insert too: `store` reconciles, clearing a stored factor once an action comes
to cover its switch (Task 1 fix round, RULING 1). A reviewed factor may exceed
1 for a consolidation, hence the CHECK is `> 0`, not `<= 1`.

`instrument_succession_applications` is M2e's row-not-lock gate (see `0019`),
one row per (succession, portfolio). Task 4 writes it. Like `0019`, it gets a
portfolio-first index: every `DELETE FROM portfolios` cascades here, and the
primary key leads with the succession.

The downgrade drops the applications table first, because it holds the foreign
key onto `instrument_successions`. Both tables are new in this revision and
nothing pre-existing points into them, so the downgrade strands no row.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instrument_successions",
        sa.Column(
            "predecessor_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "successor_id",
            sa.Integer(),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("rule", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("price_factor", sa.Numeric(20, 10), nullable=True),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("successor_id", name="uq_instrument_successions_successor"),
        sa.CheckConstraint("rule IN ('auto', 'manual')", name="ck_instrument_successions_rule"),
        sa.CheckConstraint(
            "status IN ('active', 'needs_factor')", name="ck_instrument_successions_status"
        ),
        sa.CheckConstraint(
            "predecessor_id <> successor_id", name="ck_instrument_successions_distinct"
        ),
        sa.CheckConstraint(
            "price_factor IS NULL OR price_factor > 0",
            name="ck_instrument_successions_price_factor_positive",
        ),
    )

    op.create_table(
        "instrument_succession_applications",
        sa.Column(
            "predecessor_id",
            sa.Integer(),
            sa.ForeignKey("instrument_successions.predecessor_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "portfolio_id",
            sa.Integer(),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detail", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint(
            "predecessor_id", "portfolio_id", name="pk_instrument_succession_applications"
        ),
    )
    op.create_index(
        "ix_instrument_succession_applications_portfolio",
        "instrument_succession_applications",
        ["portfolio_id"],
    )


def downgrade() -> None:
    op.drop_table("instrument_succession_applications")
    op.drop_table("instrument_successions")
