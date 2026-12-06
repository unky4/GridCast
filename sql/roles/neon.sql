-- Execute as Neon owner using psql, BEFORE migrations. No passwords in this file.
-- SQL-created roles avoid console-created neon_superuser membership.
\set ON_ERROR_STOP on
SELECT 'CREATE ROLE gridcast_writer LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='gridcast_writer') \gexec
SELECT 'CREATE ROLE gridcast_reader LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='gridcast_reader') \gexec
ALTER ROLE gridcast_writer CONNECTION LIMIT 10;
ALTER ROLE gridcast_writer SET statement_timeout='5min';
ALTER ROLE gridcast_writer SET idle_in_transaction_session_timeout='60s';
ALTER ROLE gridcast_reader CONNECTION LIMIT 10;
ALTER ROLE gridcast_reader SET statement_timeout='15s';
ALTER ROLE gridcast_reader SET idle_in_transaction_session_timeout='30s';
ALTER ROLE gridcast_reader SET default_transaction_read_only=on;
-- Neon rejects psql's client-hashed \password operation.
-- Initialise temporary passwords with cloud_admin.py bootstrap-passwords, then
-- reset BOTH in Neon Console before using runtime URLs. See docs/CLOUD.md.
-- Review: both must have false admin attributes and no neon_superuser membership.
SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls,
       pg_has_role(rolname, 'neon_superuser', 'member') AS elevated_membership
FROM pg_roles WHERE rolname IN ('gridcast_writer','gridcast_reader');
-- Migrations apply all object/default grants as the actual owner.
