"""Migrations build exactly the schema the models describe, on SQLite and (when available) Postgres.

Postgres tests run when TEST_DATABASE_URL points at an empty, throwaway database, e.g.
TEST_DATABASE_URL=postgresql://postgres@localhost:5433/real_test pytest tests/test_migrations.py
"""

import os

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, select, text

from real_agent.app import migrate
from real_agent.app.config import AppConfig
from real_agent.app.db import Base, CoordListing, Database, Realtor
from real_agent.app.seed import seed_demo


def _fresh(url: str) -> Database:
    cfg = AppConfig(database_url=url)
    cfg.validate()
    return Database(cfg.database_url), cfg.database_url


def _drift(database: Database) -> list:
    with database.engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)


def test_sqlite_migrations_match_models(tmp_path):
    database, url = _fresh(f"sqlite:///{tmp_path}/m.db")
    assert migrate.upgrade(database, url) == migrate.head()
    assert _drift(database) == []
    assert migrate.upgrade(database, url) == migrate.head()  # second run is a no-op


def test_legacy_create_all_database_is_adopted(tmp_path):
    database, url = _fresh(f"sqlite:///{tmp_path}/legacy.db")
    Base.metadata.create_all(database.engine)
    with database.session() as s:
        seed_demo(s)
    assert migrate.upgrade(database, url) == migrate.head()
    with database.session() as s:
        assert s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")) is not None


def test_prepare_refuses_old_schema_when_auto_migrate_is_off(tmp_path):
    database, url = _fresh(f"sqlite:///{tmp_path}/old.db")
    with pytest.raises(RuntimeError, match="real-agent migrate"):
        migrate.prepare(database, url, auto_migrate=False)


PG = os.environ.get("TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not PG, reason="set TEST_DATABASE_URL to an empty Postgres database")


@needs_pg
def test_postgres_upgrade_downgrade_and_rls():
    database, url = _fresh(PG)
    with database.engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    assert migrate.upgrade(database, url) == migrate.head()
    assert _drift(database) == []
    with database.engine.connect() as conn:
        off = conn.execute(text("SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                "WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity")).all()
    assert off == []
    with database.session() as s:  # the app (table owner) still reads and writes normally
        seed_demo(s)
        assert len(s.scalars(select(CoordListing)).all()) == 4
    cfg = migrate.alembic_config(url)
    with database.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "base")
    assert set(inspect(database.engine).get_table_names()) <= {"alembic_version"}


@needs_pg
def test_postgres_full_app_flow():
    """The web app end to end on Postgres: seed, sign in, open every coordinator page."""
    import re

    from fastapi.testclient import TestClient

    from real_agent.app.web import create_app

    database, url = _fresh(PG)
    with database.engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    cfg = AppConfig(database_url=PG)
    cfg.validate()
    app = create_app(cfg, start_worker=False)
    c = TestClient(app)
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
        ids = [l.id for l in s.scalars(select(CoordListing))]
    c.post("/login/dev", data={"realtor_id": rid})
    for path in ["/listings", "/actions", "/vendors", "/rules", "/listings/new", "/inbox"] + \
            [f"/listings/{i}" for i in ids] + [f"/listings/{i}/costs" for i in ids]:
        assert c.get(path).status_code == 200, path
    tok = re.search(r'name="csrf_token" value="([0-9a-f]+)"', c.get("/rules").text).group(1)
    r = c.post("/listings/new", data={"csrf_token": tok, "address": "1 PG Way", "scope": ["paint"]},
               follow_redirects=False)
    assert r.status_code == 303 and c.get(r.headers["location"]).status_code == 200


def test_pre_migration_database_is_upgraded_from_baseline(tmp_path):
    """A database made by create_all() before migrations existed gets the later columns added."""
    from alembic import command as cmd

    database, url = _fresh(f"sqlite:///{tmp_path}/old.db")
    cfg = migrate.alembic_config(url)
    with database.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        cmd.upgrade(cfg, migrate.BASELINE)
        conn.execute(text("DROP TABLE alembic_version"))
    assert migrate.upgrade(database, url) == migrate.head()
    assert _drift(database) == []
