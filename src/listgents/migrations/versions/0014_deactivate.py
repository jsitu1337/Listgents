"""Admins can turn an account off (and back on).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-04 21:00:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('realtors') as b:
        b.add_column(sa.Column('deactivated_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('realtors') as b:
        b.drop_column('deactivated_at')
