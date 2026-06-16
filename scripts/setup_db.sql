-- One-time cluster setup. Run as a superuser, e.g.:
--   sudo -u postgres psql -v ON_ERROR_STOP=1 -f scripts/setup_db.sql
--
-- Creates the three roles and two databases (dev + test). The passwords are
-- local development passwords for a loopback-only cluster, not secrets; change
-- them (and the DSNs in app/config.py / env vars) anywhere else.
--
-- Roles:
--   feedforge_owner   owns the schema, runs migrations. NOT superuser, NOT
--                     BYPASSRLS, so FORCE ROW LEVEL SECURITY applies to it too.
--   feedforge_app     the API's connection. DML only, subject to RLS.
--   feedforge_worker  claims ingest jobs across tenants. Can read the job
--                     queue and a few scheduling columns of feed_source,
--                     nothing else (no product data).

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'feedforge_owner') THEN
    CREATE ROLE feedforge_owner LOGIN PASSWORD 'feedforge_owner_dev'
      NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'feedforge_app') THEN
    CREATE ROLE feedforge_app LOGIN PASSWORD 'feedforge_app_dev'
      NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'feedforge_worker') THEN
    CREATE ROLE feedforge_worker LOGIN PASSWORD 'feedforge_worker_dev'
      NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
END
$$;

-- Lets the owner `SET ROLE feedforge_app` inside a rolled-back transaction
-- (used by the negative-control test). It grants the owner nothing it does
-- not already have.
GRANT feedforge_app TO feedforge_owner;

SELECT 'CREATE DATABASE feedforge OWNER feedforge_owner'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'feedforge')\gexec

SELECT 'CREATE DATABASE feedforge_test OWNER feedforge_owner'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'feedforge_test')\gexec

REVOKE ALL ON DATABASE feedforge FROM PUBLIC;
REVOKE ALL ON DATABASE feedforge_test FROM PUBLIC;
GRANT CONNECT ON DATABASE feedforge TO feedforge_app, feedforge_worker;
GRANT CONNECT ON DATABASE feedforge_test TO feedforge_app, feedforge_worker;
