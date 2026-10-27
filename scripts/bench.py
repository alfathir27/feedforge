"""Upsert benchmark: 10k products, first run (inserts) and replay (all skipped),
then EXPLAIN of a policy-filtered query to show the tenant-leading index is used.

    uv run python -m scripts.bench   (needs the dev DB migrated; creates tenant 'bench')
"""

from __future__ import annotations

import io
import json
import time
import uuid

from sqlalchemy import text

from app.config import Settings
from app.db import make_engine, tenant_session, tenant_sessionmaker
from app.ingest.fetch import FetchResult
from app.ingest.pipeline import IngestDeps, run_feed
from app.ingest.retry import SystemClock
from app.models import FeedSource

N = 10_000


class StaticFetcher:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult:
        return FetchResult(not_modified=False, body=io.BytesIO(self.body))


def main() -> None:
    settings = Settings()
    owner = make_engine(settings.owner_dsn)
    app = make_engine(settings.app_dsn)
    with owner.begin() as conn:
        tenant_id = conn.execute(
            text(
                "INSERT INTO tenant (slug, name) VALUES ('bench', 'Bench') "
                "ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name RETURNING id"
            )
        ).scalar_one()
    factory = tenant_sessionmaker(app)
    feed_id = uuid.uuid4()
    with tenant_session(factory, tenant_id) as s:
        s.add(FeedSource(id=feed_id, tenant_id=tenant_id, name="bench", kind="json",
                         url="https://feeds.example.com/bench.ndjson", field_map={},
                         options={}, full_feed=True, interval_seconds=3600, active=True))
        s.commit()

    body = "\n".join(
        json.dumps({"id": f"b-{i}", "title": f"Bench {i}", "price": f"{i % 500}.99",
                    "currency": "EUR", "in_stock": i % 3 != 0})
        for i in range(N)
    ).encode()
    deps = IngestDeps(fetcher=StaticFetcher(body), clock=SystemClock())

    for label in ("first run", "replay"):
        started = time.perf_counter()
        with tenant_session(factory, tenant_id) as s:
            r = run_feed(s, feed_id, deps)
        elapsed = time.perf_counter() - started
        print(f"{label}: {elapsed:.2f}s  inserted={r.inserted} updated={r.updated} "
              f"skipped={r.skipped}")

    with tenant_session(factory, tenant_id) as s:
        s.execute(text("ANALYZE product"))
        plan = s.execute(
            text("EXPLAIN SELECT * FROM product WHERE external_id = 'b-42'")
        ).scalars().all()
        print("\n".join(plan))
    app.dispose()
    owner.dispose()


if __name__ == "__main__":
    main()
