"""Alembic environment.

The URL is read from the same typed settings as the application, so a migration
cannot accidentally target a different database than the one the engine uses.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from app.core.config import get_settings
from app.db import models  # noqa: F401 - import registers every table
from app.db.base import Base
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

settings = get_settings()

#: The application's own connection string is the default target, but a test or
#: local script that names a disposable database must reach *that* database.  The
#: pytest suite maps this variable for its own process; honouring it here means a
#: script that runs Alembic directly cannot fall through to ``backend/.env`` and
#: migrate the live schema by accident.
target_url = os.environ.get("AETRIX_TEST_DATABASE_URL") or settings.database.dsn()
config.set_main_option("sqlalchemy.url", target_url.replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=target_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
