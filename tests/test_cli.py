"""Operator CLI against the real database (owner role, as in production)."""

from __future__ import annotations

import io
import random
import re
import uuid

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import sessionmaker

from app.auth import lookup_api_key
from app.cli import main
from app.db import TenantSession, tenant_session
from app.ingest.errors import PermanentFetchError
from app.ingest.pipeline import IngestDeps, run_feed
from app.models import ApiKey
from tests.conftest import Tenants
from tests.fakes import FakeClock, FakeFetcher
from tests.support import count, create_feed


def cli(engine: Engine, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), engine=engine, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def create_key(engine: Engine, slug: str = "acme") -> tuple[str, str, str]:
    """Returns (key id, plaintext, full output)."""
    code, out, _ = cli(engine, "apikey", "create", "--tenant", slug, "--role", "portal")
    assert code == 0
    key_id = re.search(r"created api key ([0-9a-f-]{36})", out)
    keys = re.findall(r"^ff_[0-9a-f]{12}_\S+$", out, flags=re.MULTILINE)
    assert key_id is not None and len(keys) == 1
    return key_id.group(1), keys[0], out


def test_tenant_create_and_list(clean_db: None, owner_engine: Engine) -> None:
    code, out, _ = cli(owner_engine, "tenant", "create", "initech", "--name", "Initech")
    assert code == 0 and out.startswith("created tenant initech ")
    code, _, err = cli(owner_engine, "tenant", "create", "initech", "--name", "Again")
    assert code == 1 and "already taken" in err
    code, _, err = cli(owner_engine, "tenant", "create", "www", "--name", "Reserved")
    assert code == 1 and "reserved" in err
    code, out, _ = cli(owner_engine, "tenant", "list")
    assert code == 0 and "initech  Initech" in out


def test_apikey_create_then_revoke(
    tenants: Tenants, owner_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    key_id, plaintext, _ = create_key(owner_engine)
    with tenant_session(app_factory, tenants.a) as s:
        assert lookup_api_key(s, plaintext) is not None

    # No --tenant: the CLI finds the key's tenant itself.
    code, out, _ = cli(owner_engine, "apikey", "revoke", key_id)
    assert code == 0 and "revoked api key" in out and "tenant=acme" in out

    with tenant_session(app_factory, tenants.a) as s:
        key = s.get(ApiKey, uuid.UUID(key_id))
        assert key is not None and key.revoked_at is not None
        assert lookup_api_key(s, plaintext) is None

    code, _, err = cli(owner_engine, "apikey", "revoke", key_id, "--tenant", "acme")
    assert code == 1 and "already revoked" in err
    code, _, err = cli(owner_engine, "apikey", "revoke", str(uuid.uuid4()))
    assert code == 1 and "not found" in err


def test_revoke_with_the_wrong_tenant_does_not_find_the_key(
    tenants: Tenants, owner_engine: Engine
) -> None:
    key_id, _, _ = create_key(owner_engine, "acme")
    code, _, err = cli(owner_engine, "apikey", "revoke", key_id, "--tenant", "globex")
    assert code == 1 and "not found" in err


def test_plaintext_is_printed_once_and_never_again(
    tenants: Tenants, owner_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    key_id, plaintext, created_out = create_key(owner_engine)
    secret = plaintext.split("_", 2)[2]
    assert created_out.count(plaintext) == 1

    later = [
        cli(owner_engine, "apikey", "list", "--tenant", "acme"),
        cli(owner_engine, "apikey", "revoke", key_id),
        cli(owner_engine, "apikey", "list", "--tenant", "acme"),
        cli(owner_engine, "apikey", "revoke", key_id),
        cli(owner_engine, "tenant", "list"),
    ]
    prefix = plaintext.split("_")[1]
    assert f"prefix={prefix}" in later[0][1]
    for _, out, err in later:
        assert secret not in out and secret not in err
    # Nor anywhere in the audit trail.
    with tenant_session(app_factory, tenants.a) as s:
        details = s.execute(text("SELECT detail::text FROM audit_log")).scalars().all()
    assert details and all(secret not in d for d in details)


def test_feed_enqueue_is_idempotent_and_audited(
    tenants: Tenants, owner_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    code, out, _ = cli(owner_engine, "feed", "enqueue", "--tenant", "acme", "--feed", str(feed))
    assert code == 0 and out.startswith("queued job ")
    code, out, _ = cli(owner_engine, "feed", "enqueue", "--tenant", "acme", "--feed", str(feed))
    assert code == 0 and "already has an active job" in out
    assert count(app_factory, tenants.a, "SELECT count(*) FROM ingest_job") == 1
    assert count(
        app_factory, tenants.a,
        "SELECT count(*) FROM audit_log WHERE action = 'feed.run_requested' "
        "AND actor_kind = 'system' AND actor_id = 'cli'",
    ) == 2
    # Another tenant's feed id is not found under this tenant.
    code, _, err = cli(owner_engine, "feed", "enqueue", "--tenant", "globex", "--feed", str(feed))
    assert code == 1 and "not found" in err


def test_dlq_list_is_tenant_scoped(
    tenants: Tenants, owner_engine: Engine, app_factory: sessionmaker[TenantSession]
) -> None:
    feed = create_feed(app_factory, tenants.a)
    deps = IngestDeps(
        fetcher=FakeFetcher(lambda _n: PermanentFetchError("410 gone")),
        clock=FakeClock(),
        rng=random.Random(3),
    )
    with tenant_session(app_factory, tenants.a) as s:
        run_feed(s, feed, deps)

    code, out, _ = cli(owner_engine, "dlq", "list", "--tenant", "acme")
    assert code == 0 and "  fetch  " in out and "410 gone" in out
    assert out.strip().endswith("1 open dead letter(s)")
    code, out, _ = cli(owner_engine, "dlq", "list", "--tenant", "globex")
    assert code == 0 and out.strip() == "0 open dead letter(s)"


def test_unknown_tenant_and_usage_errors(tenants: Tenants, owner_engine: Engine) -> None:
    code, _, err = cli(owner_engine, "dlq", "list", "--tenant", "nope")
    assert code == 1 and "no tenant" in err
    with pytest.raises(SystemExit) as exc:
        cli(owner_engine, "apikey", "create", "--tenant", "acme", "--role", "superuser")
    assert exc.value.code == 2
