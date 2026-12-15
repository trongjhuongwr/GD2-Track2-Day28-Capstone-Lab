#!/usr/bin/env bash
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v cdc_pw="$CDC_PASSWORD" \
  -v ingest_pw="$INGEST_DB_PASSWORD" \
  -v app_pw="$APP_DB_PASSWORD" \
  -v airflow_pw="$AIRFLOW_DB_PASSWORD" \
  -v litellm_pw="$LITELLM_DB_PASSWORD" \
  -v langfuse_pw="$LANGFUSE_DB_PASSWORD" \
  -v agent_pw="$AGENT_DB_PASSWORD" <<'EOSQL'
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cdc') THEN
    CREATE ROLE cdc WITH LOGIN REPLICATION;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ingest') THEN
    CREATE ROLE ingest WITH LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_app') THEN
    CREATE ROLE agent_app WITH LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'airflow') THEN
    CREATE ROLE airflow WITH LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'litellm') THEN
    CREATE ROLE litellm WITH LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'langfuse') THEN
    CREATE ROLE langfuse WITH LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_state') THEN
    CREATE ROLE agent_state WITH LOGIN;
  END IF;
END $$;

ALTER ROLE cdc WITH LOGIN REPLICATION PASSWORD :'cdc_pw';
ALTER ROLE ingest WITH LOGIN PASSWORD :'ingest_pw';
ALTER ROLE agent_app WITH LOGIN PASSWORD :'app_pw';
ALTER ROLE airflow WITH LOGIN PASSWORD :'airflow_pw';
ALTER ROLE litellm WITH LOGIN PASSWORD :'litellm_pw';
ALTER ROLE langfuse WITH LOGIN PASSWORD :'langfuse_pw';
ALTER ROLE agent_state WITH LOGIN PASSWORD :'agent_pw';

SELECT 'CREATE DATABASE airflow OWNER airflow'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'airflow')\gexec

SELECT 'CREATE DATABASE litellm OWNER litellm'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'litellm')\gexec

SELECT 'CREATE DATABASE langfuse OWNER langfuse'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'langfuse')\gexec

SELECT 'CREATE DATABASE agent OWNER agent_state'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'agent')\gexec

CREATE EXTENSION IF NOT EXISTS vector;
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "agent" <<'EOSQL'
CREATE EXTENSION IF NOT EXISTS vector;
EOSQL
