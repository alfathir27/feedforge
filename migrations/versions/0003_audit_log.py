"""Append-only audit log.

Revision ID: 0003
Revises: 0002

Append-only is enforced by privileges, not by convention:

* 0002 set ALTER DEFAULT PRIVILEGES so every new owner table grants the app
  SELECT/INSERT/UPDATE/DELETE. That would silently give the app UPDATE and
  DELETE here, so everything is revoked first and only the listed
  privileges are granted back.
* feedforge_worker gets INSERT only. Without SELECT, `INSERT ... RETURNING`
  fails, so audit writes never use RETURNING (see app/audit.py).
* The table owner (feedforge_owner) is not bound by grants. That gap is
  documented in docs/runbook.md.
* The FK to tenant is NO ACTION, not CASCADE: FK actions bypass grants, and a
  cascade would let a tenant delete erase its audit trail.
* `id` is an identity column. Identity sequences are not permission-checked
  on insert; a serial would need USAGE, which default privileges do not give.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"

UPGRADE: list[str] = [
    """
    CREATE TABLE audit_log (
        id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        tenant_id      uuid NOT NULL REFERENCES tenant (id),
        actor_kind     text NOT NULL
                       CHECK (actor_kind IN ('user', 'api_key', 'worker', 'system')),
        actor_id       text CHECK (actor_id IS NULL OR length(actor_id) <= 200),
        action         text NOT NULL
                       CHECK (action ~ '^[a-z][a-z0-9_]*([.][a-z][a-z0-9_]*)+$'),
        resource_type  text NOT NULL CHECK (length(resource_type) BETWEEN 1 AND 100),
        resource_id    text CHECK (resource_id IS NULL OR length(resource_id) <= 200),
        detail         jsonb NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(detail) = 'object'),
        created_at     timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX audit_log_recent_idx
        ON audit_log (tenant_id, created_at DESC, id DESC)
    """,
    """
    CREATE INDEX audit_log_action_idx
        ON audit_log (tenant_id, action text_pattern_ops, created_at DESC)
    """,
    "ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE audit_log FORCE ROW LEVEL SECURITY",
    f"""
    CREATE POLICY tenant_isolation ON audit_log
        AS PERMISSIVE FOR ALL TO PUBLIC
        USING ({TENANT_PREDICATE})
        WITH CHECK ({TENANT_PREDICATE})
    """,
    "REVOKE ALL ON audit_log FROM PUBLIC, feedforge_app, feedforge_worker",
    "GRANT SELECT, INSERT ON audit_log TO feedforge_app",
    "GRANT INSERT ON audit_log TO feedforge_worker",
]

DOWNGRADE: list[str] = [
    "DROP TABLE IF EXISTS audit_log",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
