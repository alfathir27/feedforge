"""Token bucket per API key, stored in Postgres (table rate_limit).

capacity = the key's rate_limit_per_minute, refill = capacity / 60 tokens per
second. One statement refills and takes a token:

* first request: INSERT a full bucket minus one
* later requests: ON CONFLICT DO UPDATE recomputes the tokens from the time
  since updated_at and takes one, but only WHERE at least one token is
  available. Otherwise nothing is written and no row is returned. A denied
  request therefore does not drain the bucket further: a client that keeps
  retrying recovers as soon as the refill allows.

The row lock taken by ON CONFLICT serialises concurrent requests for one key
across API processes. There is no read-then-write window.

Time: by default the database clock (clock_timestamp()), so all API processes
agree. Tests pass an explicit `now` to move time forward without sleeping.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text

from app.db import TenantSession

# refilled = LEAST(capacity, tokens + max(0, seconds since updated_at) * rate)
# (spelled out twice below: SET and WHERE cannot share an alias)
_TAKE = text(
    """
    INSERT INTO rate_limit AS r (tenant_id, bucket_key, tokens, updated_at)
    VALUES (CAST(:tenant_id AS uuid), :bucket, CAST(:capacity AS double precision) - 1,
            COALESCE(CAST(:now AS timestamptz), clock_timestamp()))
    ON CONFLICT (tenant_id, bucket_key) DO UPDATE SET
        tokens = LEAST(
            CAST(:capacity AS double precision),
            r.tokens + GREATEST(0, CAST(EXTRACT(EPOCH FROM EXCLUDED.updated_at - r.updated_at)
                                        AS double precision))
                       * CAST(:rate AS double precision)
        ) - 1,
        updated_at = GREATEST(r.updated_at, EXCLUDED.updated_at)
    WHERE LEAST(
            CAST(:capacity AS double precision),
            r.tokens + GREATEST(0, CAST(EXTRACT(EPOCH FROM EXCLUDED.updated_at - r.updated_at)
                                        AS double precision))
                       * CAST(:rate AS double precision)
        ) >= 1
    RETURNING tokens
    """
)

_PEEK = text(
    """
    SELECT LEAST(
        CAST(:capacity AS double precision),
        tokens + GREATEST(0, CAST(EXTRACT(EPOCH FROM
                     COALESCE(CAST(:now AS timestamptz), clock_timestamp()) - updated_at)
                     AS double precision))
                 * CAST(:rate AS double precision))
    FROM rate_limit
    WHERE tenant_id = CAST(:tenant_id AS uuid) AND bucket_key = :bucket
    """
)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    remaining: int
    retry_after: int  # whole seconds; 0 when allowed


def take(
    session: TenantSession, bucket_key: str, per_minute: int, *, now: datetime | None = None
) -> Decision:
    """Take one token from the bucket in the session's current transaction.
    The caller commits (on its own, not with the request's writes)."""
    if per_minute < 1:
        raise ValueError("per_minute must be >= 1")
    rate = per_minute / 60.0
    params: dict[str, object] = {
        "tenant_id": str(session.tenant_id),
        "bucket": bucket_key,
        "capacity": float(per_minute),
        "rate": rate,
        "now": now,
    }
    row = session.execute(_TAKE, params).first()
    if row is not None:
        return Decision(allowed=True, remaining=max(0, math.floor(row[0])), retry_after=0)
    available = session.execute(_PEEK, params).scalar_one_or_none()
    missing = 1.0 - float(available if available is not None else 0.0)
    # missing * 60 / per_minute, not missing / rate: 1 / (5 / 60) is 12.000000000000002
    retry_after = max(1, math.ceil(round(missing * 60.0 / per_minute, 6)))
    return Decision(allowed=False, remaining=0, retry_after=retry_after)
