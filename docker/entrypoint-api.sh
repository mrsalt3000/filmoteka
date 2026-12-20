#!/bin/sh
set -eu

# If a command was passed (for example the one-shot `migrate` service runs
# `alembic upgrade head`), execute it directly instead of starting uvicorn.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

# Backward compatibility for the development compose file, whose API service
# runs migrations on startup. Production sets RUN_MIGRATIONS=0 (and
# ENVIRONMENT=production) and relies on the dedicated `migrate` service.
if [ "${RUN_MIGRATIONS:-}" = "1" ] || \
   { [ -z "${RUN_MIGRATIONS:-}" ] && [ "${ENVIRONMENT:-development}" != "production" ]; }; then
    echo "Running pending migrations..."
    alembic upgrade head
fi

echo "Starting uvicorn..."
# One process only: background jobs run in threads inside the API process.
# The API port is not published; traffic arrives from Caddy on the internal
# network, so proxy headers from it are trusted.
exec uvicorn filmoteka.app:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers 1 \
    --proxy-headers \
    --forwarded-allow-ips "*" \
    --timeout-keep-alive 15 \
    --timeout-graceful-shutdown 30 \
    --no-server-header
