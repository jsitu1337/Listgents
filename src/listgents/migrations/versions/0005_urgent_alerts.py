"""Urgent alerts: when a heads-up was texted to the agent, and their on/off setting.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03 13:13:26.025575
"""

from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('coord_settings', schema=None) as batch_op:
        batch_op.add_column(sa.Column('urgent_alerts', sa.Boolean(), nullable=True))

    with op.batch_alter_table('nudges', schema=None) as batch_op:
        batch_op.add_column(sa.Column('notified_at', sa.DateTime(), nullable=True))



def downgrade() -> None:
    with op.batch_alter_table('nudges', schema=None) as batch_op:
        batch_op.drop_column('notified_at')

    with op.batch_alter_table('coord_settings', schema=None) as batch_op:
        batch_op.drop_column('urgent_alerts')

