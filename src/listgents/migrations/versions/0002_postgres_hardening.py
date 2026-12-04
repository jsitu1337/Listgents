"""Postgres hardening: row-level security on every table, no access for Supabase's API roles,
and an index for the job queue.

The app connects as the database owner, which row-level security doesn't apply to, so nothing
changes for it. What changes: Supabase's auto-generated REST/GraphQL APIs (the `anon` and
`authenticated` roles) can no longer read or write any of these tables, even with the public
anon key. If you later want those APIs, add explicit policies scoped on realtor_id.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = [
    "realtors", "channels", "crm_connections", "contacts", "activities", "listings", "deals",
    "raw_messages", "inquiries", "messages_out", "consents", "events", "jobs",
    "coord_listings", "vendors", "coord_tasks", "quotes", "actions", "vendor_messages", "coord_settings",
]


def upgrade() -> None:
    offline = op.get_context().as_sql  # `alembic upgrade --sql`: can't inspect, the table is new anyway
    existing = set() if offline else {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("jobs")}
    if "ix_jobs_queue" not in existing:  # databases first made by create_all() already have it
        op.create_index("ix_jobs_queue", "jobs", ["status", "run_after"])
    if op.get_bind().dialect.name != "postgresql":
        return
    for t in TABLES:
        op.execute(f'ALTER TABLE "{t}" ENABLE ROW LEVEL SECURITY')
    op.execute("ALTER TABLE alembic_version ENABLE ROW LEVEL SECURITY")
    # Supabase creates these roles; plain Postgres doesn't have them.
    op.execute("""
    DO $$
    DECLARE r text;
    BEGIN
      FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
          EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM ' || quote_ident(r);
          EXECUTE 'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM ' || quote_ident(r);
        END IF;
      END LOOP;
    END $$;
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for t in TABLES + ["alembic_version"]:
            op.execute(f'ALTER TABLE "{t}" DISABLE ROW LEVEL SECURITY')
    op.drop_index("ix_jobs_queue", table_name="jobs")
