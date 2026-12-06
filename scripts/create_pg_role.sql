-- Screener: DBA script that creates the PostgreSQL role and database the Screener connects as. Idempotent.
--
-- Run as a role that may create roles and databases. From the shell:
--
--   psql -X -h HOST -U postgres -d postgres \
--        -v role=screener -v dbname=screener -v set_password=1 \
--        -f scripts/create_pg_role.sql
--
-- Variables (psql -v NAME=VALUE):
--   role            required  login role the Screener uses
--   dbname          required  database it connects to (created if missing)
--   set_password    optional  any value: prompt for the role's password (hidden, sent already hashed). The password is never
--                             a variable, a file or an argument; the script contains none.
--   skip_create_db  optional  any value: do not create the database, it must already exist
--   connlimit       optional  CONNECTION LIMIT of the role (default 20)
--
-- What the Screener needs: LOGIN and CONNECT, and CREATE in its own database to make its tables, indexes and triggers.
-- The tables are unqualified, so the role gets its own schema (named like the role) as the first entry of its search_path.
-- Nothing else: not superuser, not CREATEDB/CREATEROLE/REPLICATION/BYPASSRLS, no rights on any other database.

\set ON_ERROR_STOP on
\set QUIET on

\if :{?role}
\else
  \echo 'error: pass -v role=NAME'
  \quit
\endif
\if :{?dbname}
\else
  \echo 'error: pass -v dbname=NAME'
  \quit
\endif
\if :{?connlimit}
\else
  \set connlimit 20
\endif

SELECT format('CREATE ROLE %I', :'role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT %s',
              :'role', (:'connlimit')::int) \gexec

\if :{?skip_create_db}
\else
  SELECT format('CREATE DATABASE %I', :'dbname')
   WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dbname') \gexec
\endif
SELECT format('GRANT CONNECT, CREATE ON DATABASE %I TO %I', :'dbname', :'role') \gexec

-- the role's own schema, so no CREATE on schema public is needed (PostgreSQL 15 and later withhold it)
\connect :dbname
SELECT format('CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION %I', :'role', :'role') \gexec
SELECT format('ALTER ROLE %I IN DATABASE %I SET search_path = %I', :'role', :'dbname', :'role') \gexec

\if :{?set_password}
  \password :role
\endif

\unset QUIET
\echo 'done: role' :role 'can connect to' :dbname 'and create its own tables in schema' :role '.'
\echo 'Next: put the connection string in <home>/secrets/pg.dsn (mode 600), see ./setup.sh'
