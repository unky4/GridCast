#!/usr/bin/env bash
# Local / CI bootstrap of GridCast roles and databases. NOT for cloud databases.
#
# Docker runs this automatically on the FIRST start of an empty data volume (it is mounted
# into /docker-entrypoint-initdb.d by compose.yaml). CI runs it against its throwaway
# PostgreSQL service with PGHOST/PGPORT/PGPASSWORD set.
#
# Creates:
#   gridcast_owner  - owns the databases and every schema object; used for migrations only
#   gridcast_writer - batch jobs: read/write data, no DDL           (sql/roles/app_roles.sql)
#   gridcast_reader - API/BI: SELECT on selected analytics views    (sql/roles/app_roles.sql)
#   databases `gridcast` (local development) and `gridcast_test` (disposable, pytest only)
#
# Passwords come from environment variables; the values in compose.yaml are local-only defaults.
set -euo pipefail

: "${GRIDCAST_OWNER_PASSWORD:?must be set}"
: "${GRIDCAST_WRITER_PASSWORD:?must be set}"
: "${GRIDCAST_READER_PASSWORD:?must be set}"
ROLES_SQL="${GRIDCAST_ROLES_SQL:-$(dirname "$0")/app_roles.sql}"
DATABASES="${GRIDCAST_DATABASES:-gridcast gridcast_test}"

admin_psql() {
    psql -v ON_ERROR_STOP=1 --no-psqlrc --username "${POSTGRES_USER:-postgres}" \
        --dbname "${POSTGRES_DB:-postgres}" "$@"
}

# psql variables (-v name=value, used as :'name') are quoted by psql itself, so a password
# can never break out of the SQL string literal.
admin_psql -v owner_pw="${GRIDCAST_OWNER_PASSWORD}" <<'SQL'
SELECT 'CREATE ROLE gridcast_owner LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gridcast_owner')
\gexec
ALTER ROLE gridcast_owner NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE gridcast_owner SET timezone = 'UTC';
ALTER ROLE gridcast_owner PASSWORD :'owner_pw';
SQL

admin_psql -f "${ROLES_SQL}"

admin_psql -v writer_pw="${GRIDCAST_WRITER_PASSWORD}" -v reader_pw="${GRIDCAST_READER_PASSWORD}" <<'SQL'
ALTER ROLE gridcast_writer PASSWORD :'writer_pw';
ALTER ROLE gridcast_reader PASSWORD :'reader_pw';
SQL

for db in ${DATABASES}; do
    admin_psql -v db="${db}" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER gridcast_owner ENCODING ''UTF8'' TEMPLATE template0', :'db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db')
\gexec
-- Nobody may connect or create temporary tables unless granted explicitly.
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO gridcast_writer, gridcast_reader', :'db') \gexec
SQL
    # Inside each database: lock down the `public` schema (PostgreSQL 15+ already removes
    # CREATE from PUBLIC; this makes the intent explicit and repeatable).
    psql -v ON_ERROR_STOP=1 --no-psqlrc --username "${POSTGRES_USER:-postgres}" --dbname "${db}" <<'SQL'
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL
    echo "gridcast init: database ${db} ready"
done
