"""Fixtures: ONE shared schema, two tenants, RLS on, real PostgreSQL.

Connection strings default to the local feedforge_test database created by
scripts/setup_db.sql; override with FEEDFORGE_TEST_{APP,OWNER,WORKER}_DSN.
There is no skip-if-no-database: without Postgres these tests must fail.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.db import TenantSession, make_engine, tenant_sessionmaker

ROOT = Path(__file__).resolve().parent.parent
_DB = "127.0.0.1:5432/feedforge_test"
APP_DSN = os.environ.get(
    "FEEDFORGE_TEST_APP_DSN", f"postgresql+psycopg://feedforge_app:feedforge_app_dev@{_DB}"
)
OWNER_DSN = os.environ.get(
    "FEEDFORGE_TEST_OWNER_DSN", f"postgresql+psycopg://feedforge_owner:feedforge_owner_dev@{_DB}"
)
WORKER_DSN = os.environ.get(
    "FEEDFORGE_TEST_WORKER_DSN",
    f"postgresql+psycopg://feedforge_worker:feedforge_worker_dev@{_DB}",
)


@dataclass(frozen=True)
class Tenants:
    a: uuid.UUID  # slug "acme"
    b: uuid.UUID  # slug "globex"


@pytest.fixture(scope="session")
def migrated() -> None:
    # A SQL_ASCII database makes psycopg return bytes for text columns, which
    # shows up as confusing failures far from the cause. Fail here instead.
    probe = create_engine(OWNER_DSN, poolclass=NullPool)
    try:
        with probe.connect() as conn:
            encoding = conn.execute(text("SHOW server_encoding")).scalar_one()
    finally:
        probe.dispose()
    assert encoding == "UTF8", (
        f"test database encoding is {encoding}, expected UTF8; "
        "recreate it with scripts/setup_db.sql"
    )

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = OWNER_DSN
    cfg.attributes["skip_logging"] = True
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def owner_engine(migrated: None) -> Iterator[Engine]:
    engine = make_engine(OWNER_DSN)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_engine(migrated: None) -> Iterator[Engine]:
    engine = make_engine(APP_DSN, pool_size=5, max_overflow=5)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def worker_engine(migrated: None) -> Iterator[Engine]:
    engine = make_engine(WORKER_DSN, pool_size=3, max_overflow=0)
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def app_factory(app_engine: Engine) -> sessionmaker[TenantSession]:
    return tenant_sessionmaker(app_engine)


@pytest.fixture
def clean_db(owner_engine: Engine) -> None:
    # TRUNCATE is not subject to RLS; the owner may truncate its own tables.
    with owner_engine.begin() as conn:
        conn.execute(text("TRUNCATE tenant, app_user CASCADE"))


@pytest.fixture
def tenants(clean_db: None, owner_engine: Engine) -> Tenants:
    with owner_engine.begin() as conn:
        a = conn.execute(
            text("INSERT INTO tenant (slug, name) VALUES ('acme', 'Acme') RETURNING id")
        ).scalar_one()
        b = conn.execute(
            text("INSERT INTO tenant (slug, name) VALUES ('globex', 'Globex') RETURNING id")
        ).scalar_one()
    return Tenants(a=a, b=b)


@pytest.fixture
def tenant_api(tenants: Tenants, test_settings: Settings) -> Iterator[Any]:
    """An app with clients for the apex, acme and globex hosts (tests.apiclient.Api)."""
    from app.main import create_app
    from tests.apiclient import open_api

    with open_api(create_app(test_settings), tenants) as api:
        yield api


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        app_dsn=APP_DSN,
        owner_dsn=OWNER_DSN,
        worker_dsn=WORKER_DSN,
        pool_size=2,
        max_overflow=2,
        base_domains=("feedforge.test",),
        secret_key=SecretStr("test-secret-key"),
        admin_token=SecretStr("test-admin-token"),
    )
