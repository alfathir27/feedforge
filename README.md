# feedforge

Multi-tenant ingestion of partner product feeds (JSON/NDJSON, XML, CSV) into
one shared PostgreSQL schema. Tenant isolation is enforced by row-level
security, not by remembering `WHERE tenant_id = ?`.

Stack: Python 3.11, FastAPI, SQLAlchemy 2.x (sync) + psycopg 3, Alembic with
raw-SQL migrations, PostgreSQL 15, pytest. No Docker.

Design details and trade-offs are in [ARCHITECTURE.md](ARCHITECTURE.md).

## What to look at first

| File | What it shows |
|---|---|
| `migrations/versions/0002_rls.py` | policies, FORCE RLS, grants, SECURITY DEFINER entry points |
| `migrations/versions/0001_init.py` | composite tenant FKs, tenant-leading indexes, PG15 `SET NULL (col)` |
| `app/db.py` | per-transaction `set_config(..., true)` + fail-closed guard |
| `tests/test_rls_invariants.py` | catalog invariant, role attributes, rolled-back negative control, pool reuse |
| `tests/test_tenant_isolation.py` | read/update/delete/insert across tenants, commit mid-request, composite FK |
| `app/repo/products.py` | `unnest` batch upsert with `RETURNING (xmax = 0)` |
| `app/ingest/fetch.py` | SSRF guard |

## Running it

```bash
# 1. once per machine, as a Postgres superuser: creates 3 roles and the
#    databases feedforge + feedforge_test (UTF8, C.utf8, from template0, so a
#    SQL_ASCII cluster default does not leak in)
sudo -u postgres psql -v ON_ERROR_STOP=1 -f scripts/setup_db.sql

# 2. environment
uv sync
uv run alembic upgrade head          # database feedforge, as feedforge_owner (env.py refuses superusers)

# 3. checks
uv run ruff check .
uv run mypy
uv run pytest -q                     # uses database feedforge_test

# 4. run
uv run python -m scripts.seed
uv run uvicorn app.main:create_app --factory
uv run python -m app.ingest.worker
uv run python -m scripts.bench       # 10k upserts + EXPLAIN
```

Tenants are served at `<slug>.feedforge.test` (`FEEDFORGE_BASE_DOMAINS`). For
local curl, send `-H 'Host: acme.feedforge.test'`.

The DSN defaults in `app/config.py` and the passwords in `scripts/setup_db.sql`
are loopback development values, not secrets. Override everything with
`FEEDFORGE_*` environment variables.

## API

| Method | Path | Auth |
|---|---|---|
| POST | `/auth/login` | email + password on a tenant host → bearer token bound to that tenant |
| GET | `/products`, `/products/{external_id}` | any member or API key |
| POST/GET | `/feeds` | owner, admin, ingest key |
| POST | `/feeds/{id}/run` | enqueue (one active job per feed) |
| GET | `/feeds/{id}/runs` | run statistics |
| GET | `/dead-letters` | owner, admin |
| POST | `/dead-letters/{id}/replay` | owner, admin. Resolves once; a second replay is 409 |
| GET | `/audit` | owner, admin. Newest first, `?before=<next_cursor>`, `?action_prefix=` |
| POST | `/uploads`, `/uploads/{id}/complete` | presigned multipart ticket (stub) |
| POST | `/admin/tenants`, `/admin/tenants/{id}/members`, `/admin/tenants/{id}/api-keys`, `/admin/tenants/{id}/api-keys/{key}/revoke` | apex host + `X-Admin-Token` |
| GET | `/healthz` (liveness, no I/O), `/readyz` (DB, migration head, pool; 503 if not ready) | none |

`GET /products` uses keyset pagination: `?limit=&after=<external_id>`. The
body is a JSON list. The next page's cursor is in the `X-Next-Cursor` header
(percent-encoded) and in `Link: <...>; rel="next"`. Both are absent on the
last page. `offset` was removed and is rejected with 400, so an old client
fails loudly instead of re-reading page 1 forever.

API keys are rate limited per key (token bucket in Postgres,
`api_key.rate_limit_per_minute`, default 60). Over the limit: 429 with
`Retry-After`. Logged-in staff are not limited.

Operator CLI (`python -m app.cli --help`) and the operations runbook:
[docs/runbook.md](docs/runbook.md).

## Threat model

| Threat | Mitigation | Where tested |
|---|---|---|
| Tenant reads/writes another tenant's rows | RLS USING + WITH CHECK on every tenant table, FORCE, non-owner app role | `test_tenant_isolation.py` |
| New table added without RLS | catalog invariant test | `test_rls_catalog_invariant` |
| App connects as superuser/BYPASSRLS | role attribute test; migrations refuse superuser | `test_app_role_attributes` |
| Isolation tests pass vacuously | negative control with RLS disabled in a rolled-back txn | `test_isolation_assertion_detects_missing_rls` |
| Tenant context leaks across pooled connections | transaction-local `set_config`, re-applied on every begin | `test_pool_reuse_no_leak`, `test_leaked_session_level_set_is_overridden` |
| Missing tenant context | DB fails closed (NULL predicate); app raises | `test_pool_reuse_no_leak` |
| Cross-tenant FK reference | composite FKs | `test_composite_fk_blocks_cross_tenant_reference` |
| Token replay on another tenant's subdomain | `tid` claim checked against host in middleware + dependency | `test_token_from_tenant_a_is_rejected_on_tenant_b`, `test_subdomain.py` |
| Host header / X-Forwarded-Host spoofing | base-domain allow-list, trusted proxies only | `test_subdomain.py` |
| API key used on another tenant | key lookup runs inside the tenant's RLS scope | `test_api_key_is_bound_to_its_tenant` |
| User enumeration on login | dummy hash verify, identical response | `test_wrong_password_and_unknown_user_look_the_same` |
| SSRF via tenant feed URL | scheme/port/host checks, resolved-IP checks, per-hop redirect checks, size/time caps | `test_fetch_ssrf.py` |
| XXE / entity expansion | defusedxml, DTDs forbidden | `test_connectors.py`, `test_retry_dlq.py` |
| Worker credentials leaked | worker role cannot read product data or feed URLs | `test_worker_role_cannot_read_tenant_data` |
| Uploads escaping tenant prefix | server-built keys + CHECK constraint on prefix | `test_presigned_upload_ticket` |

Out of scope / known gaps: DNS rebinding (see ARCHITECTURE.md), brute-force
rate limiting on login, admin authentication beyond a static token, and
resource exhaustion by one tenant.

## Data model trade-offs

- `product.external_id` is unique per *tenant*, not per feed. Two feeds of the
  same tenant that use the same partner SKU update the same product. The
  alternative (`UNIQUE (tenant_id, feed_source_id, external_id)`) models
  "offers" rather than "products". This choice is deliberate and cheap to flip
  early.
- `content_hash` covers only canonical fields. Volatile partner fields never
  cause updates.
- Soft delete (`deleted_at`) instead of DELETE, so a feed that briefly omits
  products does not destroy history. Reappearing products are revived.
- UUID v4 primary keys. Production would use UUIDv7 or a time-ordered id to
  keep B-tree inserts local.

## What I would change for production

- Egress proxy for feed fetching (DNS rebinding, central allow/deny lists).
- Store raw feed bodies in object storage, keyed per run, so `parse` DLQ
  entries can be replayed byte-for-byte.
- JWT (or Supabase auth) instead of the minimal HMAC token, with rotation, plus
  refresh tokens and login rate limiting.
- A narrower `feedforge_admin` role instead of reusing the owner for the admin API.
- Partition `product` / `ingest_run` by tenant hash once single tenants reach
  tens of millions of rows; `ingest_run` and `dead_letter` retention jobs.
- Per-tenant fairness in job claiming and per-tenant `statement_timeout`.
- Currency-aware minor units (JPY has 0 decimals, KWD has 3); `price_cents`
  assumes 2.
- TTL cache for `resolve_tenant` and a 404 negative cache.
- Real S3 multipart (SigV4 presign, `CompleteMultipartUpload`, lifecycle abort).
