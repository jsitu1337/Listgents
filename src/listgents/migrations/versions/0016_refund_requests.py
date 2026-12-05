"""Agents can ask for a refund on a paid listing.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-04 22:10:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('listing_credits') as b:
        b.add_column(sa.Column('refund_status', sa.String(length=10), nullable=True))
        b.add_column(sa.Column('refund_reason', sa.Text(), nullable=True))
        b.add_column(sa.Column('refund_requested_at', sa.DateTime(), nullable=True))
        b.add_column(sa.Column('refund_decided_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('listing_credits') as b:
        for c in ('refund_decided_at', 'refund_requested_at', 'refund_reason', 'refund_status'):
            b.drop_column(c)
