#!/bin/sh
# Create the least-privilege runtime role for the application.
#
# Runs once during the first PostgreSQL initialization
# (/docker-entrypoint-initdb.d/) as the bootstrap superuser from
# POSTGRES_USER/POSTGRES_DB. The password comes from the Compose secret
# /run/secrets/app_db_password. The role has DML rights only (no superuser,
# no CREATE on the schema/database); migrations run as the owner role.

set -eu

APP_DB_ROLE="${APP_DB_ROLE:-filmoteka_app}"
APP_DB_PASSWORD_FILE="${APP_DB_PASSWORD_FILE:-/run/secrets/app_db_password}"
DB_NAME="${POSTGRES_DB:-filmoteka}"
DB_OWNER="${POSTGRES_USER:-filmoteka}"

if [ ! -r "$APP_DB_PASSWORD_FILE" ]; then
    echo "init-app-role: cannot read $APP_DB_PASSWORD_FILE" >&2
    exit 1
fi

# Pass the password to psql through the environment and \getenv, so it does
# not appear in process arguments or logs.
APP_DB_PASSWORD="$(cat "$APP_DB_PASSWORD_FILE")"
if [ -z "$APP_DB_PASSWORD" ]; then
    echo "init-app-role: $APP_DB_PASSWORD_FILE is empty" >&2
    exit 1
fi
export APP_DB_PASSWORD

psql_exec() {
    PGHOST= PGHOSTADDR= psql -v ON_ERROR_STOP=1 \
        --no-password --no-psqlrc \
        --username "$DB_OWNER" \
        --dbname "$DB_NAME" \
        "$@"
}

role_exists="$(
    psql_exec -tA -v app_role="$APP_DB_ROLE" <<'SQL'
SELECT 1 FROM pg_roles WHERE rolname = :'app_role';
SQL
)"

if [ "$role_exists" = "1" ]; then
    echo "init-app-role: role $APP_DB_ROLE already exists, updating password"
    psql_exec -v app_role="$APP_DB_ROLE" <<'SQL'
\getenv app_password APP_DB_PASSWORD
ALTER ROLE :"app_role" WITH LOGIN PASSWORD :'app_password'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
SQL
else
    echo "init-app-role: creating role $APP_DB_ROLE"
    psql_exec -v app_role="$APP_DB_ROLE" <<'SQL'
\getenv app_password APP_DB_PASSWORD
CREATE ROLE :"app_role" WITH LOGIN PASSWORD :'app_password'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
SQL
fi

psql_exec -v app_role="$APP_DB_ROLE" -v db_name="$DB_NAME" -v db_owner="$DB_OWNER" <<'SQL'
GRANT CONNECT ON DATABASE :"db_name" TO :"app_role";
GRANT USAGE ON SCHEMA public TO :"app_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO :"app_role";
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO :"app_role";

-- Tables/sequences created by future migrations (run as the owner role)
-- are automatically granted to the runtime role.
ALTER DEFAULT PRIVILEGES FOR ROLE :"db_owner" IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_role";
ALTER DEFAULT PRIVILEGES FOR ROLE :"db_owner" IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO :"app_role";
SQL

unset APP_DB_PASSWORD
echo "init-app-role: role $APP_DB_ROLE ready"
