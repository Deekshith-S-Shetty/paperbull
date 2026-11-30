"""market mood weights and daily score

Revision ID: 0021
Revises: 0020

§7 names the daily table's date column `date`; this project names every
such column `trade_date` (the convention `candles_daily`, `market_series`
and `market_mood_daily`'s own `weights_version` FK all share), so this
migration departs from the spec's literal name on purpose -- recorded as a
ruling in the plan (Task 6).

`market_mood_daily.score` is `NULL` exactly when `regime` is `NULL` and
exactly when `null_reason` is not `NULL` -- enforced here, not only in
application code, because a day with a score and no regime (or the
reverse) would mean a bug nobody could see from `SELECT *`.

The downgrade drops `market_mood_daily` (it holds the FK onto
`mood_weights`) before `mood_weights` itself.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mood_weights",
        sa.Column("effective_from", sa.Date(), primary_key=True),
        sa.Column("method", sa.String(32), nullable=False),
        sa.Column("horizon", sa.Integer(), nullable=False),
        sa.Column("trained_through", sa.Date(), nullable=True),
        sa.Column("components", JSONB(), nullable=False),
        sa.Column("metrics", JSONB(), nullable=False),
        sa.Column("fitted_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "market_mood_daily",
        sa.Column("trade_date", sa.Date(), primary_key=True),
        sa.Column("score", sa.Numeric(5, 2), nullable=True),
        sa.Column("regime", sa.String(8), nullable=True),
        sa.Column("components", JSONB(), nullable=False),
        sa.Column(
            "weights_version",
            sa.Date(),
            sa.ForeignKey("mood_weights.effective_from"),
            nullable=True,
        ),
        sa.Column("null_reason", sa.String(32), nullable=True),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(score IS NULL) = (regime IS NULL)", name="ck_market_mood_daily_score_regime"
        ),
        sa.CheckConstraint("score BETWEEN 0 AND 100", name="ck_market_mood_daily_score_range"),
        sa.CheckConstraint(
            "(score IS NULL) = (null_reason IS NOT NULL)",
            name="ck_market_mood_daily_null_reason",
        ),
    )


def downgrade() -> None:
    op.drop_table("market_mood_daily")
    op.drop_table("mood_weights")
