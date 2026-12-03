"""Database migrations (Alembic), callable from code and from the CLI.

Production databases are only ever changed by migrations. `upgrade` is safe to run on every
start: it does nothing when the database is already at the newest revision.
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from real_agent.app.db import Database

log = logging.getLogger("real_agent.migrate")
SCRIPTS = Path(__file__).resolve().parents[1] / "migrations"
BASELINE = "0001"
MIGRATION_LOCK = 72_710_001  # any constant; shared by every process running migrations


def alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPTS))
    cfg.attributes["database_url"] = url
    return cfg


def head() -> str:
    return ScriptDirectory.from_config(alembic_config("sqlite://")).get_current_head()


def current(database: Database) -> str | None:
    with database.engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def upgrade(database: Database, url: str) -> str:
    cfg = alembic_config(url)
    with database.engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # Web and worker may start together: only one migrates, the other waits, then finds nothing to do.
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MIGRATION_LOCK})
        tables = set(inspect(conn).get_table_names())
        cfg.attributes["connection"] = conn
        if "realtors" in tables and "alembic_version" not in tables:
            # A database made by create_all(): if it already matches the models, adopt it at head;
            # otherwise it predates migrations, so adopt it at the baseline and upgrade from there.
            from alembic.autogenerate import compare_metadata

            from real_agent.app.db import Base

            drift = compare_metadata(MigrationContext.configure(conn), Base.metadata)
            at = "head" if not drift else BASELINE
            log.warning("Database has tables but no migration history; marking it as revision %s.", at)
            command.stamp(cfg, at)
        command.upgrade(cfg, "head")
    rev = current(database)
    log.info("Database at revision %s", rev)
    return rev


def prepare(database: Database, url: str, auto_migrate: bool) -> None:
    """On startup: migrate, or refuse to run against an out-of-date schema."""
    if auto_migrate:
        upgrade(database, url)
        return
    have, want = current(database), head()
    if have != want:
        raise RuntimeError(f"Database is at revision {have}, code expects {want}. Run `real-agent migrate`.")


def make_revision(url: str, message: str) -> None:
    """Autogenerate a new migration by comparing the models with a database at head."""
    cfg = alembic_config(url)
    command.revision(cfg, message=message, autogenerate=True)
