"""Account settings: time zone, alert channel, sign-out-everywhere, plan, terms acceptance, deletion request.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-03 16:40:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('realtors', schema=None) as batch_op:
        batch_op.add_column(sa.Column('timezone', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('alert_channel', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('session_epoch', sa.Integer(), nullable=False, server_default='0'))
        batch_op.add_column(sa.Column('plan', sa.String(length=16), nullable=False, server_default='pilot'))
        batch_op.add_column(sa.Column('terms_version', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('terms_accepted_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('deletion_requested_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('realtors', schema=None) as batch_op:
        for col in ('deletion_requested_at', 'terms_accepted_at', 'terms_version', 'plan',
                    'session_epoch', 'alert_channel', 'timezone'):
            batch_op.drop_column(col)
