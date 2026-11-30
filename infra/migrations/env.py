"""Alembic environment. Migrations are plain SQL (op.execute); no ORM models are required."""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from services.gateway.db import to_sqlalchemy_url

config = context.config
if config.config_file_name is not None:
    # disable_existing_loggers=False: otherwise running migrations in-process (tests, tools) silences
    # the gateway's own loggers, e.g. accesspilot.access.
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _url() -> str:
    url = config.attributes.get('database_url') or os.getenv('DATABASE_URL', '')
    if not url:
        raise RuntimeError('DATABASE_URL is not set; refusing to guess a database')
    return to_sqlalchemy_url(url)


def run_migrations_offline() -> None:
    context.configure(url=_url(), literal_binds=True, dialect_opts={'paramstyle': 'named'})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
