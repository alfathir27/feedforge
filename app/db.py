"""Engines and tenant-scoped sessions.

Every transaction a TenantSession begins runs

    SELECT set_config('app.tenant_id', <tenant>, true)

from an `after_begin` listener. `true` makes it transaction-local (the
parameterizable form of SET LOCAL), so it cannot leak to the next user of a
pooled connection, and it is re-applied after every commit because SQLAlchemy
autobegins a new transaction and fires `after_begin` again.

The tenant lives on the Session (`session.info`), not in a ContextVar. FastAPI
runs sync dependencies and sync endpoints in different threadpool calls, each
with a *copy* of the context, so a ContextVar set in a dependency is not
reliably visible to the endpoint (and cannot be reset from another context).
Binding the tenant to the Session object removes that whole class of bug.

Two layers, on purpose:
* DB layer: no tenant -> app.tenant_id = '' -> policy compares with NULL ->
  zero rows / WITH CHECK failure. Fails closed even if the app layer is buggy.
* App layer: a TenantSession without a tenant refuses to execute statements
  (MissingTenantContextError), so a missing context is a loud bug, not "no data".
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction, sessionmaker

TENANT_INFO_KEY = "tenant_id"
_SET_TENANT = text("SELECT set_config('app.tenant_id', :tenant_id, true)")


class MissingTenantContextError(RuntimeError):
    """A tenant-scoped session was used without a tenant."""


class TenantSession(Session):
    @property
    def tenant_id(self) -> uuid.UUID:
        value = self.info.get(TENANT_INFO_KEY)
        if not isinstance(value, uuid.UUID):
            raise MissingTenantContextError("this session is not bound to a tenant")
        return value


@event.listens_for(TenantSession, "after_begin")
def _scope_transaction_to_tenant(
    session: Session, transaction: SessionTransaction, connection: Connection
) -> None:
    if connection.get_execution_options().get("isolation_level") == "AUTOCOMMIT":
        # set_config(..., true) outside a transaction block lasts one statement.
        raise RuntimeError("tenant sessions must not run in AUTOCOMMIT mode")
    value = session.info.get(TENANT_INFO_KEY)
    tenant = str(value) if isinstance(value, uuid.UUID) else ""
    connection.execute(_SET_TENANT, {"tenant_id": tenant})


@event.listens_for(TenantSession, "do_orm_execute")
def _refuse_unscoped_statements(state: ORMExecuteState) -> None:
    if not isinstance(state.session.info.get(TENANT_INFO_KEY), uuid.UUID):
        raise MissingTenantContextError("statement issued on a session without a tenant")


def make_engine(dsn: str, **kwargs: Any) -> Engine:
    if kwargs.get("isolation_level") == "AUTOCOMMIT":
        raise ValueError("AUTOCOMMIT engines would silently drop the tenant scope")
    return create_engine(dsn, pool_pre_ping=True, **kwargs)


def tenant_sessionmaker(engine: Engine) -> sessionmaker[TenantSession]:
    return sessionmaker(bind=engine, class_=TenantSession, expire_on_commit=False)


@contextmanager
def tenant_session(
    factory: sessionmaker[TenantSession], tenant_id: uuid.UUID
) -> Iterator[TenantSession]:
    if not isinstance(tenant_id, uuid.UUID):
        raise TypeError("tenant_id must be a uuid.UUID")
    session = factory(info={TENANT_INFO_KEY: tenant_id})
    try:
        yield session
    finally:
        session.close()
