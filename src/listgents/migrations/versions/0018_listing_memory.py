"""What Listgents learns from each finished listing: the AI's original draft text, a reviewed-at mark on
listings, and per-agent lessons.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-05 13:40:00
"""

from alembic import op
import sqlalchemy as sa


revision = '0018'
down_revision = '0017'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('actions') as b:
        b.add_column(sa.Column('original_body', sa.Text(), nullable=True))
    with op.batch_alter_table('coord_listings') as b:
        b.add_column(sa.Column('reviewed_at', sa.DateTime(), nullable=True))
    op.create_table(
        'playbook_lessons',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('realtor_id', sa.String(32), sa.ForeignKey('realtors.id'), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('key', sa.String(120), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('evidence', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('data', sa.JSON(), nullable=True),
        sa.Column('listing_ids', sa.JSON(), nullable=True),
        sa.Column('source', sa.String(8), nullable=False, server_default='stats'),
        sa.Column('status', sa.String(8), nullable=False, server_default='active'),
        sa.Column('first_seen', sa.DateTime(), nullable=False),
        sa.Column('last_seen', sa.DateTime(), nullable=False),
        sa.UniqueConstraint('realtor_id', 'kind', 'key', name='uq_lesson_key'),
    )
    op.create_index('ix_playbook_lessons_realtor_id', 'playbook_lessons', ['realtor_id'])
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE playbook_lessons ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.drop_index('ix_playbook_lessons_realtor_id', 'playbook_lessons')
    op.drop_table('playbook_lessons')
    with op.batch_alter_table('coord_listings') as b:
        b.drop_column('reviewed_at')
    with op.batch_alter_table('actions') as b:
        b.drop_column('original_body')
