"""What the agent tells the coordinator about a home, and what it suggests from it.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-04 20:20:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.add_column(sa.Column('context', sa.Text(), nullable=True))
        b.add_column(sa.Column('context_summary', sa.Text(), nullable=True))
        b.add_column(sa.Column('context_suggestions', sa.JSON(), nullable=True))
        b.add_column(sa.Column('context_read_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        for c in ('context_read_at', 'context_suggestions', 'context_summary', 'context'):
            b.drop_column(c)
