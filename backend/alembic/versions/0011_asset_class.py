"""instruments.asset_class

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "instruments",
        sa.Column(
            "asset_class",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'nse_equity'"),
        ),
    )
    op.create_index("ix_instruments_asset_class", "instruments", ["asset_class"])


def downgrade() -> None:
    op.drop_index("ix_instruments_asset_class", table_name="instruments")
    op.drop_column("instruments", "asset_class")
