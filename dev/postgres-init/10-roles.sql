-- The database roles of the application: documentation/database.md#roles.
--
-- Run as a superuser, connected to the application's database. The dev
-- Postgres container runs it from /docker-entrypoint-initdb.d on its first
-- start, the integration tests run it in their container, and a native dev
-- install runs it by hand:
--   psql -U postgres -d api -f dev/postgres-init/10-roles.sql
-- It can run again. The passwords are public dev values: a deployment creates
-- the roles with its own (Roadmap I1).

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_owner') THEN
        CREATE ROLE app_owner LOGIN PASSWORD 'app_owner';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_rw') THEN
        CREATE ROLE app_rw LOGIN PASSWORD 'app_rw';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_ro') THEN
        CREATE ROLE app_ro LOGIN PASSWORD 'app_ro';
    END IF;
END
$$;

-- The owner runs the migrations; the default privileges in the migration
-- `grant_app_roles` give the other roles access to every table it creates.
DO $$
BEGIN
    EXECUTE format('ALTER DATABASE %I OWNER TO app_owner', current_database());
END
$$;
ALTER SCHEMA public OWNER TO app_owner;
GRANT USAGE ON SCHEMA public TO app_rw, app_ro;

-- A request or task must not hold a statement or an open transaction for
-- long: it blocks a pooled connection and, with row locks, other requests.
ALTER ROLE app_rw SET statement_timeout = '30s';
ALTER ROLE app_rw SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE app_ro SET statement_timeout = '60s';
ALTER ROLE app_ro SET default_transaction_read_only = on;
