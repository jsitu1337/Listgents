"""Agents can take a vendor off their list (kept for history).

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-05 11:55:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('vendors') as b:
        b.add_column(sa.Column('removed_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('vendors') as b:
        b.drop_column('removed_at')
