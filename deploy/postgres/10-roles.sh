#!/bin/sh
set -eu

export NORI_BROKER_APP_INIT_PASSWORD="$(cat /run/secrets/app-password)"
export NORI_BROKER_MIGRATOR_INIT_PASSWORD="$(cat /run/secrets/migrator-password)"

psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<'SQL'
\getenv app_password NORI_BROKER_APP_INIT_PASSWORD
\getenv migrator_password NORI_BROKER_MIGRATOR_INIT_PASSWORD
SET password_encryption = 'scram-sha-256';
CREATE ROLE nori_broker_app LOGIN NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
CREATE ROLE nori_broker_migrator LOGIN NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE PASSWORD :'migrator_password';
CREATE DATABASE nori_ai_broker OWNER nori_broker_migrator;
REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
REVOKE ALL ON DATABASE nori_ai_broker FROM PUBLIC;
GRANT CONNECT ON DATABASE nori_ai_broker TO nori_broker_app;
\connect nori_ai_broker
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL

unset NORI_BROKER_APP_INIT_PASSWORD NORI_BROKER_MIGRATOR_INIT_PASSWORD
