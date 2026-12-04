"""Early-access requests from the public landing page.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-04 09:50:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'pilot_requests',
        sa.Column('id', sa.String(length=32), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('email', sa.String(length=254), nullable=False),
        sa.Column('brokerage', sa.String(length=160), nullable=True),
        sa.Column('city', sa.String(length=120), nullable=True),
        sa.Column('listings_per_year', sa.String(length=16), nullable=True),
        sa.Column('phone', sa.String(length=32), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=12), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_pilot_requests_email', 'pilot_requests', ['email'])
    op.create_index('ix_pilot_requests_status', 'pilot_requests', ['status'])
    # Same rule as every other table: nothing for Supabase's public API roles.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE pilot_requests ENABLE ROW LEVEL SECURITY')
        op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN "
                   "REVOKE ALL ON pilot_requests FROM anon, authenticated; END IF; END $$")


def downgrade() -> None:
    op.drop_index('ix_pilot_requests_status', table_name='pilot_requests')
    op.drop_index('ix_pilot_requests_email', table_name='pilot_requests')
    op.drop_table('pilot_requests')
