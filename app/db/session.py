"""Where the database is, and how its tables come to exist and change.

DATABASE_URL comes from the settings (app/config.py): built from DB_HOST and the other parts on AWS
(RDS), set whole by the tests. Nothing else names a server.

Since step 5c the tables are made and changed by migrations (Alembic, app/db/migrations): numbered
steps, each one applied once, recorded in the table `alembic_version`. init_db() applies whatever is
missing. A database made without migrations (with create_all, no `alembic_version`) is first marked as being
at the baseline (0001), then brought forward, so its data is kept.
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

# Connections kept open per process. A Lambda works on one message at a time, so it needs very few (DB_POOL_SIZE=1),
# and with many Lambdas at once the small database's connection limit is the one that matters.
engine = create_engine(settings.database_url, pool_pre_ping=True, pool_size=settings.db_pool_size,
                       max_overflow=settings.db_max_overflow)
SessionLocal = sessionmaker(engine, expire_on_commit=False)

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
BASELINE = "0001"  # the first migration
MIGRATE_LOCK = 4_042_002  # one migration at a time (the API and a script may start together)


def init_db() -> None:
    """Bring the database to the latest version. Safe to run again, and from several processes."""
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": MIGRATE_LOCK})
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))  # similar past cases
        cfg = Config(str(ALEMBIC_INI))
        cfg.attributes["connection"] = conn
        cfg.attributes["configure_logger"] = False  # keep the caller's logging as it is
        tables = inspect(conn)
        if tables.has_table("files") and not tables.has_table("alembic_version"):
            command.stamp(cfg, BASELINE)  # made by create_all: it already has the baseline
        command.upgrade(cfg, "head")
        # LangGraph's checkpoint tables (its own migrations), still under our lock so two
        # processes starting together do not both create them.
        from app.agents.checkpoint import setup

        setup()


def session() -> Session:
    return SessionLocal()


if __name__ == "__main__":  # python -m app.db.session
    init_db()
    with engine.connect() as c:
        print(f"database at version {c.execute(text('select version_num from alembic_version')).scalar()}")
