"""charge_rates, seeded with rates verified 2026-09-28

Revision ID: 0013
Revises: 0012
"""

from datetime import date

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

# Verified 2026-09-28 against two public broker charge pages. Zerodha quotes a
# combined 0.00307% NSE transaction charge; Upstox splits it into 0.00297%
# transaction + a separate IPFT line. 0.00297 + 0.0001 = 0.00307, so both
# components are stored and the total matches either presentation.
_RATES = {
    "brokerage_pct": "0",
    "brokerage_flat": "0",
    "stt_pct": "0.001",
    "exchange_txn_pct": "0.0000297",
    "ipft_pct": "0.000001",
    "sebi_pct": "0.000001",
    "stamp_duty_pct": "0.00015",
    "gst_pct": "0.18",
    "dp_charge": "15.34",
}


def upgrade() -> None:
    op.create_table(
        "charge_rates",
        sa.Column("id", sa.Integer(), sa.Identity(), primary_key=True),
        sa.Column("effective_from", sa.Date(), nullable=False, unique=True),
        sa.Column("rates", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.execute(
        sa.text(
            "INSERT INTO charge_rates (effective_from, rates, created_at) "
            "VALUES (:day, :rates, now())"
        ).bindparams(
            sa.bindparam("day", date(2020, 1, 1), type_=sa.Date()),
            sa.bindparam("rates", _RATES, type_=JSONB()),
        )
    )


def downgrade() -> None:
    op.drop_table("charge_rates")
