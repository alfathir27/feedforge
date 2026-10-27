"""Seed the dev database: 2 tenants, 1 staff user each, 3 feed sources.

    uv run python -m scripts.seed
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from app.auth import hash_password
from app.config import Settings
from app.db import make_engine, tenant_session, tenant_sessionmaker
from app.models import FeedSource

TENANTS = {"acme": "Acme Retail", "globex": "Globex Wholesale"}
FEEDS = [
    ("acme", "json", "https://feeds.example.com/acme/products.ndjson", {}),
    ("acme", "csv", "https://feeds.example.com/acme/legacy.csv",
     {"delimiter": ";", "encoding": "cp1252", "default_currency": "EUR"}),
    ("globex", "xml", "https://partner.example.net/globex/feed.xml", {"record_tag": "item"}),
]


def main() -> None:
    settings = Settings()
    owner = make_engine(settings.owner_dsn)
    factory = tenant_sessionmaker(owner)
    ids: dict[str, uuid.UUID] = {}
    with owner.begin() as conn:
        for slug, name in TENANTS.items():
            ids[slug] = conn.execute(
                text(
                    "INSERT INTO tenant (slug, name) VALUES (:s, :n) "
                    "ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name RETURNING id"
                ),
                {"s": slug, "n": name},
            ).scalar_one()
            user_id = conn.execute(
                text(
                    "INSERT INTO app_user (email, password_hash) VALUES (:e, :h) "
                    "ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email RETURNING id"
                ),
                {"e": f"ops@{slug}.test", "h": hash_password("dev-password-123")},
            ).scalar_one()
            conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids[slug])}
            )
            conn.execute(
                text(
                    "INSERT INTO membership (tenant_id, user_id, role) VALUES (:t, :u, 'owner') "
                    "ON CONFLICT DO NOTHING"
                ),
                {"t": ids[slug], "u": user_id},
            )
    for slug, kind, url, options in FEEDS:
        with tenant_session(factory, ids[slug]) as s:
            s.add(
                FeedSource(
                    id=uuid.uuid4(), tenant_id=ids[slug], name=f"{slug} {kind}", kind=kind,
                    url=url, field_map={}, options=options, full_feed=True,
                    interval_seconds=3600, active=True,
                )
            )
            s.commit()
    owner.dispose()
    print("seeded:", {slug: str(t) for slug, t in ids.items()})


if __name__ == "__main__":
    main()
