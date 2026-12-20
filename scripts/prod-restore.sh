#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Filmoteka — production PostgreSQL restore
#
# Restores a gzip-compressed plain SQL dump produced by scripts/prod-backup.sh
# into an explicitly named database. Verifies the .sha256 checksum (when the
# checksum file exists) and gzip integrity before touching PostgreSQL.
#
# Usage:
#   scripts/prod-restore.sh [OPTIONS] <backup.sql.gz | name-in-BACKUP_DIR> <target_db>
#
# Secrets are read from env or *_FILE files and are never printed or placed
# on a command line. See --help and docs/backup-restore.md.
# ---------------------------------------------------------------------------
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname -- "$SCRIPT_DIR")"

log()  { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: prod-restore.sh [OPTIONS] <backup.sql.gz | name-in-BACKUP_DIR> <target_db>

Arguments:
  backup.sql.gz   Path to the dump, or a filename inside BACKUP_DIR
  target_db       Target database name (or use --db)

Options:
  --db NAME       Target database name (alternative to positional target_db)
  --create-db     Create target_db as a new database before restoring; fails
                  if the database already exists
  --owner NAME    Owner for --create-db (default: DB_OWNER or DB_USER)
  --yes, -y       Skip interactive confirmation (required when not a TTY)
  --force         Required, together with confirmation, to restore into the
                  primary database named by DB_NAME (default: filmoteka)
  -h, --help      Show this help

Environment variables:
  COMPOSE_FILE       Compose file (default: docker-compose.prod.yml)
  DB_SERVICE         PostgreSQL service in compose (default: db)
  RUNNER             How to reach Postgres: compose | docker | local
                     (default: compose; ignored when PSQL_CMD is set)
  DB_CONTAINER       Container name for RUNNER=docker (default: filmoteka-db-1)
  DB_USER            psql role (default: postgres; BACKUP_DB_USER alias)
  DB_NAME            Primary database name for the safety guard (default: filmoteka)
  DB_OWNER           Default owner for --create-db (default: DB_USER)
  DB_PASSWORD        Password for DB_USER (optional; tests/override)
  DB_PASSWORD_FILE   File containing the password (takes precedence over env)
  DATABASE_URL       URL to extract user/password/db from (optional fallback)
  DATABASE_URL_FILE  File containing the URL (takes precedence over DATABASE_URL)
  PSQL_CMD           Override psql invocation (extra args are appended)
  BACKUP_DIR         Directory searched for backup names (default: /var/backups/filmoteka)
  MAINTENANCE_DB     Maintenance database for CREATE DATABASE / existence checks
                     (default: postgres)

Safety:
  * Restoring into an existing database can overwrite or conflict with objects.
  * Restoring into DB_NAME (the primary database) requires both --force and
    confirmation (--yes or typing 'yes' interactively).
  * Verification runs before any database change: gzip integrity and, if the
    adjacent .sha256 file exists, a mandatory checksum comparison.
  * Prefer --create-db into a fresh database, verify it, then switch the app.

Examples:
  scripts/prod-restore.sh --db filmoteka_verify --create-db --yes \
    /var/backups/filmoteka/filmoteka_20261221_030000.sql.gz

  DB_USER=filmoteka scripts/prod-restore.sh --yes \
    filmoteka_20261221_030000.sql.gz filmoteka_restore_test
EOF
}

BACKUP_ARG=""
TARGET_DB=""
CREATE_DB=0
OWNER=""
ASSUME_YES=0
FORCE=0

add_positional() {
  if [ -z "$BACKUP_ARG" ]; then
    BACKUP_ARG="$1"
  elif [ -z "$TARGET_DB" ]; then
    TARGET_DB="$1"
  else
    die "unexpected argument: $1"
  fi
}

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --db)
      [ $# -ge 2 ] || die "--db requires a value"
      [ -z "$TARGET_DB" ] || die "target database specified more than once"
      TARGET_DB="$2"
      shift 2
      ;;
    --db=*)
      [ -z "$TARGET_DB" ] || die "target database specified more than once"
      TARGET_DB="${1#*=}"
      shift
      ;;
    --create-db) CREATE_DB=1; shift ;;
    --owner)
      [ $# -ge 2 ] || die "--owner requires a value"
      OWNER="$2"
      shift 2
      ;;
    --owner=*) OWNER="${1#*=}"; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --force) FORCE=1; shift ;;
    --)
      shift
      while [ $# -gt 0 ]; do
        add_positional "$1"
        shift
      done
      ;;
    -*) printf 'ERROR: unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    *) add_positional "$1"; shift ;;
  esac
done

if [ -z "$BACKUP_ARG" ]; then
  usage >&2
  die "backup file is required"
fi
if [ -z "$TARGET_DB" ]; then
  die "target database is required (positional argument or --db); refusing to guess"
fi
if [ -n "$OWNER" ] && [ "$CREATE_DB" -ne 1 ]; then
  die "--owner is only valid together with --create-db"
fi

# ── Configuration defaults ────────────────────────────────────────────────
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.prod.yml}"
DB_SERVICE="${DB_SERVICE:-db}"
DB_CONTAINER="${DB_CONTAINER:-filmoteka-db-1}"
RUNNER="${RUNNER:-compose}"
DB_USER="${DB_USER:-${BACKUP_DB_USER:-}}"
DB_NAME="${DB_NAME:-}"
DB_PASSWORD="${DB_PASSWORD:-}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/filmoteka}"
MAINTENANCE_DB="${MAINTENANCE_DB:-postgres}"
PSQL_CMD="${PSQL_CMD:-}"

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"; }

case "$RUNNER" in
  compose|docker|local) ;;
  *) die "unknown RUNNER: $RUNNER (expected compose, docker or local)" ;;
esac

# ── Secret loading (values are never printed) ──────────────────────────────
urldecode() {
  local s="$1"
  local out="" c hex ch i=0 len
  len=${#s}
  while [ "$i" -lt "$len" ]; do
    c="${s:i:1}"
    if [ "$c" = "%" ] && [ $((i + 2)) -lt "$len" ]; then
      hex="${s:i+1:2}"
      if [[ "$hex" =~ ^[0-9A-Fa-f]{2}$ ]]; then
        printf -v ch '%b' "\\x$hex"
        out+="$ch"
        i=$((i + 3))
        continue
      fi
    fi
    out+="$c"
    i=$((i + 1))
  done
  printf '%s' "$out"
}

URL_USER=""
URL_PASS=""
URL_DB=""
parse_database_url() {
  local url="$1" rest auth userinfo dbpart
  [[ "$url" == *://* ]] || die "invalid database URL in DATABASE_URL_FILE/DATABASE_URL"
  rest="${url#*://}"
  auth="${rest%%/*}"
  if [[ "$rest" == */* ]]; then
    dbpart="${rest#*/}"
  else
    dbpart=""
  fi
  dbpart="${dbpart%%\?*}"
  URL_DB="$(urldecode "$dbpart")"
  URL_USER=""
  URL_PASS=""
  if [[ "$auth" == *@* ]]; then
    userinfo="${auth%@*}"
    URL_USER="$(urldecode "${userinfo%%:*}")"
    if [[ "$userinfo" == *:* ]]; then
      URL_PASS="$(urldecode "${userinfo#*:}")"
    fi
  fi
}

if [ -n "${DB_PASSWORD_FILE:-}" ]; then
  [ -r "$DB_PASSWORD_FILE" ] || die "DB_PASSWORD_FILE is not readable: $DB_PASSWORD_FILE"
  IFS= read -r DB_PASSWORD < "$DB_PASSWORD_FILE" || true
  DB_PASSWORD="${DB_PASSWORD%$'\r'}"
fi

db_url=""
if [ -n "${DATABASE_URL_FILE:-}" ]; then
  [ -r "$DATABASE_URL_FILE" ] || die "DATABASE_URL_FILE is not readable: $DATABASE_URL_FILE"
  IFS= read -r db_url < "$DATABASE_URL_FILE" || true
  db_url="${db_url%$'\r'}"
elif [ -n "${DATABASE_URL:-}" ]; then
  db_url="$DATABASE_URL"
fi
if [ -n "$db_url" ]; then
  parse_database_url "$db_url"
  unset db_url
fi

if [ -z "$DB_PASSWORD" ] && [ -n "$URL_PASS" ]; then
  DB_PASSWORD="$URL_PASS"
fi
DB_USER="${DB_USER:-${URL_USER:-postgres}}"
DB_NAME="${DB_NAME:-${URL_DB:-filmoteka}}"
unset URL_PASS

PRIMARY_DB="$DB_NAME"
OWNER="${OWNER:-${DB_OWNER:-$DB_USER}}"

# ── Safety guards ──────────────────────────────────────────────────────────
[[ "$TARGET_DB" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "invalid target database name: $TARGET_DB"
if [ "$CREATE_DB" -eq 1 ]; then
  [[ "$OWNER" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "invalid owner name: $OWNER"
fi

if [ "$TARGET_DB" = "$PRIMARY_DB" ] && [ "$FORCE" -ne 1 ]; then
  die "refusing to restore into primary database '$TARGET_DB' without --force (prefer --create-db with a new name)"
fi

# ── Locate and verify backup file ──────────────────────────────────────────
need_cmd gzip
need_cmd sha256sum

if [[ "$BACKUP_ARG" == */* ]]; then
  candidate="$BACKUP_ARG"
elif [ -f "$BACKUP_ARG" ]; then
  candidate="$BACKUP_ARG"
else
  candidate="$BACKUP_DIR/$BACKUP_ARG"
fi
[ -f "$candidate" ] || die "backup file not found: $BACKUP_ARG (also checked $BACKUP_DIR)"
BACKUP_FILE="$(cd -- "$(dirname -- "$candidate")" && pwd)/$(basename -- "$candidate")"

case "$BACKUP_FILE" in
  *.sql.gz) ;;
  *) die "backup file must be a .sql.gz dump: $BACKUP_FILE" ;;
esac

SHA_FILE="${BACKUP_FILE}.sha256"
CHECKSUM_STATUS="not present"
if [ -f "$SHA_FILE" ]; then
  expected="$(awk 'NR==1 {print $1}' "$SHA_FILE")"
  actual="$(sha256sum "$BACKUP_FILE" | awk '{print $1}')"
  [ -n "$expected" ] || die "checksum file is empty or malformed: $SHA_FILE"
  if [ "$expected" != "$actual" ]; then
    die "checksum mismatch for $(basename -- "$BACKUP_FILE") (expected ${expected:0:12}..., got ${actual:0:12}...); aborting"
  fi
  CHECKSUM_STATUS="verified"
  log "Checksum verified: $(basename -- "$BACKUP_FILE")"
else
  warn "checksum file not found: $SHA_FILE — continuing WITHOUT checksum verification"
fi

if ! gzip -t "$BACKUP_FILE"; then
  die "backup file is not a valid gzip archive: $BACKUP_FILE"
fi

# ── Runner setup ───────────────────────────────────────────────────────────
resolve_compose_file() {
  local f="$1"
  if [[ "$f" = /* ]]; then
    printf '%s' "$f"
  elif [ -f "$f" ]; then
    printf '%s/%s' "$(cd -- "$(dirname -- "$f")" && pwd)" "$(basename -- "$f")"
  elif [ -f "$PROJECT_ROOT/$f" ]; then
    printf '%s/%s' "$PROJECT_ROOT" "$f"
  else
    printf '%s' "$f"
  fi
}
RESOLVED_COMPOSE_FILE="$COMPOSE_FILE"
if [ -z "$PSQL_CMD" ] && [ "$RUNNER" = compose ]; then
  need_cmd docker
  RESOLVED_COMPOSE_FILE="$(resolve_compose_file "$COMPOSE_FILE")"
  [ -f "$RESOLVED_COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
elif [ -z "$PSQL_CMD" ] && [ "$RUNNER" = docker ]; then
  need_cmd docker
elif [ -z "$PSQL_CMD" ] && [ "$RUNNER" = local ]; then
  need_cmd psql
fi

run_psql() {
  if [ -n "$PSQL_CMD" ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" bash -c "$PSQL_CMD \"\$@\"" _ -U "$DB_USER" "$@"
    else
      bash -c "$PSQL_CMD \"\$@\"" _ -U "$DB_USER" "$@"
    fi
  elif [ "$RUNNER" = local ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" psql -X -U "$DB_USER" "$@"
    else
      psql -X -U "$DB_USER" "$@"
    fi
  elif [ "$RUNNER" = docker ]; then
    if [ -n "$DB_PASSWORD" ]; then
      # `-e PGPASSWORD` without a value copies the variable from the docker
      # client's environment, so the secret is not in process arguments.
      PGPASSWORD="$DB_PASSWORD" docker exec -i -e PGPASSWORD "$DB_CONTAINER" psql -X -U "$DB_USER" "$@"
    else
      docker exec -i "$DB_CONTAINER" psql -X -U "$DB_USER" "$@"
    fi
  elif [ "$RUNNER" = compose ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" docker compose -f "$RESOLVED_COMPOSE_FILE" exec -T \
        -e PGPASSWORD "$DB_SERVICE" psql -X -U "$DB_USER" "$@"
    else
      docker compose -f "$RESOLVED_COMPOSE_FILE" exec -T \
        "$DB_SERVICE" psql -X -U "$DB_USER" "$@"
    fi
  else
    die "unknown RUNNER: $RUNNER"
  fi
}

# ── Inspect server state (read-only) ───────────────────────────────────────
if ! exists="$(run_psql -d "$MAINTENANCE_DB" -Atc "SELECT 1 FROM pg_database WHERE datname = '$TARGET_DB'")"; then
  die "cannot query database server (runner '$RUNNER', role '$DB_USER'); check connectivity and credentials"
fi

if [ "$CREATE_DB" -eq 1 ]; then
  if [ "$exists" = "1" ]; then
    die "database '$TARGET_DB' already exists; --create-db only creates a new database (drop it first or restore without --create-db)"
  fi
else
  if [ "$exists" != "1" ]; then
    die "database '$TARGET_DB' does not exist; use --create-db to create a clean database"
  fi
fi

# ── Warning and confirmation ───────────────────────────────────────────────
log "Backup file: $BACKUP_FILE (checksum: $CHECKSUM_STATUS)"
if [ "$CREATE_DB" -eq 1 ]; then
  log "Will create new database '$TARGET_DB' owned by '$OWNER'"
else
  warn "Restoring into existing database '$TARGET_DB' may overwrite or conflict with existing objects; changes made after the backup will be lost."
fi
if [ "$TARGET_DB" = "$PRIMARY_DB" ]; then
  warn "TARGET IS THE PRIMARY DATABASE '$PRIMARY_DB' (--force supplied)."
fi

if [ "$ASSUME_YES" -ne 1 ]; then
  if [ ! -t 0 ]; then
    die "non-interactive shell: pass --yes to confirm restore into '$TARGET_DB'"
  fi
  read -r -p "Type 'yes' to restore into '$TARGET_DB': " answer
  [ "$answer" = "yes" ] || die "restore cancelled"
fi

# ── Create target database (optional) ─────────────────────────────────────
if [ "$CREATE_DB" -eq 1 ]; then
  if ! run_psql -d "$MAINTENANCE_DB" -v ON_ERROR_STOP=1 \
       -c "CREATE DATABASE \"$TARGET_DB\" OWNER \"$OWNER\"" >/dev/null; then
    die "failed to create database '$TARGET_DB' (owner '$OWNER')"
  fi
  log "Created database '$TARGET_DB' (owner '$OWNER')"
fi

# ── Restore ────────────────────────────────────────────────────────────────
log "Restoring into database '$TARGET_DB' ..."
if ! gzip -dc "$BACKUP_FILE" | run_psql -v ON_ERROR_STOP=1 -d "$TARGET_DB"; then
  die "restore failed for database '$TARGET_DB'"
fi

# ── Post-restore verification ──────────────────────────────────────────────
tables_sql="SELECT table_schema || '.' || table_name FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema') AND table_type = 'BASE TABLE' ORDER BY 1"
if ! tables="$(run_psql -d "$TARGET_DB" -Atc "$tables_sql")"; then
  die "post-restore verification query failed for database '$TARGET_DB'"
fi

table_count=0
if [ -n "$tables" ]; then
  table_count="$(printf '%s\n' "$tables" | wc -l | tr -d ' ')"
fi

users_count=""
if ! users_flag="$(run_psql -d "$TARGET_DB" -Atc "SELECT CASE WHEN to_regclass('public.users') IS NULL THEN 0 ELSE 1 END")"; then
  die "post-restore verification query failed for database '$TARGET_DB'"
fi
if [ "$users_flag" = "1" ]; then
  if ! users_count="$(run_psql -d "$TARGET_DB" -Atc "SELECT count(*) FROM public.users")"; then
    die "post-restore verification query (users count) failed for database '$TARGET_DB'"
  fi
fi

log "Restore complete."
log "  database: $TARGET_DB"
log "  backup:   $BACKUP_FILE"
log "  checksum: $CHECKSUM_STATUS"
log "  tables:   $table_count"
if [ "$table_count" -gt 0 ]; then
  shown=0
  while IFS= read -r table; do
    [ -n "$table" ] || continue
    if [ "$shown" -lt 30 ]; then
      log "    - $table"
      shown=$((shown + 1))
    fi
  done <<< "$tables"
  if [ "$table_count" -gt 30 ]; then
    log "    ... and $((table_count - 30)) more"
  fi
fi
if [ -n "$users_count" ]; then
  log "  users:    $users_count rows"
fi
