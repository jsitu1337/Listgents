"""Home details from public records: lot size, year built, type, location.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04 19:00:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        b.add_column(sa.Column('lot_sqft', sa.Integer(), nullable=True))
        b.add_column(sa.Column('year_built', sa.Integer(), nullable=True))
        b.add_column(sa.Column('property_type', sa.String(length=40), nullable=True))
        b.add_column(sa.Column('zip', sa.String(length=10), nullable=True))
        b.add_column(sa.Column('latitude', sa.Float(), nullable=True))
        b.add_column(sa.Column('longitude', sa.Float(), nullable=True))
        b.add_column(sa.Column('home_features', sa.JSON(), nullable=True))
        b.add_column(sa.Column('facts_source', sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('coord_listings') as b:
        for c in ('facts_source', 'home_features', 'longitude', 'latitude', 'zip', 'property_type', 'year_built',
                  'lot_sqft'):
            b.drop_column(c)
