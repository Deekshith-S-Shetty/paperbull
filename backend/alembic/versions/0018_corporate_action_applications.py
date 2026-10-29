"""corporate action applications

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # §3.4: "Corporate actions (applied once, tracked by `applied_at`)" --
    # the idempotency marker the rest of M2e relies on. NULL means
    # unapplied; set exactly once when the action is applied to portfolios.
    op.add_column(
        "corporate_actions", sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("corporate_actions", "applied_at")
