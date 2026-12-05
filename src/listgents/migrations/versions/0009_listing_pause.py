"""Pause the coordinator per listing.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-04 18:45:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.add_column(sa.Column('paused_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.drop_column('paused_at')
