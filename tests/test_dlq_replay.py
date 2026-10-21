"""POST /dead-letters/{id}/replay: resolve once, enqueue once, audit once."""

from __future__ import annotations

import random
import threading
import uuid

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import sessionmaker

from app import audit
from app.db import TenantSession, tenant_session
from app.ingest.errors import PermanentFetchError
from app.ingest.pipeline import IngestDeps, run_feed
from app.models import DeadLetter, Product
from app.repo import deadletter
from tests.apiclient import Api, staff
from tests.conftest import Tenants
from tests.fakes import FakeClock, FakeFetcher, products_json
from tests.support import count, create_feed


def run(
    factory: sessionmaker[TenantSession], tenant: uuid.UUID, feed: uuid.UUID, fetcher: FakeFetcher
) -> None:
    deps = IngestDeps(fetcher=fetcher, clock=FakeClock(), rng=random.Random(1))
    with tenant_session(factory, tenant) as s:
        run_feed(s, feed, deps)


def letters(factory: sessionmaker[TenantSession], tenant: uuid.UUID) -> list[DeadLetter]:
    with tenant_session(factory, tenant) as s:
        return list(s.scalars(select(DeadLetter).order_by(DeadLetter.created_at)))


def fetch_dead_letter(
    factory: sessionmaker[TenantSession], tenant: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    """A feed whose fetch failed permanently: returns (feed id, dead letter id)."""
    feed = create_feed(factory, tenant)
    run(factory, tenant, feed, FakeFetcher(lambda _n: PermanentFetchError("410 gone")))
    [letter] = letters(factory, tenant)
    assert letter.kind == "fetch"
    return feed, letter.id


def jobs_for(factory: sessionmaker[TenantSession], tenant: uuid.UUID, feed: uuid.UUID) -> int:
    return count(
        factory, tenant, "SELECT count(*) FROM ingest_job WHERE feed_source_id = :f", f=feed
    )


def replay_audits(factory: sessionmaker[TenantSession], tenant: uuid.UUID) -> int:
    return count(
        factory, tenant, "SELECT count(*) FROM audit_log WHERE action = 'dead_letter.replayed'"
    )


def test_replay_resolves_enqueues_and_audits_exactly_once(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    feed, dl = fetch_dead_letter(app_factory, api.tenants.a)

    r = api.acme.post(f"/dead-letters/{dl}/replay", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["kind"], body["queued"], body["feed_source_id"]) == ("fetch", True, str(feed))
    assert body["job_id"] is not None

    [letter] = letters(app_factory, api.tenants.a)
    assert letter.resolved_at is not None
    assert jobs_for(app_factory, api.tenants.a, feed) == 1
    assert replay_audits(app_factory, api.tenants.a) == 1
    assert api.acme.get("/dead-letters", headers=h).json() == []

    again = api.acme.post(f"/dead-letters/{dl}/replay", headers=h)
    assert again.status_code == 409
    assert jobs_for(app_factory, api.tenants.a, feed) == 1
    assert replay_audits(app_factory, api.tenants.a) == 1
    [letter_after] = letters(app_factory, api.tenants.a)
    assert letter_after.resolved_at == letter.resolved_at


def test_replay_reuses_an_already_active_job(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    feed, dl = fetch_dead_letter(app_factory, api.tenants.a)
    job_id = api.acme.post(f"/feeds/{feed}/run", headers=h).json()["job_id"]

    body = api.acme.post(f"/dead-letters/{dl}/replay", headers=h).json()
    assert (body["queued"], body["job_id"]) == (False, job_id)
    assert jobs_for(app_factory, api.tenants.a, feed) == 1


def test_replay_is_tenant_scoped_and_role_checked(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    _, dl = fetch_dead_letter(app_factory, api.tenants.a)
    hb = staff(api, api.tenants.b, api.globex, "ops@globex.test")
    assert api.globex.post(f"/dead-letters/{dl}/replay", headers=hb).status_code == 404
    assert api.globex.post(f"/dead-letters/{uuid.uuid4()}/replay", headers=hb).status_code == 404
    member = staff(api, api.tenants.a, api.acme, "viewer@acme.test", role="member")
    assert api.acme.post(f"/dead-letters/{dl}/replay", headers=member).status_code == 403
    [letter] = letters(app_factory, api.tenants.a)
    assert letter.resolved_at is None


def test_row_replay_reingests_one_record_after_a_mapping_fix(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    feed = create_feed(app_factory, api.tenants.a)
    body = products_json(3, row1={"title": "", "name": "Fixed title"})
    run(app_factory, api.tenants.a, feed, FakeFetcher.constant(body))
    [letter] = letters(app_factory, api.tenants.a)
    assert letter.kind == "row" and letter.payload["raw"]["id"] == "sku-1"

    # Same mapping: still invalid -> 422, and the entry stays open.
    r = api.acme.post(f"/dead-letters/{letter.id}/replay", headers=h)
    assert r.status_code == 422
    assert letters(app_factory, api.tenants.a)[0].resolved_at is None
    assert replay_audits(app_factory, api.tenants.a) == 0

    with tenant_session(app_factory, api.tenants.a) as s:
        s.execute(
            text("UPDATE feed_source SET field_map = CAST(:m AS jsonb) WHERE id = :f"),
            {"m": '{"title": "name"}', "f": feed},
        )
        s.commit()
    r = api.acme.post(f"/dead-letters/{letter.id}/replay", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["external_id"] == "sku-1" and r.json()["job_id"] is None
    with tenant_session(app_factory, api.tenants.a) as s:
        product = s.scalars(select(Product).where(Product.external_id == "sku-1")).one()
    assert product.title == "Fixed title" and product.feed_source_id == feed
    assert jobs_for(app_factory, api.tenants.a, feed) == 0
    assert replay_audits(app_factory, api.tenants.a) == 1


def test_row_replay_refuses_to_overwrite_newer_data(
    tenant_api: Api, app_factory: sessionmaker[TenantSession]
) -> None:
    api = tenant_api
    h = staff(api, api.tenants.a, api.acme, "ops@acme.test")
    feed = create_feed(app_factory, api.tenants.a)
    bad = products_json(3, row1={"price": "free", "cost": "7.00"})
    run(app_factory, api.tenants.a, feed, FakeFetcher.constant(bad))
    [letter] = letters(app_factory, api.tenants.a)
    # The partner fixed the row; the next run ingested sku-1 at 5.00.
    run(app_factory, api.tenants.a, feed, FakeFetcher.constant(products_json(3, price="5.00")))
    # A mapping under which the old record *is* valid (price from "cost"):
    # replaying it now would write Monday's 7.00 over Wednesday's 5.00.
    with tenant_session(app_factory, api.tenants.a) as s:
        s.execute(
            text("UPDATE feed_source SET field_map = CAST(:m AS jsonb) WHERE id = :f"),
            {"m": '{"price": "cost"}', "f": feed},
        )
        s.commit()

    r = api.acme.post(f"/dead-letters/{letter.id}/replay", headers=h)
    assert r.status_code == 409
    assert "superseded" in r.json()["detail"]
    with tenant_session(app_factory, api.tenants.a) as s:
        price = s.scalars(select(Product.price_cents).where(Product.external_id == "sku-1")).one()
    assert price == 500
    assert letters(app_factory, api.tenants.a)[0].resolved_at is None


def test_concurrent_replays_resolve_once(
    tenants: Tenants, app_factory: sessionmaker[TenantSession]
) -> None:
    feed, dl = fetch_dead_letter(app_factory, tenants.a)
    actor = audit.Actor("user", str(uuid.uuid4()))
    outcome: dict[str, object] = {}

    first = app_factory(info={"tenant_id": tenants.a})
    try:
        deadletter.replay(first, dl, actor=actor)  # holds the row lock, not committed

        def second() -> None:
            with tenant_session(app_factory, tenants.a) as s:
                try:
                    deadletter.replay(s, dl, actor=actor)
                    s.commit()
                    outcome["second"] = "ok"
                except deadletter.ReplayError as exc:
                    s.rollback()
                    outcome["second"] = exc.status

        t = threading.Thread(target=second)
        t.start()
        t.join(timeout=1.0)
        assert t.is_alive(), "the second replay must wait for the first one's row lock"
        first.commit()
        t.join(timeout=10.0)
        assert not t.is_alive()
    finally:
        first.close()

    assert outcome["second"] == 409
    assert jobs_for(app_factory, tenants.a, feed) == 1
    assert replay_audits(app_factory, tenants.a) == 1


def test_no_new_security_definer_functions(owner_engine: Engine) -> None:
    """Replay (and the other API routes) runs on plain RLS."""
    with owner_engine.connect() as conn:
        definers = set(
            conn.execute(
                text(
                    "SELECT p.proname FROM pg_proc p "
                    "JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'public' AND p.prosecdef"
                )
            ).scalars()
        )
    assert definers == {"resolve_tenant", "auth_lookup"}
