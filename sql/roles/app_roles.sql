-- GridCast application login roles: writer (batch jobs) and reader (API / BI).
--
-- Run by an administrator role with CREATEROLE (local: the `postgres` superuser via
-- init_local.sh; Neon: see docs/DATA_CONTRACT.md "Roles" and docs/CLOUD.md). Idempotent: safe to
-- re-run. Passwords are NOT set here; set them separately, e.g. interactively in psql with
--   \password gridcast_writer
-- so they never appear in files, shell history or logs.
--
-- Object privileges (schemas, tables, views, default privileges) are granted by the Alembic
-- migrations, because they must change together with the schema they refer to.

\set ON_ERROR_STOP on

SELECT 'CREATE ROLE gridcast_writer LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gridcast_writer')
\gexec

SELECT 'CREATE ROLE gridcast_reader LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gridcast_reader')
\gexec

-- No elevated attributes, ever.
ALTER ROLE gridcast_writer NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE gridcast_reader NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

-- Resource guards (per-role defaults; a session can lower but should not need to raise them).
ALTER ROLE gridcast_writer CONNECTION LIMIT 10;
ALTER ROLE gridcast_writer SET statement_timeout = '5min';
ALTER ROLE gridcast_writer SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE gridcast_writer SET timezone = 'UTC';

ALTER ROLE gridcast_reader CONNECTION LIMIT 10;
ALTER ROLE gridcast_reader SET statement_timeout = '15s';
ALTER ROLE gridcast_reader SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE gridcast_reader SET default_transaction_read_only = on;
ALTER ROLE gridcast_reader SET timezone = 'UTC';
