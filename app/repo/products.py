"""Product queries and the batched upsert used by ingestion."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence

from sqlalchemy import select, text

from app.db import TenantSession
from app.ingest.normalize import CanonicalProduct, content_hash
from app.models import Product

# One statement per batch: unnest() turns parallel arrays into rows, so 10k
# products is ~10 round-trips at batch_size=1000, not 10k.
#
# The DO UPDATE only fires when the content actually changed (or the row was
# tombstoned and has come back), so an unchanged row produces no UPDATE, no
# new tuple version and no RETURNING row. Hence:
#   inserted = rows with xmax = 0
#   updated  = other returned rows
#   skipped  = batch size - returned rows
_UPSERT = text(
    """
    INSERT INTO product AS p
        (tenant_id, feed_source_id, external_id, title, price_cents, currency,
         in_stock, content_hash)
    SELECT CAST(:tenant_id AS uuid), CAST(:feed_source_id AS uuid),
           u.external_id, u.title, u.price_cents, u.currency, u.in_stock, u.content_hash
    FROM unnest(
        CAST(:external_ids AS text[]),
        CAST(:titles AS text[]),
        CAST(:prices AS bigint[]),
        CAST(:currencies AS text[]),
        CAST(:in_stock AS boolean[]),
        CAST(:hashes AS text[])
    ) AS u(external_id, title, price_cents, currency, in_stock, content_hash)
    ON CONFLICT (tenant_id, external_id) DO UPDATE SET
        feed_source_id = EXCLUDED.feed_source_id,
        title          = EXCLUDED.title,
        price_cents    = EXCLUDED.price_cents,
        currency       = EXCLUDED.currency,
        in_stock       = EXCLUDED.in_stock,
        content_hash   = EXCLUDED.content_hash,
        updated_at     = now(),
        deleted_at     = NULL
    WHERE p.content_hash IS DISTINCT FROM EXCLUDED.content_hash
       OR p.deleted_at IS NOT NULL
    RETURNING (xmax = 0) AS inserted
    """
)

_TOMBSTONE = text(
    """
    UPDATE product SET deleted_at = now(), updated_at = now()
    WHERE tenant_id = CAST(:tenant_id AS uuid)
      AND feed_source_id = CAST(:feed_source_id AS uuid)
      AND deleted_at IS NULL
      AND NOT (external_id = ANY (CAST(:seen AS text[])))
    RETURNING id
    """
)


def upsert_products(
    session: TenantSession, feed_source_id: uuid.UUID, products: Sequence[CanonicalProduct]
) -> list[bool]:
    """Upsert a batch (external_ids must be unique within it). Returns one
    `inserted` flag per row that was inserted or updated."""
    if not products:
        return []
    rows = session.execute(
        _UPSERT,
        {
            "tenant_id": str(session.tenant_id),
            "feed_source_id": str(feed_source_id),
            "external_ids": [p.external_id for p in products],
            "titles": [p.title for p in products],
            "prices": [p.price_cents for p in products],
            "currencies": [p.currency for p in products],
            "in_stock": [p.in_stock for p in products],
            "hashes": [content_hash(p) for p in products],
        },
    ).all()
    return [bool(row[0]) for row in rows]


def tombstone_missing(
    session: TenantSession, feed_source_id: uuid.UUID, seen_external_ids: Collection[str]
) -> int:
    """Soft-delete this feed's live products that were absent from a full feed."""
    rows = session.execute(
        _TOMBSTONE,
        {
            "tenant_id": str(session.tenant_id),
            "feed_source_id": str(feed_source_id),
            "seen": list(seen_external_ids),
        },
    ).all()
    return len(rows)


def list_products(
    session: TenantSession, *, limit: int, after: str | None, include_deleted: bool
) -> tuple[list[Product], str | None]:
    """Keyset page ordered by external_id (unique per tenant, indexed).

    Returns (page, next cursor or None). Fetches limit + 1 rows to know whether
    another page exists without a count(*). Unlike OFFSET, rows inserted or
    tombstoned by the worker between requests cannot shift later pages.
    """
    stmt = select(Product).where(Product.tenant_id == session.tenant_id)
    if after is not None:
        stmt = stmt.where(Product.external_id > after)
    if not include_deleted:
        stmt = stmt.where(Product.deleted_at.is_(None))
    stmt = stmt.order_by(Product.external_id).limit(limit + 1)
    rows = list(session.scalars(stmt))
    page = rows[:limit]
    next_cursor = page[-1].external_id if len(rows) > limit else None
    return page, next_cursor


def get_product(session: TenantSession, external_id: str) -> Product | None:
    stmt = select(Product).where(
        Product.tenant_id == session.tenant_id, Product.external_id == external_id
    )
    return session.scalars(stmt).first()
