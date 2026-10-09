"""Small DB helpers shared by the tests."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.db import TenantSession, tenant_session
from app.models import FeedSource, Product


def create_feed(
    factory: sessionmaker[TenantSession],
    tenant_id: uuid.UUID,
    *,
    kind: str = "json",
    url: str = "https://feeds.example.com/products.json",
    full_feed: bool = True,
    field_map: dict[str, str] | None = None,
    options: dict[str, Any] | None = None,
) -> uuid.UUID:
    feed_id = uuid.uuid4()
    with tenant_session(factory, tenant_id) as s:
        s.add(
            FeedSource(
                id=feed_id,
                tenant_id=tenant_id,
                name="test feed",
                kind=kind,
                url=url,
                field_map=field_map or {},
                options=options or {},
                full_feed=full_feed,
                interval_seconds=3600,
                active=True,
            )
        )
        s.commit()
    return feed_id


def add_products(
    factory: sessionmaker[TenantSession], tenant_id: uuid.UUID, n: int, prefix: str
) -> None:
    with tenant_session(factory, tenant_id) as s:
        s.add_all(
            [
                Product(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    feed_source_id=None,
                    external_id=f"{prefix}-{i}",
                    title=f"{prefix} {i}",
                    price_cents=100 + i,
                    currency="USD",
                    in_stock=True,
                    content_hash="seed",
                )
                for i in range(n)
            ]
        )
        s.commit()


def count(
    factory: sessionmaker[TenantSession], tenant_id: uuid.UUID, sql: str, **params: Any
) -> int:
    with tenant_session(factory, tenant_id) as s:
        return int(s.execute(text(sql), params).scalar_one())
