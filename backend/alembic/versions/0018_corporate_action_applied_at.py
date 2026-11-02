"""corporate action applied_at

Revision ID: 0018
Revises: 0017

Renamed from `0018_corporate_action_applications.py`, which promised a table
this revision never created: it adds one nullable column and nothing else.
The table arrived as `0019`, and two migrations sharing a descriptive slug is
the kind of thing a reader resolves by guessing. Alembic keys on the revision
id in this file, not on the filename, so the rename changes nothing about the
history -- and `0018` has not left this branch.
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
