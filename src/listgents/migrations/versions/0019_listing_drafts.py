"""Draft listings: saved before the plan is built, so they don't use a listing or send anything.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-05 14:10:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.add_column(sa.Column('draft_plan', sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.drop_column('draft_plan')
