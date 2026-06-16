"""Alembic environment. Migrations are raw SQL; there is no autogenerate.

Autogenerate does not understand policies, FORCE RLS, grants or default
privileges, which is most of what matters in this schema.
"""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool, text

config = context.config
if config.config_file_name is not None and not config.attributes.get("skip_logging"):
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _dsn() -> str:
    explicit = config.attributes.get("dsn")
    if isinstance(explicit, str):
        return explicit
    env = os.environ.get("FEEDFORGE_OWNER_DSN")
    if env:
        return env
    from app.config import Settings

    return Settings().owner_dsn


def run_migrations_online() -> None:
    engine = create_engine(_dsn(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        is_super, bypass = connection.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
        ).one()
        if is_super or bypass:
            # Tables created by a superuser would be owned by it, and FORCE RLS
            # would be meaningless for that owner. Refuse instead of drifting.
            raise RuntimeError(
                "run migrations as feedforge_owner, not as a superuser/BYPASSRLS role"
            )
        # The check above autobegan a transaction; end it so Alembic owns the
        # transaction boundaries (otherwise the migrations would run inside it
        # and be rolled back when the connection closes).
        connection.commit()
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("offline mode is not supported; migrations run against a live database")
run_migrations_online()
