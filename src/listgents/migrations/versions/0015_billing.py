"""Pay per listing: listing credits and the agent's Stripe customer.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-04 21:40:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('realtors') as b:
        b.add_column(sa.Column('stripe_customer_id', sa.String(length=64), nullable=True))
    op.create_table(
        'listing_credits',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('realtor_id', sa.String(length=32), sa.ForeignKey('realtors.id'), nullable=False),
        sa.Column('source', sa.String(length=8), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('stripe_session_id', sa.String(length=128), nullable=True, unique=True),
        sa.Column('payment_intent', sa.String(length=64), nullable=True),
        sa.Column('amount_cents', sa.Integer(), nullable=True),
        sa.Column('currency', sa.String(length=8), nullable=True),
        sa.Column('receipt_url', sa.String(length=500), nullable=True),
        sa.Column('note', sa.String(length=200), nullable=True),
        sa.Column('listing_id', sa.String(length=32), sa.ForeignKey('coord_listings.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('paid_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_listing_credits_realtor_id', 'listing_credits', ['realtor_id'])
    op.create_index('ix_listing_credits_payment_intent', 'listing_credits', ['payment_intent'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE listing_credits ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.drop_index('ix_listing_credits_payment_intent', 'listing_credits')
    op.drop_index('ix_listing_credits_realtor_id', 'listing_credits')
    op.drop_table('listing_credits')
    with op.batch_alter_table('realtors') as b:
        b.drop_column('stripe_customer_id')
