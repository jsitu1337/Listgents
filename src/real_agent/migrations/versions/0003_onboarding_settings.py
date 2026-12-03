"""Onboarding: when a realtor finished setup, per-trade auto-book limits, and new-listing defaults.

Realtors who existed before this migration are marked as already set up, so nobody is sent
back through onboarding.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("coord_settings") as batch_op:
        batch_op.add_column(sa.Column("trade_caps", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("default_items", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("default_item_notes", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("days_to_live", sa.Integer(), nullable=True))
    with op.batch_alter_table("realtors") as batch_op:
        batch_op.add_column(sa.Column("onboarded_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE realtors SET onboarded_at = created_at")


def downgrade() -> None:
    with op.batch_alter_table("realtors") as batch_op:
        batch_op.drop_column("onboarded_at")
    with op.batch_alter_table("coord_settings") as batch_op:
        batch_op.drop_column("days_to_live")
        batch_op.drop_column("default_item_notes")
        batch_op.drop_column("default_items")
        batch_op.drop_column("trade_caps")
