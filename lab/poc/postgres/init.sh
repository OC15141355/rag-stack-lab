#!/bin/sh
# Runs once on an empty data dir (docker-entrypoint-initdb.d). Passwords are passed as psql variables
# (:'var' quoting), never interpolated by the shell into SQL.
set -eu
psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres \
  -v bifrost_pw="$BIFROST_DB_PASSWORD" -v broker_pw="$POC_BROKER_DB_PASSWORD" \
  -v team_a_pw="$POC_DB_PASSWORD_TEAM_A" -v team_b_pw="$POC_DB_PASSWORD_TEAM_B" -v team_c_pw="$POC_DB_PASSWORD_TEAM_C" <<'SQL'
CREATE ROLE bifrost LOGIN PASSWORD :'bifrost_pw' CONNECTION LIMIT 60;
CREATE DATABASE bifrost_config OWNER bifrost ENCODING 'UTF8' TEMPLATE template0;
CREATE DATABASE bifrost_logs OWNER bifrost ENCODING 'UTF8' TEMPLATE template0;
CREATE DATABASE poc_tests OWNER postgres ENCODING 'UTF8' TEMPLATE template0;
-- nobody but the owner may connect or create TEMP tables unless granted below
REVOKE ALL ON DATABASE bifrost_config FROM PUBLIC;
REVOKE ALL ON DATABASE bifrost_logs FROM PUBLIC;
REVOKE ALL ON DATABASE poc_tests FROM PUBLIC;
-- read roles: statement_timeout, connection limit, CONNECT only (no TEMP), SELECT granted per view by dbsetup
CREATE ROLE poc_broker LOGIN PASSWORD :'broker_pw' CONNECTION LIMIT 5;
CREATE ROLE grafana_team_a LOGIN PASSWORD :'team_a_pw' CONNECTION LIMIT 3;
CREATE ROLE grafana_team_b LOGIN PASSWORD :'team_b_pw' CONNECTION LIMIT 3;
CREATE ROLE grafana_team_c LOGIN PASSWORD :'team_c_pw' CONNECTION LIMIT 3;
ALTER ROLE poc_broker SET statement_timeout = '5s';
ALTER ROLE grafana_team_a SET statement_timeout = '5s';
ALTER ROLE grafana_team_b SET statement_timeout = '5s';
ALTER ROLE grafana_team_c SET statement_timeout = '5s';
ALTER ROLE poc_broker SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE grafana_team_a SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE grafana_team_b SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE grafana_team_c SET idle_in_transaction_session_timeout = '10s';
GRANT CONNECT ON DATABASE bifrost_logs TO poc_broker, grafana_team_a, grafana_team_b, grafana_team_c;
\connect bifrost_logs
REVOKE ALL ON SCHEMA public FROM PUBLIC;
\connect bifrost_config
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL
