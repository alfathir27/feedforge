"""Per-API-key token buckets in Postgres.

Revision ID: 0004
Revises: 0003

In Postgres rather than in memory: there can be several API processes, and an
in-memory counter resets on every restart. One row per bucket. The whole
refill-and-take is one INSERT ... ON CONFLICT DO UPDATE (app/ratelimit.py), so
there is no read-then-write race between processes.
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"

UPGRADE: list[str] = [
    """
    ALTER TABLE api_key ADD COLUMN rate_limit_per_minute integer NOT NULL DEFAULT 60
        CHECK (rate_limit_per_minute BETWEEN 1 AND 100000)
    """,
    """
    CREATE TABLE rate_limit (
        tenant_id   uuid NOT NULL REFERENCES tenant (id) ON DELETE CASCADE,
        bucket_key  text NOT NULL CHECK (length(bucket_key) BETWEEN 1 AND 200),
        tokens      double precision NOT NULL,
        updated_at  timestamptz NOT NULL,
        PRIMARY KEY (tenant_id, bucket_key)
    )
    """,
    "ALTER TABLE rate_limit ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE rate_limit FORCE ROW LEVEL SECURITY",
    f"""
    CREATE POLICY tenant_isolation ON rate_limit
        AS PERMISSIVE FOR ALL TO PUBLIC
        USING ({TENANT_PREDICATE})
        WITH CHECK ({TENANT_PREDICATE})
    """,
    # Default privileges (0002) granted SELECT/INSERT/UPDATE/DELETE; the
    # limiter needs no DELETE.
    "REVOKE ALL ON rate_limit FROM PUBLIC, feedforge_app, feedforge_worker",
    "GRANT SELECT, INSERT, UPDATE ON rate_limit TO feedforge_app",
]

DOWNGRADE: list[str] = [
    "DROP TABLE IF EXISTS rate_limit",
    "ALTER TABLE api_key DROP COLUMN IF EXISTS rate_limit_per_minute",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
