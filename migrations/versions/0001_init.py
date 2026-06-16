"""Initial schema: tenants, auth, feeds, ingest runs, products, DLQ, jobs, uploads.

Revision ID: 0001
Revises:

Notes:
* Every table that holds tenant data has a NOT NULL tenant_id. `tenant` and
  `app_user` are the two deliberate exceptions (a tenant cannot belong to a
  tenant; a user can be a member of several tenants). Neither is readable by
  feedforge_app; see 0002.
* Child tables reference their parent with a composite (tenant_id, id) FK.
  Referential-integrity checks are not subject to RLS, so a single-column FK
  would let tenant A attach a row to tenant B's parent.
* Indexes lead with tenant_id because every app query carries the RLS
  predicate `tenant_id = <current tenant>`. ingest_job's queue index is the
  exception: claiming is cross-tenant by design.
* No `%` and no `:name` sequences appear in this SQL, because alembic wraps it
  in sqlalchemy.text().
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UPGRADE: list[str] = [
    """
    CREATE TABLE tenant (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        slug        text NOT NULL UNIQUE
                    CHECK (slug ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'),
        name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
        created_at  timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE app_user (
        id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        email          text NOT NULL
                       CHECK (email = lower(email) AND position('@' IN email) > 1),
        password_hash  text NOT NULL,
        created_at     timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE UNIQUE INDEX app_user_email_key ON app_user (email)",
    """
    CREATE TABLE membership (
        tenant_id   uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        user_id     uuid NOT NULL REFERENCES app_user (id) ON DELETE CASCADE,
        role        text NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
        created_at  timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, user_id)
    )
    """,
    """
    CREATE TABLE api_key (
        id          uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id   uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        name        text NOT NULL,
        prefix      text NOT NULL,
        key_hash    text NOT NULL,
        role        text NOT NULL CHECK (role IN ('ingest', 'portal')),
        created_at  timestamptz NOT NULL DEFAULT now(),
        revoked_at  timestamptz,
        PRIMARY KEY (id),
        UNIQUE (tenant_id, prefix)
    )
    """,
    """
    CREATE TABLE feed_source (
        id                uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id         uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        name              text NOT NULL,
        kind              text NOT NULL CHECK (kind IN ('json', 'xml', 'csv')),
        url               text NOT NULL CHECK (url ~ '^https?://'),
        field_map         jsonb NOT NULL DEFAULT '{}'::jsonb,
        options           jsonb NOT NULL DEFAULT '{}'::jsonb,
        full_feed         boolean NOT NULL DEFAULT true,
        interval_seconds  integer NOT NULL DEFAULT 3600 CHECK (interval_seconds >= 60),
        active            boolean NOT NULL DEFAULT true,
        etag              text,
        last_modified     text,
        last_run_at       timestamptz,
        created_at        timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (id),
        UNIQUE (tenant_id, id)
    )
    """,
    """
    CREATE TABLE ingest_run (
        id              uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id       uuid NOT NULL,
        feed_source_id  uuid NOT NULL,
        status          text NOT NULL
                        CHECK (status IN ('running', 'succeeded', 'failed', 'not_modified')),
        started_at      timestamptz NOT NULL DEFAULT now(),
        finished_at     timestamptz,
        fetched         integer NOT NULL DEFAULT 0,
        inserted        integer NOT NULL DEFAULT 0,
        updated         integer NOT NULL DEFAULT 0,
        skipped         integer NOT NULL DEFAULT 0,
        failed          integer NOT NULL DEFAULT 0,
        tombstoned      integer NOT NULL DEFAULT 0,
        error           text,
        PRIMARY KEY (id),
        UNIQUE (tenant_id, id),
        FOREIGN KEY (tenant_id, feed_source_id)
            REFERENCES feed_source (tenant_id, id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX ingest_run_feed_idx ON ingest_run (tenant_id, feed_source_id, started_at DESC)",
    """
    CREATE TABLE product (
        id              uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id       uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        feed_source_id  uuid,
        external_id     text NOT NULL CHECK (length(external_id) BETWEEN 1 AND 255),
        title           text NOT NULL,
        price_cents     bigint NOT NULL CHECK (price_cents >= 0),
        currency        text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
        in_stock        boolean NOT NULL,
        content_hash    text NOT NULL,
        created_at      timestamptz NOT NULL DEFAULT now(),
        updated_at      timestamptz NOT NULL DEFAULT now(),
        deleted_at      timestamptz,
        PRIMARY KEY (id),
        UNIQUE (tenant_id, external_id),
        -- PG15: SET NULL on only the feed column; tenant_id must stay.
        FOREIGN KEY (tenant_id, feed_source_id)
            REFERENCES feed_source (tenant_id, id) ON DELETE SET NULL (feed_source_id)
    )
    """,
    """
    CREATE INDEX product_live_by_feed_idx ON product (tenant_id, feed_source_id)
        WHERE deleted_at IS NULL
    """,
    """
    CREATE TABLE dead_letter (
        id               uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id        uuid NOT NULL,
        ingest_run_id    uuid NOT NULL,
        kind             text NOT NULL CHECK (kind IN ('fetch', 'parse', 'row')),
        payload          jsonb NOT NULL,
        error            text NOT NULL,
        attempts         integer NOT NULL CHECK (attempts >= 1),
        next_attempt_at  timestamptz,
        created_at       timestamptz NOT NULL DEFAULT now(),
        resolved_at      timestamptz,
        PRIMARY KEY (id),
        FOREIGN KEY (tenant_id, ingest_run_id)
            REFERENCES ingest_run (tenant_id, id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX dead_letter_open_idx ON dead_letter (tenant_id, created_at DESC)
        WHERE resolved_at IS NULL
    """,
    """
    CREATE TABLE ingest_job (
        id              uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id       uuid NOT NULL,
        feed_source_id  uuid NOT NULL,
        status          text NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'running', 'done', 'failed')),
        run_after       timestamptz NOT NULL DEFAULT now(),
        attempts        integer NOT NULL DEFAULT 0,
        locked_by       text,
        locked_at       timestamptz,
        finished_at     timestamptz,
        last_error      text,
        created_at      timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (id),
        FOREIGN KEY (tenant_id, feed_source_id)
            REFERENCES feed_source (tenant_id, id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX ingest_job_queue_idx ON ingest_job (run_after) WHERE status = 'queued'",
    """
    CREATE UNIQUE INDEX ingest_job_one_active_idx ON ingest_job (feed_source_id)
        WHERE status IN ('queued', 'running')
    """,
    """
    CREATE TABLE upload (
        id            uuid NOT NULL DEFAULT gen_random_uuid(),
        tenant_id     uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        object_key    text NOT NULL UNIQUE,
        filename      text NOT NULL,
        content_type  text NOT NULL,
        size_bytes    bigint NOT NULL CHECK (size_bytes > 0),
        status        text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'completed', 'aborted')),
        created_at    timestamptz NOT NULL DEFAULT now(),
        completed_at  timestamptz,
        expires_at    timestamptz NOT NULL,
        PRIMARY KEY (id),
        CHECK (starts_with(object_key, 'tenants/' || tenant_id::text || '/'))
    )
    """,
    "CREATE INDEX upload_tenant_idx ON upload (tenant_id, created_at DESC)",
]

DOWNGRADE: list[str] = [
    """
    DROP TABLE IF EXISTS upload, ingest_job, dead_letter, product, ingest_run,
        feed_source, api_key, membership, app_user, tenant CASCADE
    """,
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
