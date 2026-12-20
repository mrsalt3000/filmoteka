#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Filmoteka — production PostgreSQL backup
#
# Creates a consistent plain-SQL pg_dump of the database, compresses it with
# gzip, writes a .sha256 checksum, optionally copies it off-host via a hook,
# records a media library manifest, and applies GFS retention
# (daily / weekly / monthly).
#
# Runs on the Docker host (cron / systemd timer). By default it executes
# pg_dump inside the PostgreSQL container via `docker compose exec`.
#
# Usage:
#   scripts/prod-backup.sh [--help]
#
# All configuration is via environment variables — see --help and
# docs/backup-restore.md. Secrets are read from env or *_FILE files and are
# never printed or placed on a command line.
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
Usage: prod-backup.sh [--help]

Environment variables:
  COMPOSE_FILE             Compose file (default: docker-compose.prod.yml)
  DB_SERVICE               PostgreSQL service in compose (default: db)
  RUNNER                   How to reach Postgres: compose | docker | local
                           (default: compose; ignored when PG_DUMP_CMD is set)
  DB_CONTAINER             Container name for RUNNER=docker (default: filmoteka-db-1)
  DB_USER                  pg_dump role (default: postgres; BACKUP_DB_USER alias)
  DB_NAME                  Database to dump (default: filmoteka)
  DB_PASSWORD              Password for DB_USER (optional; tests/override)
  DB_PASSWORD_FILE         File containing the password (takes precedence over env)
  DATABASE_URL             URL to extract user/password/db from (optional fallback)
  DATABASE_URL_FILE        File containing the URL (takes precedence over DATABASE_URL)
  PG_DUMP_CMD              Override pg_dump invocation (extra args are appended)
  BACKUP_DIR               Directory for backup files (default: /var/backups/filmoteka)
  RETENTION_DAILY          Keep newest backup per day for N days (default: 7)
  RETENTION_WEEKLY         Keep newest backup per ISO week for N weeks (default: 4)
  RETENTION_MONTHLY        Keep newest backup per month for N months (default: 3)
  BACKUP_REMOTE_CMD        Shell command run after a verified dump; receives
                           BACKUP_FILE and BACKUP_SHA256_FILE in its environment
                           (e.g. 'rclone copy "$BACKUP_FILE" remote:filmoteka/')
  BACKUP_MEDIA_SRC         Optional path to the media library to inventory
  BACKUP_MEDIA_REMOTE_CMD  Shell command to copy/upload media; receives
                           BACKUP_MEDIA_SRC, BACKUP_MEDIA_MANIFEST_FILE,
                           BACKUP_FILE, BACKUP_DIR, BACKUP_TIMESTAMP
  BACKUP_MEDIA_MANIFEST   Build a media manifest (1/0, default: 1); only when
                           BACKUP_MEDIA_SRC is set. Manifest lists relative
                           path, size and mtime without reading file contents.

Output files in BACKUP_DIR:
  filmoteka_YYYYMMDD_HHMMSS.sql.gz         plain SQL dump, gzip-compressed
  filmoteka_YYYYMMDD_HHMMSS.sql.gz.sha256  sha256 checksum
  filmoteka_media_YYYYMMDD_HHMMSS.manifest.txt  media manifest (optional)

Example:
  DB_USER=filmoteka BACKUP_DIR=/var/backups/filmoteka \
    BACKUP_REMOTE_CMD='rclone copy "$BACKUP_FILE" remote:filmoteka/ && rclone copy "$BACKUP_SHA256_FILE" remote:filmoteka/' \
    scripts/prod-backup.sh
EOF
}

for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --) ;;
    -*) printf 'ERROR: unknown option: %s\n' "$arg" >&2; usage >&2; exit 2 ;;
    *)  printf 'ERROR: unexpected argument: %s\n' "$arg" >&2; usage >&2; exit 2 ;;
  esac
done

# ── Configuration defaults ────────────────────────────────────────────────
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.prod.yml}"
DB_SERVICE="${DB_SERVICE:-db}"
DB_CONTAINER="${DB_CONTAINER:-filmoteka-db-1}"
RUNNER="${RUNNER:-compose}"
DB_USER="${DB_USER:-${BACKUP_DB_USER:-}}"
DB_NAME="${DB_NAME:-}"
DB_PASSWORD="${DB_PASSWORD:-}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/filmoteka}"
RETENTION_DAILY="${RETENTION_DAILY:-7}"
RETENTION_WEEKLY="${RETENTION_WEEKLY:-4}"
RETENTION_MONTHLY="${RETENTION_MONTHLY:-3}"
BACKUP_MEDIA_SRC="${BACKUP_MEDIA_SRC:-}"
BACKUP_MEDIA_MANIFEST="${BACKUP_MEDIA_MANIFEST:-1}"
BACKUP_REMOTE_CMD="${BACKUP_REMOTE_CMD:-}"
BACKUP_MEDIA_REMOTE_CMD="${BACKUP_MEDIA_REMOTE_CMD:-}"
PG_DUMP_CMD="${PG_DUMP_CMD:-}"

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"; }

validate_retention() {
  local name="$1" value="$2"
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || die "$name must be a positive integer, got: $value"
}
validate_retention RETENTION_DAILY "$RETENTION_DAILY"
validate_retention RETENTION_WEEKLY "$RETENTION_WEEKLY"
validate_retention RETENTION_MONTHLY "$RETENTION_MONTHLY"

case "$BACKUP_MEDIA_MANIFEST" in
  0|1) ;;
  *) die "BACKUP_MEDIA_MANIFEST must be 1 or 0, got: $BACKUP_MEDIA_MANIFEST" ;;
esac

case "$RUNNER" in
  compose|docker|local) ;;
  *) die "unknown RUNNER: $RUNNER (expected compose, docker or local)" ;;
esac

need_cmd gzip
need_cmd sha256sum
need_cmd flock
need_cmd date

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

# ── Validate paths and tools ───────────────────────────────────────────────
if [ -n "$BACKUP_MEDIA_SRC" ]; then
  [ -d "$BACKUP_MEDIA_SRC" ] || die "BACKUP_MEDIA_SRC is not a directory: $BACKUP_MEDIA_SRC"
  BACKUP_MEDIA_SRC="$(cd -- "$BACKUP_MEDIA_SRC" && pwd)"
fi
if [ -n "$BACKUP_MEDIA_REMOTE_CMD" ] && [ -z "$BACKUP_MEDIA_SRC" ]; then
  die "BACKUP_MEDIA_REMOTE_CMD requires BACKUP_MEDIA_SRC"
fi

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
if [ -z "$PG_DUMP_CMD" ] && [ "$RUNNER" = compose ]; then
  need_cmd docker
  RESOLVED_COMPOSE_FILE="$(resolve_compose_file "$COMPOSE_FILE")"
  [ -f "$RESOLVED_COMPOSE_FILE" ] || die "COMPOSE_FILE not found: $COMPOSE_FILE"
elif [ -z "$PG_DUMP_CMD" ] && [ "$RUNNER" = docker ]; then
  need_cmd docker
elif [ -z "$PG_DUMP_CMD" ] && [ "$RUNNER" = local ]; then
  need_cmd pg_dump
fi
if [ "$BACKUP_MEDIA_MANIFEST" = 1 ] && [ -n "$BACKUP_MEDIA_SRC" ]; then
  need_cmd find
fi

mkdir -p -- "$BACKUP_DIR" || die "cannot create BACKUP_DIR: $BACKUP_DIR"
[ -d "$BACKUP_DIR" ] && [ -w "$BACKUP_DIR" ] || die "BACKUP_DIR is not writable: $BACKUP_DIR"
BACKUP_DIR="$(cd -- "$BACKUP_DIR" && pwd)"

# ── Single-instance lock ───────────────────────────────────────────────────
LOCK_FILE="$BACKUP_DIR/.prod-backup.lock"
exec 9>"$LOCK_FILE" || die "cannot open lock file: $LOCK_FILE"
if ! flock -n 9; then
  die "another backup is already running (lock: $LOCK_FILE)"
fi

# ── Tempfile cleanup ───────────────────────────────────────────────────────
TMP_DUMP=""
TMP_SHA=""
TMP_MANIFEST=""
cleanup() {
  local f
  for f in "$TMP_DUMP" "$TMP_SHA" "$TMP_MANIFEST"; do
    if [ -n "$f" ]; then
      rm -f -- "$f" || true
    fi
  done
}
trap cleanup EXIT

# ── Dump runner ────────────────────────────────────────────────────────────
run_pg_dump() {
  local args=(-U "$DB_USER" -d "$DB_NAME" --no-owner --no-acl --format=plain)
  if [ -n "$PG_DUMP_CMD" ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" bash -c "$PG_DUMP_CMD \"\$@\"" _ "${args[@]}"
    else
      bash -c "$PG_DUMP_CMD \"\$@\"" _ "${args[@]}"
    fi
  elif [ "$RUNNER" = local ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" pg_dump "${args[@]}"
    else
      pg_dump "${args[@]}"
    fi
  elif [ "$RUNNER" = docker ]; then
    if [ -n "$DB_PASSWORD" ]; then
      # `-e PGPASSWORD` without a value copies the variable from the docker
      # client's environment, so the secret is not in process arguments.
      PGPASSWORD="$DB_PASSWORD" docker exec -i -e PGPASSWORD "$DB_CONTAINER" pg_dump "${args[@]}"
    else
      docker exec -i "$DB_CONTAINER" pg_dump "${args[@]}"
    fi
  elif [ "$RUNNER" = compose ]; then
    if [ -n "$DB_PASSWORD" ]; then
      PGPASSWORD="$DB_PASSWORD" docker compose -f "$RESOLVED_COMPOSE_FILE" exec -T \
        -e PGPASSWORD "$DB_SERVICE" pg_dump "${args[@]}"
    else
      docker compose -f "$RESOLVED_COMPOSE_FILE" exec -T \
        "$DB_SERVICE" pg_dump "${args[@]}"
    fi
  else
    die "unknown RUNNER: $RUNNER"
  fi
}

# ── Create dump ────────────────────────────────────────────────────────────
TS="$(date '+%Y%m%d_%H%M%S')"
DUMP_NAME="filmoteka_${TS}.sql.gz"
DUMP_PATH="$BACKUP_DIR/$DUMP_NAME"
SHA_PATH="${DUMP_PATH}.sha256"

[ ! -e "$DUMP_PATH" ] || die "backup file already exists: $DUMP_PATH (refusing to overwrite)"
[ ! -e "$SHA_PATH" ] || die "checksum file already exists: $SHA_PATH (refusing to overwrite)"

TMP_DUMP="$BACKUP_DIR/.${DUMP_NAME}.part.$$"
TMP_SHA="$BACKUP_DIR/.${DUMP_NAME}.sha256.part.$$"

log "Starting backup of database '$DB_NAME' (role '$DB_USER', runner '$RUNNER')"
if ! run_pg_dump | gzip -c > "$TMP_DUMP"; then
  die "pg_dump failed; no backup was created"
fi
[ -s "$TMP_DUMP" ] || die "dump file is empty"
gzip -t "$TMP_DUMP" || die "dump file is not a valid gzip archive"
mv -f -- "$TMP_DUMP" "$DUMP_PATH"
TMP_DUMP=""

( cd -- "$BACKUP_DIR" && sha256sum "$DUMP_NAME" ) > "$TMP_SHA"
mv -f -- "$TMP_SHA" "$SHA_PATH"
TMP_SHA=""
SHA_VALUE="$(awk 'NR==1 {print $1}' "$SHA_PATH")"
DUMP_BYTES="$(wc -c < "$DUMP_PATH" | tr -d ' ')"
log "Dump written: $DUMP_PATH (${DUMP_BYTES} bytes, sha256 ${SHA_VALUE})"

# ── Off-host database hook ─────────────────────────────────────────────────
if [ -n "$BACKUP_REMOTE_CMD" ]; then
  log "Running off-host backup hook"
  if ! BACKUP_FILE="$DUMP_PATH" \
       BACKUP_SHA256_FILE="$SHA_PATH" \
       BACKUP_DIR="$BACKUP_DIR" \
       BACKUP_TIMESTAMP="$TS" \
       BACKUP_DB_NAME="$DB_NAME" \
       bash -c "$BACKUP_REMOTE_CMD"; then
    die "off-host backup hook failed; local backup kept: $DUMP_PATH"
  fi
  log "Off-host backup hook completed"
else
  log "BACKUP_REMOTE_CMD is not set; skipping off-host database copy"
fi

# ── Media manifest and off-host media hook ────────────────────────────────
MANIFEST_PATH=""
if [ -n "$BACKUP_MEDIA_SRC" ]; then
  if [ "$BACKUP_MEDIA_MANIFEST" = 1 ]; then
    MANIFEST_NAME="filmoteka_media_${TS}.manifest.txt"
    MANIFEST_PATH="$BACKUP_DIR/$MANIFEST_NAME"
    TMP_MANIFEST="$BACKUP_DIR/.${MANIFEST_NAME}.part.$$"
    {
      printf '# path\tsize_bytes\tmtime_epoch\n'
      find "$BACKUP_MEDIA_SRC" -type f -printf '%P\t%s\t%T@\n' | LC_ALL=C sort
    } > "$TMP_MANIFEST"
    mv -f -- "$TMP_MANIFEST" "$MANIFEST_PATH"
    TMP_MANIFEST=""
    log "Media manifest written: $MANIFEST_PATH"
  fi
  if [ -n "$BACKUP_MEDIA_REMOTE_CMD" ]; then
    log "Running off-host media hook"
    if ! BACKUP_MEDIA_SRC="$BACKUP_MEDIA_SRC" \
         BACKUP_MEDIA_MANIFEST_FILE="$MANIFEST_PATH" \
         BACKUP_FILE="$DUMP_PATH" \
         BACKUP_DIR="$BACKUP_DIR" \
         BACKUP_TIMESTAMP="$TS" \
         bash -c "$BACKUP_MEDIA_REMOTE_CMD"; then
      die "off-host media hook failed; local database backup kept: $DUMP_PATH"
    fi
    log "Off-host media hook completed"
  else
    warn "BACKUP_MEDIA_REMOTE_CMD is not set; media files were NOT copied off-host"
  fi
else
  log "BACKUP_MEDIA_SRC is not set; media backup skipped"
fi

# ── GFS retention (by timestamp in filename) ──────────────────────────────
# Keep the newest backup per calendar day for the latest RETENTION_DAILY
# distinct days, per ISO week for RETENTION_WEEKLY weeks, and per month for
# RETENTION_MONTHLY months. The newest backup is always kept. Only files
# matching filmoteka_YYYYMMDD_HHMMSS.sql.gz (+ .sha256) are ever deleted.
rotate_backups() {
  local all=() b base ts day week month
  local daily_kept=0 weekly_kept=0 monthly_kept=0 removed=0
  local -A keep=() seen_day=() seen_week=() seen_month=()

  while IFS= read -r b; do
    [ -n "$b" ] && all+=("$b")
  done < <(
    for f in "$BACKUP_DIR"/filmoteka_*.sql.gz; do
      [ -e "$f" ] || continue
      base="${f##*/}"
      [[ "$base" =~ ^filmoteka_[0-9]{8}_[0-9]{6}\.sql\.gz$ ]] || continue
      printf '%s\n' "$base"
    done | LC_ALL=C sort -r
  )

  if [ "${#all[@]}" -eq 0 ]; then
    log "Rotation: no backups found"
    return 0
  fi

  keep["${all[0]}"]=1
  for b in "${all[@]}"; do
    ts="${b#filmoteka_}"
    ts="${ts%.sql.gz}"
    day="${ts%%_*}"
    week="$(date -d "${day:0:4}-${day:4:2}-${day:6:2}" '+%G-%V' 2>/dev/null || printf '%s' "$day")"
    month="${day:0:6}"

    if [ -z "${seen_day[$day]:-}" ] && [ "$daily_kept" -lt "$RETENTION_DAILY" ]; then
      keep["$b"]=1
      seen_day["$day"]=1
      daily_kept=$((daily_kept + 1))
    fi
    if [ -z "${seen_week[$week]:-}" ] && [ "$weekly_kept" -lt "$RETENTION_WEEKLY" ]; then
      keep["$b"]=1
      seen_week["$week"]=1
      weekly_kept=$((weekly_kept + 1))
    fi
    if [ -z "${seen_month[$month]:-}" ] && [ "$monthly_kept" -lt "$RETENTION_MONTHLY" ]; then
      keep["$b"]=1
      seen_month["$month"]=1
      monthly_kept=$((monthly_kept + 1))
    fi
  done

  if [ "${#keep[@]}" -lt 1 ]; then
    die "rotation safety check failed: refusing to prune with empty keep set"
  fi

  for b in "${all[@]}"; do
    if [ -z "${keep[$b]:-}" ]; then
      rm -f -- "$BACKUP_DIR/$b" "$BACKUP_DIR/$b.sha256" || die "failed to prune $b"
      log "Pruned old backup: $b"
      removed=$((removed + 1))
    fi
  done

  log "Rotation: kept ${#keep[@]} of ${#all[@]}, pruned $removed (daily=$RETENTION_DAILY weekly=$RETENTION_WEEKLY monthly=$RETENTION_MONTHLY)"
}

rotate_backups

log "Backup complete: $DUMP_PATH"
