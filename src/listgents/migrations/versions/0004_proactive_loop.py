"""Proactive loop: the nudges table (what the loop did or flagged, one row per check) and
per-realtor settings for follow-ups, day-before check-ins, the morning digest and quiet hours.

Like every table, nudges gets row-level security and no access for Supabase's API roles.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03 12:08:35.183719
"""

from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('nudges',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('realtor_id', sa.String(length=32), nullable=False),
    sa.Column('key', sa.String(length=120), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('audience', sa.String(length=8), nullable=False),
    sa.Column('listing_id', sa.String(length=32), nullable=True),
    sa.Column('task_id', sa.String(length=32), nullable=True),
    sa.Column('quote_id', sa.String(length=32), nullable=True),
    sa.Column('action_id', sa.String(length=32), nullable=True),
    sa.Column('message_id', sa.String(length=32), nullable=True),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('resolved_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['action_id'], ['actions.id'], ),
    sa.ForeignKeyConstraint(['listing_id'], ['coord_listings.id'], ),
    sa.ForeignKeyConstraint(['message_id'], ['messages_out.id'], ),
    sa.ForeignKeyConstraint(['quote_id'], ['quotes.id'], ),
    sa.ForeignKeyConstraint(['realtor_id'], ['realtors.id'], ),
    sa.ForeignKeyConstraint(['task_id'], ['coord_tasks.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('realtor_id', 'key')
    )
    with op.batch_alter_table('nudges', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_nudges_listing_id'), ['listing_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_nudges_realtor_id'), ['realtor_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_nudges_status'), ['status'], unique=False)
    if op.get_bind().dialect.name == "postgresql":
        op.execute('ALTER TABLE "nudges" ENABLE ROW LEVEL SECURITY')
        op.execute("""
        DO $$
        DECLARE r text;
        BEGIN
          FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
              EXECUTE 'REVOKE ALL ON TABLE nudges FROM ' || quote_ident(r);
            END IF;
          END LOOP;
        END $$;
        """)

    with op.batch_alter_table('coord_settings', schema=None) as batch_op:
        batch_op.add_column(sa.Column('auto_followups', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('followup_hours', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('auto_checkins', sa.Boolean(), nullable=True))
        batch_op.add_column(sa.Column('digest_hour', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('digest_channel', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('quiet_start', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('quiet_end', sa.Integer(), nullable=True))



def downgrade() -> None:
    with op.batch_alter_table('coord_settings', schema=None) as batch_op:
        batch_op.drop_column('quiet_end')
        batch_op.drop_column('quiet_start')
        batch_op.drop_column('digest_channel')
        batch_op.drop_column('digest_hour')
        batch_op.drop_column('auto_checkins')
        batch_op.drop_column('followup_hours')
        batch_op.drop_column('auto_followups')

    with op.batch_alter_table('nudges', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_nudges_status'))
        batch_op.drop_index(batch_op.f('ix_nudges_realtor_id'))
        batch_op.drop_index(batch_op.f('ix_nudges_listing_id'))

    op.drop_table('nudges')
