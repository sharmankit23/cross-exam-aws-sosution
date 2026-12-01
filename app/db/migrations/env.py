"""Alembic's entry point: which database, and which table definitions to compare it with."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.config import settings
from app.db.models import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

# The one place that knows where the database is: app/config.py.
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Write the SQL instead of running it (alembic upgrade head --sql)."""
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"}, compare_type=True,
                      include_name=include_name)
    with context.begin_transaction():
        context.run_migrations()


# Tables that are not ours: LangGraph's checkpoints (step 6c) migrate themselves. Without this,
# autogenerate sees them in the database but not in our models, and writes a migration that DROPS
# them, and with them every agent waiting for a person.
NOT_OURS = ("checkpoint",)


def include_name(name, type_, parent_names) -> bool:
    return not (type_ == "table" and name and name.startswith(NOT_OURS))


def run_migrations_online() -> None:
    connectable = config.attributes.get("connection")
    if connectable is not None:  # init_db() passes its own connection
        context.configure(connection=connectable, target_metadata=target_metadata, compare_type=True,
                          include_name=include_name)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = engine_from_config(config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.",
                                poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True,
                          include_name=include_name)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
