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

-- Database names. The defaults match app/config.py and tests/conftest.py;
-- override only to build a throwaway copy, e.g.
--   psql ... -v dev_db=ff_scratch -v test_db=ff_scratch_test -f scripts/setup_db.sql
\if :{?dev_db}
\else
  \set dev_db feedforge
\endif
\if :{?test_db}
\else
  \set test_db feedforge_test
\endif

-- Always UTF8 with a C.utf8 collation, cloned from template0 so the cluster's
-- default encoding does not matter. On a cluster initialised as SQL_ASCII,
-- inheriting from template1 would give a SQL_ASCII database and psycopg would
-- hand back bytes instead of str. On an already-UTF8 cluster (the postgres
-- image in CI) this changes nothing observable.
SELECT format(
  'CREATE DATABASE %I OWNER feedforge_owner ENCODING %L'
  ' LC_COLLATE %L LC_CTYPE %L TEMPLATE template0',
  d.name, 'UTF8', 'C.utf8', 'C.utf8')
FROM (VALUES (:'dev_db'), (:'test_db')) AS d(name)
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = d.name)\gexec

-- The CREATEs above are skipped for databases that already exist, so refuse
-- to continue if one of them was created earlier with the wrong encoding.
SELECT format(
  'DO $guard$ BEGIN RAISE EXCEPTION %L; END $guard$',
  format('database %s has encoding %s, expected UTF8; recreate it with this'
         ' script (after dumping anything you need from it)',
         datname, pg_encoding_to_char(encoding)))
FROM pg_database
WHERE datname IN (:'dev_db', :'test_db')
  AND encoding <> pg_char_to_encoding('UTF8')\gexec

REVOKE ALL ON DATABASE :"dev_db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"test_db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"dev_db" TO feedforge_app, feedforge_worker;
GRANT CONNECT ON DATABASE :"test_db" TO feedforge_app, feedforge_worker;
