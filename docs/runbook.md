# feedforge operations runbook

Short, step by step. Commands assume the repo root and `UV_CACHE_DIR` set.
Every `FEEDFORGE_*` variable is read by `app.config.Settings` and by
`python -m app.cli`.

## 1. Release a new version

1. Read the new migrations in `migrations/versions/`. Each must be safe to
   run while the old code is serving (add columns or tables first, drop them
   only in a later release).
2. Back up: `pg_dump -Fc -d feedforge_v2 -f pre-<version>.dump` (as a role
   that can read everything, e.g. via `su postgres`).
3. Migrate **as `feedforge_owner`**. `migrations/env.py` refuses superusers
   and BYPASSRLS roles on purpose:
   `FEEDFORGE_OWNER_DSN=... uv run alembic upgrade head`
4. Check: `uv run alembic current` shows the new head.
5. Roll the API processes. Each new process answers `GET /readyz` with 503
   until it can reach the DB *and* the DB is at the head the process
   expects. Route traffic only to 200s.
6. Restart the worker (`python -m app.ingest.worker`).
7. Watch `/readyz` → `pool.checked_out` and the error rate for 15 minutes.

## 2. Roll back a migration

1. Roll the API and worker back to the previous version first. Old code
   against a newer schema is the safe direction; new code against an older
   schema is not (`/readyz` will say `behind_or_diverged`).
2. `FEEDFORGE_OWNER_DSN=... uv run alembic downgrade -1` (one step at a time;
   `alembic history` shows the order).
3. Know what a downgrade destroys before running it:
   - `0005` → revokes the app's read on `alembic_version` (`/readyz` turns 503).
   - `0004` → drops `rate_limit` and `api_key.rate_limit_per_minute`
     (per-key limits are lost).
   - `0003` → **drops `audit_log`**. Export it first:
     `\copy audit_log TO 'audit-backup.csv' CSV HEADER` (as the owner, per
     tenant, because FORCE RLS applies to the owner too; see 5).
4. If the downgrade fails half way, restore from the dump taken in 1.2.

## 3. The dead-letter queue is piling up

1. Size it per tenant: `uv run python -m app.cli dlq list --tenant <slug>`.
2. Group by `kind` (second column):
   - `fetch`: the partner URL is failing (DNS, TLS, 4xx/5xx, timeouts). The
     error column shows the last HTTP error. One feed with many entries
     means a partner outage. Many feeds at once means our egress or DNS.
   - `parse`: the body arrived but is unusable (format changed, XML with a
     DTD, wrong encoding). Fix the feed's `kind`/`options` first.
   - `row`: single records failed validation. Usually the `field_map` needs
     a fix.
3. Fix the cause, then replay. `POST /dead-letters/{id}/replay` as an owner
   or admin of that tenant:
   - `fetch`/`parse` → enqueues one run of the feed (or reuses the active job).
   - `row` → re-ingests that one record with the feed's *current* mapping.
     `422`: it still fails, the entry stays open. `409 superseded`: a later
     run already updated that product, so replaying would roll it back.
     Leave it, or resolve it by hand.
   - A second replay of the same entry is `409`. Nothing is enqueued twice.
4. Enqueue a feed without the API:
   `uv run python -m app.cli feed enqueue --tenant <slug> --feed <id>`.
5. If the queue keeps growing with no clear cause, check `ingest_job` for
   rows stuck in `running` (a crashed worker host), and the worker's logs.

## 4. Rotate `SECRET_KEY`

Be precise about what it signs:

- staff bearer tokens (HMAC, `app/auth.py`), lifetime
  `FEEDFORGE_TOKEN_TTL_SECONDS` (default 3600)
- presigned upload URLs (`app/api/routes_uploads.py`)

**Current state: rotation logs every staff user out.** A token carries no key
id, and only one key is checked. There is no zero-logout rotation in this
version. Do not claim otherwise to customers.

Least disruptive procedure with the code as it is:

1. Generate a key: `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
2. Announce a short window (tokens live 1 h by default, so the impact is
   one re-login per user).
3. Set `FEEDFORGE_SECRET_KEY` on **all** API processes and roll them
   together. A mix of old and new keys gives random 401s depending on which
   process a request hits.
4. API keys are unaffected: they are stored as SHA-256 hashes, not signed
   with `SECRET_KEY`.
5. In-flight presigned upload URLs fail and must be re-requested.

To make rotation logout-free (code change, not done): add
`FEEDFORGE_PREVIOUS_SECRET_KEYS`, sign with the current key, verify against
current + previous, and drop the old key after one `token_ttl_seconds`.
`decode_token` and `TenantMiddleware` both verify tokens, so both need it.

## 5. Investigate with `audit_log`

What is recorded: `feed.created`, `feed.run_requested`, `api_key.created`,
`api_key.revoked`, `dead_letter.replayed`. Each row has who (`actor_kind`
user|api_key|worker|system, `actor_id` = user id, API key id, worker id, or
`cli`), what (`action`, `resource_type`, `resource_id`) and when
(`created_at`, the transaction start time). Request bodies, feed URLs and
secrets are never stored. `detail` holds only small, non-secret facts (an
API key's prefix, never the key).

1. Through the API, as a tenant owner/admin:
   `GET /audit?action_prefix=api_key.&limit=100`, newest first. To page,
   pass the response's `next_cursor` as `?before=`. A bare ISO-8601
   timestamp also works: `?before=2026-12-10T00:00:00%2B00:00`.
2. In SQL, as `feedforge_owner`. The owner is subject to FORCE RLS, so scope
   the transaction to the tenant first:

   ```sql
   BEGIN;
   SELECT set_config('app.tenant_id', (SELECT id::text FROM tenant WHERE slug = 'acme'), true);
   SELECT created_at, actor_kind, actor_id, action, resource_id, detail
   FROM audit_log
   WHERE created_at > now() - interval '7 days'
   ORDER BY created_at DESC, id DESC;
   COMMIT;
   ```
3. Typical questions:
   - Who created/revoked this key? `action LIKE 'api\_key.%'` and
     `detail->>'prefix' = '<prefix from the logs>'`.
   - What did one API key do? `actor_kind = 'api_key' AND actor_id = '<key id>'`.
   - Who triggered these runs? `action = 'feed.run_requested' AND resource_id = '<feed id>'`.
4. Limits to keep in mind:
   - Append-only is enforced by grants for `feedforge_app` (SELECT, INSERT)
     and `feedforge_worker` (INSERT). The **owner role can still UPDATE and
     DELETE**. Anyone holding owner credentials can alter history, so treat
     those credentials as audit-critical.
   - `created_at` is the transaction start. A transaction that commits late
     can land "behind" a cursor someone is already paging past.
   - A tenant with audit rows cannot be deleted (FK `NO ACTION`). That is
     deliberate. Export, then delete the rows as the owner, then the tenant.

## 6. Quick reference

| Task | Command |
|---|---|
| liveness | `GET /healthz` (no I/O) |
| readiness | `GET /readyz` (DB + migration head + pool) |
| new tenant | `python -m app.cli tenant create <slug> --name <name>` |
| new API key | `python -m app.cli apikey create --tenant <slug> --role ingest\|portal` (key printed once) |
| revoke key | `python -m app.cli apikey revoke <id> [--tenant <slug>]` |
| list keys | `python -m app.cli apikey list --tenant <slug>` (prefix only) |
| rate limit | `api_key.rate_limit_per_minute` (default 60). 429 + `Retry-After` |
