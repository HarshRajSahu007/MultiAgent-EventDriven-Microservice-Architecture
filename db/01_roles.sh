#!/bin/sh
# One database login per service, and each one sees only its own schema. A hole in an
# agent does not expose password hashes, and a hole in the help-centre agent reaches no
# database at all: it has no login.
# Postgres runs this once, when the data volume is first created.
set -e

psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -v auth_pw="$AUTH_DB_PASSWORD" \
  -v orchestrator_pw="$ORCHESTRATOR_DB_PASSWORD" \
  -v orders_agent_pw="$ORDERS_AGENT_DB_PASSWORD" \
  -v orders_tools_pw="$ORDERS_TOOLS_DB_PASSWORD" \
  -v audit_pw="$AUDIT_DB_PASSWORD" <<'SQL'
CREATE ROLE auth_svc         LOGIN PASSWORD :'auth_pw'         NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orchestrator_svc LOGIN PASSWORD :'orchestrator_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orders_agent_svc LOGIN PASSWORD :'orders_agent_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orders_tools_svc LOGIN PASSWORD :'orders_tools_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE audit_svc        LOGIN PASSWORD :'audit_pw'        NOSUPERUSER NOCREATEDB NOCREATEROLE;
SQL
