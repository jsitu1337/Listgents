"""Local vendor suggestions for trades an agent has no vendor for.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-04 19:30:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_settings') as b:
        b.add_column(sa.Column('find_vendors', sa.Boolean(), nullable=True))
    op.create_table(
        'vendor_suggestions',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('realtor_id', sa.String(length=32), sa.ForeignKey('realtors.id'), nullable=False),
        sa.Column('listing_id', sa.String(length=32), sa.ForeignKey('coord_listings.id'), nullable=False),
        sa.Column('trade', sa.String(length=32), nullable=False),
        sa.Column('place_id', sa.String(length=128), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('address', sa.String(length=300), nullable=True),
        sa.Column('phone', sa.String(length=32), nullable=True),
        sa.Column('email', sa.String(length=320), nullable=True),
        sa.Column('website', sa.String(length=500), nullable=True),
        sa.Column('rating', sa.Float(), nullable=True),
        sa.Column('reviews', sa.Integer(), nullable=True),
        sa.Column('miles', sa.Float(), nullable=True),
        sa.Column('status', sa.String(length=8), nullable=False),
        sa.Column('vendor_id', sa.String(length=32), sa.ForeignKey('vendors.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_vendor_suggestions_realtor_id', 'vendor_suggestions', ['realtor_id'])
    op.create_index('ix_vendor_suggestions_listing_id', 'vendor_suggestions', ['listing_id'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE vendor_suggestions ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.drop_index('ix_vendor_suggestions_listing_id', 'vendor_suggestions')
    op.drop_index('ix_vendor_suggestions_realtor_id', 'vendor_suggestions')
    op.drop_table('vendor_suggestions')
    with op.batch_alter_table('coord_settings') as b:
        b.drop_column('find_vendors')
