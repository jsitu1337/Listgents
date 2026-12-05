"""Password sign-in and invites.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-04 18:20:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('realtors') as b:
        b.add_column(sa.Column('password_hash', sa.String(length=255), nullable=True))
        b.add_column(sa.Column('password_set_at', sa.DateTime(), nullable=True))
        b.add_column(sa.Column('invited_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('realtors') as b:
        b.drop_column('invited_at')
        b.drop_column('password_set_at')
        b.drop_column('password_hash')
