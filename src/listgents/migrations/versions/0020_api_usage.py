"""API cost per call, for the per-listing spending cap and cost-per-listing analysis.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-05 21:45:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None

VIEW = """
CREATE VIEW listing_api_costs WITH (security_invoker = on) AS
SELECT u.listing_id,
       max(u.realtor_id) AS realtor_id,
       l.address,
       l.city,
       l.stage AS listing_stage,
       l.created_at AS listing_created_at,
       count(*) AS calls,
       round(sum(u.cost_usd)::numeric, 4) AS total_usd,
       round(sum(CASE WHEN u.provider = 'anthropic' THEN u.cost_usd ELSE 0 END)::numeric, 4) AS claude_usd,
       round(sum(CASE WHEN u.provider = 'google' THEN u.cost_usd ELSE 0 END)::numeric, 4) AS google_usd,
       round(sum(CASE WHEN u.provider = 'rentcast' THEN u.cost_usd ELSE 0 END)::numeric, 4) AS rentcast_usd,
       round(sum(CASE WHEN u.provider IN ('twilio', 'resend', 'postmark') THEN u.cost_usd ELSE 0 END)::numeric, 4)
           AS messaging_usd,
       sum(u.input_tokens) AS input_tokens,
       sum(u.output_tokens) AS output_tokens,
       min(u.at) AS first_call_at,
       max(u.at) AS last_call_at
FROM api_usage u
LEFT JOIN coord_listings l ON l.id = u.listing_id
WHERE u.listing_id IS NOT NULL
GROUP BY u.listing_id, l.address, l.city, l.stage, l.created_at
"""


def upgrade() -> None:
    op.create_table(
        'api_usage',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('at', sa.DateTime(), nullable=False),
        sa.Column('realtor_id', sa.String(32), nullable=True),
        sa.Column('listing_id', sa.String(32), nullable=True),
        sa.Column('provider', sa.String(16), nullable=False),
        sa.Column('sku', sa.String(64), nullable=False),
        sa.Column('purpose', sa.String(48), nullable=True),
        sa.Column('units', sa.Integer(), nullable=False),
        sa.Column('input_tokens', sa.Integer(), nullable=True),
        sa.Column('output_tokens', sa.Integer(), nullable=True),
        sa.Column('cost_usd', sa.Numeric(10, 5), nullable=False),
    )
    op.create_index('ix_api_usage_at', 'api_usage', ['at'])
    op.create_index('ix_api_usage_realtor_id', 'api_usage', ['realtor_id'])
    op.create_index('ix_api_usage_listing_id', 'api_usage', ['listing_id'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE api_usage ENABLE ROW LEVEL SECURITY')
        op.execute(VIEW)


def downgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('DROP VIEW IF EXISTS listing_api_costs')
    op.drop_index('ix_api_usage_listing_id', 'api_usage')
    op.drop_index('ix_api_usage_realtor_id', 'api_usage')
    op.drop_index('ix_api_usage_at', 'api_usage')
    op.drop_table('api_usage')
