import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.database import Base, register_sqlite_pragmas
from app.config import settings
import app.models  # noqa: F401 — register all models on Base.metadata
from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Resolve the target URL: DATABASE_URL env var wins, then app settings,
# then the alembic.ini placeholder. Settings is the source of truth for
# the app, so it must be the source of truth for migrations too.
_db_url = __import__("os").getenv("DATABASE_URL") or settings.DATABASE_URL
config.set_main_option("sqlalchemy.url", _db_url)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
# from myapp import mymodel
# target_metadata = mymodel.Base.metadata
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    import os

    db_url = os.getenv("DATABASE_URL")
    if db_url:
        config.set_main_option("sqlalchemy.url", db_url)

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    # Apply the same SQLite PRAGMAs as the app (WAL / busy_timeout / FK ON)
    # so migrations run under identical connection semantics.
    effective_url = config.get_main_option("sqlalchemy.url") or ""
    if effective_url.startswith("sqlite"):
        register_sqlite_pragmas(connectable)

    with connectable.connect() as connection:
        # Fast-forward never-migrated databases to the last historical
        # revision. The pre-consolidation chain assumed an app-bootstrapped
        # (create_all) schema and crashes on an empty database ("no such
        # table: users" in d73730cf1020). Stamping lets consolidation
        # revision e5c1a9d47f20 build the complete schema in one step.
        # Databases that already carry alembic_version are untouched.
        import sqlalchemy as sa

        if not sa.inspect(connection).has_table("alembic_version"):
            connection.execute(sa.text(
                "CREATE TABLE IF NOT EXISTS alembic_version "
                "(version_num VARCHAR(32) NOT NULL, PRIMARY KEY (version_num))"
            ))
            connection.execute(sa.text(
                "INSERT INTO alembic_version (version_num) VALUES ('d73730cf1020')"
            ))
            connection.commit()

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,            # detect column type changes
            compare_server_default=True,  # detect default value changes
        )

        with context.begin_transaction():
            context.run_migrations()

        # SQLite runs with non-transactional DDL: alembic's begin_transaction
        # is a no-op here, so the alembic_version UPDATE would otherwise be
        # rolled back when the NullPool connection closes. Commit explicitly.
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
