"""order cancel reason

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # §3.4 row 1's "with a notification": why the *engine* cancelled a
    # pending order, as opposed to the trader who placed it. Nullable and
    # unindexed on purpose -- nothing filters or joins on it, unlike
    # `trigger_reason` (Task 13's `GET /orders` filter), so there is nothing
    # here for an index to serve. String(16) matches `trigger_reason`'s own
    # column (0014); `CancelReason.CORPORATE_ACTION` ("corporate_action",
    # trading/enums.py) is exactly 16 characters, checked.
    op.add_column("orders", sa.Column("cancel_reason", sa.String(16), nullable=True))


def downgrade() -> None:
    # A bare nullable column with no FK and no index of its own -- nothing
    # else in the schema references it, so dropping it strands nothing and
    # the next upgrade can re-add it cleanly. Unlike `0016`, there is no
    # foreign key here for a downgrade to leave dangling.
    op.drop_column("orders", "cancel_reason")
