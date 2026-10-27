# Architecture

## Why one shared schema with RLS

| Option | Isolation | Ops cost per tenant | Cross-tenant ops (migrations, analytics) | Fits |
|---|---|---|---|---|
| **Shared schema + RLS** (this repo) | Enforced by Postgres on every query, if done right | ~zero | trivial | many small/medium tenants, one product |
| Schema per tenant | Strong-ish (search_path mistakes leak) | migrations × N, catalog bloat at 1000s | painful | tens of tenants, per-tenant customisation |
| Database per tenant | Strongest, per-tenant backup/restore, noisy-neighbour isolation | high (connections, migrations, monitoring) | hard | few large/regulated tenants |

Shared schema is the right default for a SaaS with many tenants, provided
isolation does not depend on every developer remembering `WHERE tenant_id = ?`.
RLS moves that guarantee into the database. The rest of this page is about the
details that make RLS actually hold.

## The RLS mechanism

```sql
-- every tenant table
ALTER TABLE t ENABLE ROW LEVEL SECURITY;
ALTER TABLE t FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON t FOR ALL TO PUBLIC
  USING      (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid);

-- every transaction (app/db.py, Session after_begin listener)
SELECT set_config('app.tenant_id', :tenant, true);   -- true = transaction-local
```

| Decision | Why |
|---|---|
| `set_config(..., true)`, not `SET LOCAL` | `SET` cannot take bind parameters; the alternative is string interpolation in the isolation code path. |
| Set in `after_begin`, every transaction | SQLAlchemy autobegins. After `commit()` a new transaction starts; setting the tenant once per request leaves it unscoped. Tested: `test_tenant_scope_survives_commit_mid_request`. |
| `NULLIF(current_setting(..., true), '')` | Fresh connection: GUC missing → NULL. Reused pooled connection: GUC reverts to `''` → NULL. Both fail closed with zero rows instead of two different errors. |
| App-side guard as well | `TenantSession` without a tenant raises `MissingTenantContext`, so a missing context is a bug report, not an empty page. |
| `FORCE ROW LEVEL SECURITY` | The owner is subject to policies too: migrations, scripts, and the admin engine cannot silently bypass RLS. |
| App role `NOSUPERUSER NOBYPASSRLS`, not owner | Superusers and BYPASSRLS ignore RLS even with FORCE. Tested: `test_app_role_attributes`. |
| Composite FKs `(tenant_id, x_id)` | FK checks are not subject to RLS. A plain FK lets tenant A point at tenant B's parent row. Tested: `test_composite_fk_blocks_cross_tenant_reference`. |
| `tenant_id` first in indexes | Every query carries the policy predicate. |
| AUTOCOMMIT refused | `set_config(..., true)` outside a transaction lasts one statement. |

The tenant is stored on the `Session` (`session.info`), not in a `ContextVar`.
A ContextVar does not work reliably here because FastAPI runs sync
dependencies and sync endpoints in separate threadpool calls, each with a
*copy* of the context. A ContextVar set in a dependency is not reliably seen by
the endpoint and cannot be reset from another context. Binding the tenant to
the Session object removes that class of bug, and the per-transaction
`after_begin` behaviour is the same.

### Pooling

| Setup | session `SET` | `set_config(..., true)` |
|---|---|---|
| SQLAlchemy QueuePool | leaks to the next checkout | safe inside a transaction |
| PgBouncer/Supavisor transaction mode | leaks to another client | safe |
| AUTOCOMMIT | n/a | silently a no-op → refused in `make_engine` and `after_begin` |

`test_pool_reuse_no_leak` uses `pool_size=1, max_overflow=0`: tenant A, then B,
then no tenant, all on the same backend PID.
`test_leaked_session_level_set_is_overridden` simulates a buggy session-level
`SET` on a pooled connection and shows that the next tenant session re-scopes
itself.

## Roles

| Role | Can do | Cannot do |
|---|---|---|
| `feedforge_owner` | DDL (migrations), admin API engine | bypass RLS (FORCE, not BYPASSRLS) |
| `feedforge_app` | DML on tenant tables under RLS; `resolve_tenant()`, `auth_lookup()` | read `tenant` or `app_user`; DDL |
| `feedforge_worker` | read/insert/update `ingest_job` (all tenants); read 5 scheduling columns of `feed_source` | read products, feed URLs, users, tenants |

### Cross-tenant paths, by design

1. **Subdomain → tenant**: runs before a tenant is known.
   `resolve_tenant(slug)` is `SECURITY DEFINER` with a pinned `search_path`.
   The app role has no privilege on `tenant` itself.
2. **Login**: `auth_lookup(email)` is `SECURITY DEFINER` over `app_user`. It
   joins `membership`, which is FORCE RLS, so even inside the definer only the
   *current* tenant's membership is visible. It also filters explicitly.
3. **Worker scheduling**: done with role-targeted policies (`TO
   feedforge_worker USING (true)`) on `ingest_job` and `feed_source`, plus a
   column-level grant. A narrow SECURITY DEFINER function was considered; it does
   not work here. A definer function owned by `feedforge_owner` runs *as the
   owner*, the owner is subject to FORCE RLS, and the worker has no tenant
   set, so the function would see zero rows. The alternatives were a
   BYPASSRLS function owner or weakening FORCE for the owner. Role-targeted
   policies are narrower and show up in `pg_policies`, where the catalog test
   allow-lists exactly these two.
4. **Admin**: a separate engine on the owner role, reachable only on the
   apex/admin host with an admin token. Tenant-scoped inserts still go through
   a `TenantSession`, because FORCE RLS applies to the owner.

## Ingestion

```
worker (feedforge_worker)            app connection (feedforge_app, RLS)
─────────────────────────            ─────────────────────────────────────
enqueue_due()  ── ingest_job ──▶     run_feed(tenant session)
claim_job()  FOR UPDATE SKIP LOCKED    1. read feed_source, commit
                                       2. fetch with retry (no txn open)
                                       3. one txn: advisory lock(feed)
                                          → ingest_run → parse/normalise
                                          → batched upsert → tombstones
                                          → row DLQ → stats/ETag → commit
finish_job()
```

- **Idempotency.** `content_hash = sha256(canonical_json(product))`, then
  `INSERT … SELECT FROM unnest(arrays) ON CONFLICT (tenant_id, external_id) DO
  UPDATE … WHERE content_hash IS DISTINCT FROM excluded.content_hash OR
  deleted_at IS NOT NULL RETURNING (xmax = 0)`. One statement per 1000 rows.
  inserted/updated come from RETURNING, and skipped = batch − returned.
- **Concurrency.** `pg_advisory_xact_lock(ns, hashtext(feed_id))` serialises
  runs of the same feed. The partial unique index on `ingest_job(feed_source_id)
  WHERE status IN ('queued','running')` keeps one active job per feed.
- **Retry.** 5 attempts with ~1/2/4/8 s ±20% jitter. Only retryable errors
  are retried (timeouts, transport errors, 5xx, 429). Retry-After raises the
  delay. The clock and sleep are injected.
- **DLQ.** `fetch` (retries exhausted) and `parse` (document unusable, the run
  is rolled back) carry `next_attempt_at` for replay. `row` entries hold the
  raw record and have no replay time, because they need a mapping or partner fix.
- **Feed realism.** Conditional GET (ETag/If-Modified-Since), streaming
  parsers (XML `iterparse` with `elem.clear()`, CSV over a `TextIOWrapper`,
  NDJSON line by line), per-feed encoding, `Decimal` prices into
  `price_cents`, per-feed field maps, and tombstones for products missing from a
  *full* feed. An empty feed never tombstones, because a partner outage is more
  likely than "delete everything".
- **Security.** `defusedxml` with `forbid_dtd=True` (XXE, billion laughs).
  SSRF guard: http/https only, no userinfo, allow-listed ports, every resolved
  address must be global (blocks loopback, RFC1918, link-local/metadata,
  CGNAT, ULA, IPv4-mapped), redirects re-validated per hop, size cap on decoded
  bytes, and a timeout.
  *Residual risk:* DNS rebinding between our resolve and httpx's resolve. The
  production fix is an egress proxy (e.g. smokescreen) or a transport that
  connects to the vetted IP.

## Authentication

- **Staff.** Email and password (scrypt) on the tenant's subdomain. The
  HMAC-signed token carries `tid`. `TenantMiddleware` rejects a token whose
  `tid` differs from the host's tenant with 403, before routing. The dependency
  checks again and re-reads the membership, so revoking a member kills their
  tokens.
- **Client portal / partner ingest.** API keys `ff_<prefix>_<secret>`, stored as
  SHA-256 and looked up by prefix *inside the tenant's RLS scope*. A tenant-A key
  on tenant-B's host does not exist there.
- **Subdomain parsing.** Allow-listed base domains. Case, port and trailing-dot
  normalisation. Nested labels and IP literals rejected. Reserved slugs
  (`www`, `api`, `admin`, …). `X-Forwarded-Host` honoured only from trusted proxy
  addresses.

## Large uploads (video)

Bytes never pass through the API process.

1. `POST /uploads {filename, content_type, size_bytes}` validates the type
   allow-list and size limit, inserts an `upload` row (RLS, status `pending`,
   `expires_at`), calls S3 `CreateMultipartUpload` (stubbed here), and returns
   presigned `UploadPart` URLs (64 MiB parts, ≤10,000 parts).
2. The object key is `tenants/<tenant_id>/uploads/<upload_id>/<sanitised name>`.
   A CHECK constraint ties the key prefix to the row's `tenant_id`, and the
   bucket policy / IAM would restrict each presign to that prefix.
3. The client PUTs the parts directly to storage, then calls
   `POST /uploads/{id}/complete`. Production: `CompleteMultipartUpload` with
   the part ETags, then `HEAD` to verify size and content type (sniff the first
   bytes), then enqueue transcoding.
4. Cleanup: a bucket lifecycle rule `AbortIncompleteMultipartUpload` after 1
   day, plus a sweeper that marks `pending` rows past `expires_at` as `aborted`.
5. Alternative for flaky mobile clients: tus (resumable) in front of storage.

## Supabase mapping

| feedforge | Supabase |
|---|---|
| `set_config('app.tenant_id', t, true)` per transaction | PostgREST runs `set_config('request.jwt.claims', <jwt json>, true)` (and `role`) per request transaction |
| policy on `current_setting('app.tenant_id')` | policy on `(auth.jwt() ->> 'tenant_id')::uuid`, ideally via a `STABLE` helper like `private.current_tenant()`, wrapped as `(select …)` so it is evaluated once per statement |
| `feedforge_app` | `authenticated` role |
| tenant in token claims | custom claim from an auth hook (`custom_access_token_hook`) reading `membership`, never from `user_metadata`, which the user can edit |
| `feedforge_owner` / admin engine | `postgres` / `service_role`: **bypasses RLS**. Every use of the service key (Edge Functions, cron, backend) is an audit item |
| SQLAlchemy pool + `set_config(..., true)` | Supavisor transaction mode (port 6543): safe for transaction-local settings; session `SET` would leak |
| `SECURITY DEFINER resolve_tenant` | same, in a non-exposed schema (PostgREST exposes `public` functions as RPC), `search_path` pinned |
| catalog test | Supabase's database linter (`rls_disabled_in_public`, `policy_exists_rls_disabled`), plus this test in CI |

## Observability and limits

- JSON logs with `tenant_id`, `feed_source_id`, `ingest_run_id`, and
  `X-Request-ID` echoed on every response. Run stats are exposed at
  `GET /feeds/{id}/runs`, and the DLQ at `GET /dead-letters`.
- Noisy neighbours (not implemented): per-tenant concurrency in the claim
  query (`… AND NOT EXISTS (running job for same tenant)`), per-tenant request
  rate limits at the proxy, `statement_timeout` per role, and feed size caps per
  plan tier.
