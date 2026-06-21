"""Row-level security, grants, and the narrow cross-tenant entry points.

Revision ID: 0002
Revises: 0001

The tenant predicate is

    tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid

* `current_setting(..., true)` returns NULL instead of raising when the GUC was
  never set on this connection.
* After a transaction that used set_config(..., true) ends, the GUC reverts to
  '' (not to "unset") on that pooled connection. NULLIF turns '' into NULL.
* NULL never equals anything, so a missing tenant context fails closed with
  zero rows, the same way on a fresh and on a reused connection.

Cross-tenant paths, all explicit:
* resolve_tenant(slug)   SECURITY DEFINER, tenant table has no RLS.
* auth_lookup(email)     SECURITY DEFINER over app_user, still filtered by the
                         caller's app.tenant_id (membership is FORCE RLS and
                         the definer is the owner, so RLS applies inside it).
* worker policies        role-targeted policies for feedforge_worker on
                         ingest_job (ALL) and feed_source (SELECT, with a
                         column-level grant). A SECURITY DEFINER function
                         owned by feedforge_owner would NOT work here: the
                         owner is subject to FORCE RLS and the worker has no
                         tenant set, so it would see nothing.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "membership",
    "api_key",
    "feed_source",
    "ingest_run",
    "product",
    "dead_letter",
    "ingest_job",
    "upload",
)
APP_DML_TABLES = (
    "membership",
    "api_key",
    "feed_source",
    "ingest_run",
    "product",
    "dead_letter",
    "upload",
)
TENANT_PREDICATE = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def _upgrade_statements() -> list[str]:
    statements = ["GRANT USAGE ON SCHEMA public TO feedforge_app, feedforge_worker"]
    for table in TENANT_TABLES:
        statements += [
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
            # FOR ALL would reuse USING as WITH CHECK; both spelled out explicitly.
            f"""
            CREATE POLICY tenant_isolation ON {table}
                AS PERMISSIVE FOR ALL TO PUBLIC
                USING ({TENANT_PREDICATE})
                WITH CHECK ({TENANT_PREDICATE})
            """,
        ]
    statements += [
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(APP_DML_TABLES)} TO feedforge_app",
        # The app may enqueue a run for its own feed and read job status.
        "GRANT SELECT, INSERT ON ingest_job TO feedforge_app",
        # Worker: the queue, plus only the scheduling columns of feed_source.
        "GRANT SELECT, INSERT, UPDATE ON ingest_job TO feedforge_worker",
        """
        GRANT SELECT (id, tenant_id, active, interval_seconds, last_run_at)
            ON feed_source TO feedforge_worker
        """,
        """
        CREATE POLICY worker_queue ON ingest_job
            AS PERMISSIVE FOR ALL TO feedforge_worker
            USING (true) WITH CHECK (true)
        """,
        """
        CREATE POLICY worker_schedule ON feed_source
            AS PERMISSIVE FOR SELECT TO feedforge_worker
            USING (true)
        """,
        """
        CREATE FUNCTION resolve_tenant(p_slug text) RETURNS uuid
            LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, public
        AS $fn$
            SELECT t.id FROM public.tenant t WHERE t.slug = lower(p_slug)
        $fn$
        """,
        "REVOKE ALL ON FUNCTION resolve_tenant(text) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION resolve_tenant(text) TO feedforge_app",
        f"""
        CREATE FUNCTION auth_lookup(p_email text)
            RETURNS TABLE (user_id uuid, password_hash text, member_role text)
            LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = pg_catalog, public
        AS $fn$
            SELECT u.id, u.password_hash, m.role
            FROM public.app_user u
            JOIN public.membership m ON m.user_id = u.id
            WHERE u.email = lower(p_email)
              AND m.{TENANT_PREDICATE}
        $fn$
        """,
        "REVOKE ALL ON FUNCTION auth_lookup(text) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION auth_lookup(text) TO feedforge_app",
        # Future tables get DML grants automatically. RLS is NOT automatic;
        # tests/test_rls_invariants.py fails if a new tenant table lacks it.
        # A future *global* table must REVOKE explicitly.
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE feedforge_owner IN SCHEMA public
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO feedforge_app
        """,
    ]
    return statements


def _downgrade_statements() -> list[str]:
    statements = [
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE feedforge_owner IN SCHEMA public
            REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM feedforge_app
        """,
        "DROP FUNCTION IF EXISTS auth_lookup(text)",
        "DROP FUNCTION IF EXISTS resolve_tenant(text)",
        "DROP POLICY IF EXISTS worker_schedule ON feed_source",
        "DROP POLICY IF EXISTS worker_queue ON ingest_job",
        "REVOKE ALL ON ingest_job FROM feedforge_app, feedforge_worker",
        "REVOKE ALL ON feed_source FROM feedforge_worker",
        f"REVOKE ALL ON {', '.join(APP_DML_TABLES)} FROM feedforge_app",
    ]
    for table in TENANT_TABLES:
        statements += [
            f"DROP POLICY IF EXISTS tenant_isolation ON {table}",
            f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY",
            f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY",
        ]
    statements.append("REVOKE USAGE ON SCHEMA public FROM feedforge_app, feedforge_worker")
    return statements


def upgrade() -> None:
    for statement in _upgrade_statements():
        op.execute(statement)


def downgrade() -> None:
    for statement in _downgrade_statements():
        op.execute(statement)
