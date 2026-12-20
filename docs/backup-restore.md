# Backup & Restore

Filmoteka stores all durable application data in PostgreSQL. Media files live in
the media library directory (`LIBRARY_ROOT`) and are mostly immutable; poster
cache and Redis are disposable.

For production use the host scripts:

- `scripts/prod-backup.sh` — consistent `pg_dump`, gzip + sha256, atomic write,
  single-instance lock, GFS retention (7 daily / 4 weekly / 3 monthly), optional
  off-host hook, optional media manifest and media off-host hook.
- `scripts/prod-restore.sh` — checksum/integrity verification, explicit target
  database, confirmation guard, optional creation of a clean database, and
  post-restore verification summary.

The admin API endpoints (`POST /admin/backup`, `/admin/restore/...`) still exist
for development/ad-hoc use and are documented at the end of this page. They are
**not** the production backup path: the API writes uncompressed `.sql` files
without checksums, retention, locking, or off-host copy, and runs inside the
API container using the application's runtime database credentials.

> **Do not backup a live PostgreSQL data volume (`pgdata`) by copying or
> archiving the directory.** A filesystem copy of a running database is not a
> consistent snapshot. Always use `pg_dump` (the scripts below) or
> `pg_basebackup` with WAL archiving.

---

## Production backup

### Quick start

Run from the project directory on the Docker host (or set `COMPOSE_FILE` to an
absolute path):

```bash
cd /opt/filmoteka
DB_USER=filmoteka \
DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password \
BACKUP_DIR=/var/backups/filmoteka \
  scripts/prod-backup.sh
```

In the production Compose stack (`docker-compose.prod.yml`) the owner/superuser
role is `filmoteka` (`POSTGRES_USER`) and the runtime role is `filmoteka_app`.
The default `DB_USER=postgres` assumes a role named `postgres`; **override it
to `filmoteka`** (or a dedicated read-only backup role) in this stack. Restores
must be executed as the owner role (`filmoteka`), not as `filmoteka_app`,
because the runtime role cannot create databases or restore schema objects.

Default execution uses `docker compose -f "$COMPOSE_FILE" exec -T db ...` —
PostgreSQL is not exposed on the host in production. The script runs on the
host, dumps through the running `db` service, and writes files to a host
directory (`/var/backups/filmoteka` by default). Create that directory with
restricted permissions, e.g.:

```bash
sudo install -d -m 700 -o backup -g backup /var/backups/filmoteka
```

The script sets `umask 077`; dumps and checksums are written as `0600`.

### What the script does

1. Takes a single-instance lock (`flock` on `$BACKUP_DIR/.prod-backup.lock`).
   A second concurrent run fails with a clear error instead of racing.
2. Runs `pg_dump --no-owner --no-acl --format=plain` for `DB_NAME` as `DB_USER`
   through the configured runner.
3. Compresses the SQL with `gzip` to a hidden temp file, checks that it is
   non-empty and a valid gzip stream (`gzip -t`), and atomically `mv`s it to
   `$BACKUP_DIR/filmoteka_YYYYMMDD_HHMMSS.sql.gz`.
4. Writes the checksum file `filmoteka_YYYYMMDD_HHMMSS.sql.gz.sha256`
   (`sha256sum` format, relative filename) atomically.
5. Runs the optional database off-host hook (`BACKUP_REMOTE_CMD`). If the hook
   fails, the script exits non-zero, keeps the local dump and checksum, and
   **does not rotate** older backups.
6. If `BACKUP_MEDIA_SRC` is set, writes a media manifest (metadata only) and
   runs the optional media off-host hook (`BACKUP_MEDIA_REMOTE_CMD`).
7. Applies GFS retention to `filmoteka_*.sql.gz` + `.sha256` files.

Secrets (`DB_PASSWORD`, `DB_PASSWORD_FILE`, `DATABASE_URL_FILE`) are never
printed, never passed in process arguments, and `set -x` is not used. When a
password is set, it is exported only to the `docker exec`/`docker compose exec`
client process and passed into the container with `-e PGPASSWORD` (without a
value, so it is not in argv). Inside the container `pg_dump` uses the local
socket. The script accepts `--help` for the full option list.

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `COMPOSE_FILE` | `docker-compose.prod.yml` | Compose file; relative paths are resolved from cwd, then from the project root (parent of `scripts/`) |
| `DB_SERVICE` | `db` | PostgreSQL service name in Compose |
| `RUNNER` | `compose` | `compose`, `docker` (direct `docker exec`), or `local` (host `pg_dump`/`psql`); ignored when `PG_DUMP_CMD`/`PSQL_CMD` is set |
| `DB_CONTAINER` | `filmoteka-db-1` | Container name for `RUNNER=docker` |
| `DB_USER` | `postgres` (alias `BACKUP_DB_USER`) | Role used by `pg_dump`/`psql`; in production Compose use `filmoteka` |
| `DB_NAME` | `filmoteka` | Database to dump (and primary database name used by restore safety guard) |
| `DB_PASSWORD` | — | Password for `DB_USER` (optional; mainly for tests) |
| `DB_PASSWORD_FILE` | — | Read first line of file as password; overrides `DB_PASSWORD` |
| `DATABASE_URL` | — | Optional URL fallback to extract user/password/database |
| `DATABASE_URL_FILE` | — | File containing the URL (takes precedence over `DATABASE_URL`); percent-encoded credentials are decoded; explicit `DB_USER`/`DB_NAME`/`DB_PASSWORD*` win |
| `PG_DUMP_CMD` | — | Custom dump command; `-U <user> -d <db> --no-owner --no-acl --format=plain` are appended and `PGPASSWORD` is set in its environment |
| `BACKUP_DIR` | `/var/backups/filmoteka` | Host directory for dumps, checksums and manifests |
| `RETENTION_DAILY` | `7` | Keep newest backup per day for N distinct days present |
| `RETENTION_WEEKLY` | `4` | Keep newest backup per ISO week for N weeks present |
| `RETENTION_MONTHLY` | `3` | Keep newest backup per month for N months present |
| `BACKUP_REMOTE_CMD` | — | Shell hook run after a verified dump; env: `BACKUP_FILE`, `BACKUP_SHA256_FILE`, `BACKUP_DIR`, `BACKUP_TIMESTAMP`, `BACKUP_DB_NAME` |
| `BACKUP_MEDIA_SRC` | — | Optional media library directory to inventory/copy |
| `BACKUP_MEDIA_REMOTE_CMD` | — | Optional media hook; env: `BACKUP_MEDIA_SRC`, `BACKUP_MEDIA_MANIFEST_FILE`, `BACKUP_FILE`, `BACKUP_DIR`, `BACKUP_TIMESTAMP`. Without it the script warns that media was **not** copied |
| `BACKUP_MEDIA_MANIFEST` | `1` | `1`/`0`; when `BACKUP_MEDIA_SRC` is set, write `filmoteka_media_YYYYMMDD_HHMMSS.manifest.txt` |

### Consistency between database and media

`pg_dump` runs inside a single consistent snapshot (MVCC): the dump is a
point-in-time view of the database even while the API keeps serving
traffic (background jobs run inside the API process; there is no separate
worker in the production stack yet). Schema changes (DDL) are blocked by the
dump's locks.

Media files are separate from PostgreSQL and are rarely imported. The backup
script does not copy media contents itself; it records a manifest at the same
timestamp and delegates copying to `BACKUP_MEDIA_REMOTE_CMD`. The manifest has
one line per regular file with tab-separated columns:

```text
# path  size_bytes  mtime_epoch
movie/file.mkv      4567890123      1766270000.1234567890
```

It is built with `find -printf '%P\t%s\t%T@'`, so it only reads directory
metadata and never reads file contents. Relative paths, sizes and mtimes let
you verify a restored media tree (path+size diff is independent of whether the
copy tool preserved mtime).

Media and database snapshots are not atomic relative to each other. If strict
cross-consistency is required (for example during a bulk import), quiesce
writers first:

```bash
docker compose -f docker-compose.prod.yml stop api
scripts/prod-backup.sh
docker compose -f docker-compose.prod.yml start api
```

Because the backup lock prevents overlapping backup runs, the window between
database dump and media listing is short; the manifest records the observed
media state. Posters are a cache and do not need backup; back up
`LIBRARY_ROOT` (the media library) and keep `LIBRARY_SPEC_PATH`/specs in
version control or with the deployment.

### Off-host copy hook

`BACKUP_REMOTE_CMD` runs only after the dump passed gzip/checksum verification.
It is executed with `bash -c`, with file paths in environment variables, so
paths with spaces are safe. Example with rclone:

```bash
export BACKUP_REMOTE_CMD='rclone copy "$BACKUP_FILE" "$BACKUP_SHA256_FILE" "remote:filmoteka-backups/current/"'
```

Any non-zero hook exit status fails the backup run (non-zero exit) and keeps
the local files for retry; rotation is skipped. The script does not print the
hook command (hooks often embed tokens) — only "Running off-host backup hook".

Media hook example (copy new/changed media and the manifest; `copy` does not
delete remote files):

```bash
export BACKUP_MEDIA_SRC=/srv/filmoteka/library
export BACKUP_MEDIA_REMOTE_CMD='
  rclone copy "$BACKUP_MEDIA_SRC" "remote:filmoteka-media/library/"
  rclone copy "$BACKUP_MEDIA_MANIFEST_FILE" "remote:filmoteka-media/manifests/"'
```

Without `BACKUP_MEDIA_REMOTE_CMD` the script logs a warning (`media files were
NOT copied off-host`) and still exits successfully after recording the local
manifest. If `BACKUP_MEDIA_SRC` is set but is not a directory, the script fails
before dumping.

### Runner overrides

Default mode uses Compose and requires no PostgreSQL client on the host.
Overrides for other environments:

```bash
# Direct container, e.g. local dev stack (container filmoteka-db-1):
RUNNER=docker DB_CONTAINER=filmoteka-db-1 DB_USER=filmoteka scripts/prod-backup.sh

# Local host clients (pg_dump/psql installed on host):
RUNNER=local DB_USER=filmoteka DB_PASSWORD_FILE=... scripts/prod-backup.sh

# Arbitrary wrapper command; script appends pg_dump/psql arguments:
PG_DUMP_CMD='docker exec -i -e PGPASSWORD filmoteka-db-1 pg_dump' ...
PSQL_CMD='docker exec -i -e PGPASSWORD filmoteka-db-1 psql' ...
```

With a custom `*_CMD`, `PGPASSWORD` is present in the command's environment
(not in arguments). If your command talks to a container over TCP and needs the
password, use `-e PGPASSWORD` (value inherited from environment), as above.

### Schedule: cron or systemd timer

Retention is applied on every run; one daily timer is enough (daily, weekly
and monthly buckets are all maintained automatically from the same dump set).

Put non-secret settings in an environment file and keep the password in a
secret file:

```bash
# /etc/filmoteka/backup.env
COMPOSE_FILE=/opt/filmoteka/docker-compose.prod.yml
DB_USER=filmoteka
DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password
BACKUP_DIR=/var/backups/filmoteka
BACKUP_MEDIA_SRC=/srv/filmoteka/library
BACKUP_REMOTE_CMD='rclone copy "$BACKUP_FILE" "$BACKUP_SHA256_FILE" "remote:filmoteka-backups/current/"'
BACKUP_MEDIA_REMOTE_CMD='rclone copy "$BACKUP_MEDIA_MANIFEST_FILE" "remote:filmoteka-media/manifests/"'
```

Cron (daily at 03:15, log to journal/file, exit status visible):

```cron
15 3 * * * backup cd /opt/filmoteka && set -a && . /etc/filmoteka/backup.env && set +a && /opt/filmoteka/scripts/prod-backup.sh >> /var/log/filmoteka-backup.log 2>&1
```

Systemd timer alternative (with basic hardening):

```ini
# /etc/systemd/system/filmoteka-backup.service
[Unit]
Description=Filmoteka production backup
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
User=backup
Group=docker
WorkingDirectory=/opt/filmoteka
EnvironmentFile=/etc/filmoteka/backup.env
ExecStart=/opt/filmoteka/scripts/prod-backup.sh
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/backups/filmoteka
```

```ini
# /etc/systemd/system/filmoteka-backup.timer
[Unit]
Description=Daily Filmoteka backup

[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now filmoteka-backup.timer
systemctl list-timers filmoteka-backup.timer
```

The backup user needs access to the Docker socket (`docker` group) and read
access to `/etc/filmoteka/secrets/db_bootstrap_password` (and media directory
if `BACKUP_MEDIA_SRC` is used). Do not put the password value in crontab or a
world-readable environment file.

---

## Restore

### Safety rules

- `prod-restore.sh` requires an explicit target database (positional or
  `--db`); it refuses to guess.
- **Restoring into the primary database name (`DB_NAME`, default `filmoteka`)
  requires `--force`** plus confirmation (`--yes`, or typing `yes` at a TTY).
- Confirmation is always required: `--yes` in non-interactive contexts, or an
  interactive `yes` prompt.
- Before contacting PostgreSQL, the script checks that the backup is a
  `.sql.gz` file, verifies its adjacent `.sha256` when present (mismatch aborts
  immediately), and runs `gzip -t`. Missing `.sha256` produces a loud warning
  and proceeds without checksum verification.
- `--create-db` creates a **new** database owned by `--owner` (default
  `DB_USER`) and refuses if it already exists. Nothing is dropped.
- The dump is plain SQL without `DROP ... IF EXISTS` / `--clean` and is
  restored with `ON_ERROR_STOP=1`. Restoring into an existing non-empty
  database will normally fail on the first conflicting `CREATE` and leave
  partial state; use a clean database (`--create-db`) for production restores,
  or stop writers and drop/recreate the database yourself.
- `--force` only bypasses the primary-name guard; it does **not** drop or erase
  anything.

Secrets are handled like in the backup script (`DB_PASSWORD`,
`DB_PASSWORD_FILE`, `DATABASE_URL_FILE`, never printed). In production run as
the owner role, e.g. `DB_USER=filmoteka` with
`DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password`.

### Usage

```bash
scripts/prod-restore.sh --help

# Recommended: restore into a fresh database and verify it
scripts/prod-restore.sh \
  --db filmoteka_restore_20261221 \
  --create-db \
  --owner filmoteka \
  --yes \
  /var/backups/filmoteka/filmoteka_20261221_031500.sql.gz

# Or by filename inside BACKUP_DIR (pick on purpose — never guess "latest")
scripts/prod-restore.sh --db filmoteka_verify --create-db --yes \
  filmoteka_20261221_031500.sql.gz

# Restoring into an existing database requires --yes (still destructive/conflict-prone)
scripts/prod-restore.sh --yes filmoteka_20261221_031500.sql.gz filmoteka_restore_20261221
```

The restore pipeline is:

```bash
gzip -dc "$BACKUP_FILE" | docker compose -f "$COMPOSE_FILE" exec -T db \
  psql -X -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$TARGET_DB"
```

with `PGPASSWORD` (when provided) passed via environment and `-e PGPASSWORD`,
never in argv. `RUNNER`, `DB_CONTAINER`, `COMPOSE_FILE`, `DB_SERVICE` and
`PSQL_CMD` work the same way as for backup. `MAINTENANCE_DB` (default
`postgres`) is used for the existence check and `CREATE DATABASE`.

After restore the script prints a summary: target database, backup path,
checksum status, restored table list (first 30), and `public.users` row count
when that table exists.

### Post-restore grants in production

The dump is taken with `--no-acl`, so `GRANT`s and `ALTER DEFAULT PRIVILEGES`
are not in the backup. A database created with `--create-db` and restored as
owner `filmoteka` will therefore **not** automatically allow the runtime role
`filmoteka_app` to connect or read tables. Apply the same grants as
`docker/postgres/init-app-role.sh` before pointing the API at the restored
database, for example (adjust the database/role names):

```sql
GRANT CONNECT ON DATABASE filmoteka_restore_20261221 TO filmoteka_app;
GRANT USAGE ON SCHEMA public TO filmoteka_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO filmoteka_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO filmoteka_app;
ALTER DEFAULT PRIVILEGES FOR ROLE filmoteka IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO filmoteka_app;
ALTER DEFAULT PRIVILEGES FOR ROLE filmoteka IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO filmoteka_app;
```

### Promoting a verified restore

1. Restore into a new database name (`--create-db`) and verify it (see the
   checklist below). Do not restore directly over the live database while the
   API is running.
2. Choose a maintenance window. Stop writers:
   `docker compose -f docker-compose.prod.yml stop api`.
3. Swap databases: either rename the old/new databases while no sessions are
   connected (`ALTER DATABASE filmoteka RENAME TO filmoteka_old; ALTER DATABASE
   filmoteka_restore_20261221 RENAME TO filmoteka;`) or update the
   `database_url` secret to the restored database name and recreate/restart the
   API. Apply runtime-role grants if the database name/ACL changed.
4. Start `api`, run smoke checks, and keep the old database until
   the restored instance is confirmed healthy. Drop `filmoteka_old` after the
   retention/grace period.

If an in-place restore into the main database is unavoidable, stop writers,
take a fresh backup first, and use `--force --yes` (or interactive
confirmation). Because the plain dump does not drop existing objects, an
in-place restore normally requires dropping and recreating the database first.

---

## Retention

Retention is GFS-style and evaluated from the timestamp in each filename
(`filmoteka_YYYYMMDD_HHMMSS.sql.gz`), not from mtime:

- `RETENTION_DAILY` (default 7) — newest backup from each of the last 7 distinct
  days that have backups;
- `RETENTION_WEEKLY` (default 4) — newest backup from each of the last 4 ISO
  weeks that have backups;
- `RETENTION_MONTHLY` (default 3) — newest backup from each of the last 3 months
  that have backups.

The final keep set is the union of the three groups, and the newest backup is
always kept. Files outside the keep set that strictly match
`filmoteka_[0-9]{8}_[0-9]{6}.sql.gz` are deleted together with their
`.sha256`; unrelated files in `BACKUP_DIR` are never touched. Media manifests
are small metadata files and are not pruned by backup rotation. Rotation runs
only after a successful dump, checksum and both configured hooks; a failed
hook leaves all older backups intact. With defaults a daily schedule keeps
roughly a week of daily dumps plus one dump per older retained week and month.

---

## Restore verification checklist (drill)

Run a restore drill on a regular schedule (at least monthly and after schema
migrations), using a backup fetched from the off-host copy to prove the whole
path works, not just the local copy.

1. Fetch the `.sql.gz`, its `.sha256`, and (if used) the media manifest from
   off-host storage into `BACKUP_DIR` or a temporary directory.
2. Verify the download independently before restore:
   ```bash
   sha256sum -c filmoteka_20261221_031500.sql.gz.sha256
   gzip -t filmoteka_20261221_031500.sql.gz
   ```
   (`prod-restore.sh` repeats both checks and aborts on checksum mismatch.)
3. Restore into a temporary database (never the primary name):
   ```bash
   DB_USER=filmoteka \
   DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password \
     scripts/prod-restore.sh \
       --db filmoteka_restore_drill \
       --create-db --owner filmoteka --yes \
       /var/backups/filmoteka/filmoteka_20261221_031500.sql.gz
   ```
4. Check the summary output: expected table count, key tables present
   (`public.users`, `public.films`, `public.media_files`, `public.watch_events`,
   etc.), `users` row count, checksum `verified`.
5. Run spot-check SQL against the restored database (row counts, latest
   records, `alembic_version` revision) and confirm expected data matches
   production:
   ```bash
   docker compose -f docker-compose.prod.yml exec -T db \
     psql -U filmoteka -d filmoteka_restore_drill -Atc \
     "SELECT count(*) FROM users; SELECT version_num FROM alembic_version;"
   ```
6. Apply runtime grants (see above) if you will start the application against
   the restored database; for a pure data drill they are not required.
7. For media: compare path+size lists against the manifest (mtimes may differ
   depending on the copy tool):
   ```bash
   awk -F'\t' 'NR>1 {print $1"\t"$2}' filmoteka_media_20261221_031500.manifest.txt \
     | LC_ALL=C sort > /tmp/manifest-paths.txt
   find /srv/filmoteka/library -type f -printf '%P\t%s\n' \
     | LC_ALL=C sort > /tmp/current-media.txt
   diff -u /tmp/manifest-paths.txt /tmp/current-media.txt
   ```
8. Drop the drill database when done:
   ```bash
   docker compose -f docker-compose.prod.yml exec -T db \
     psql -U filmoteka -d postgres -c \
     'DROP DATABASE filmoteka_restore_drill WITH (FORCE)'
   ```
9. Record the drill result (backup file, date, checks, anomalies) and keep
   logs without secrets.

Monitoring: alert on non-zero `prod-backup.sh` exit, on missing fresh files in
`BACKUP_DIR`, and on failed off-host hook runs; a backup is only as good as a
tested restore.

---

## Legacy: Admin API backup/restore (development / ad-hoc)

> These endpoints are kept for development and ad-hoc admin use. For production
> backups and restores use `scripts/prod-backup.sh` and
> `scripts/prod-restore.sh`: the API path writes uncompressed `.sql`, stores it
> in the API container's `BACKUP_DIR` (`/backups` volume), has no checksum,
> retention, lock, or off-host hook, and runs with the API's runtime database
> credentials. The production API container may not include `pg_dump`/`psql`
> clients at all.

### Via API (admin-only)

```http
POST /admin/backup
Authorization: Bearer <token>
```

Returns `202 Accepted` with a `job_id`. Poll `GET /admin/jobs/{job_id}`
until `status` is `completed`. The result contains the file path and size:

```json
{
  "job_id": 42,
  "status": "pending",
  "type": "backup"
}
```

### Via CLI (inside Docker)

```bash
docker exec filmoteka-api-1 pg_dump \
  -h db -U filmoteka -d filmoteka \
  --no-owner --no-acl \
  > /backups/filmoteka_$(date +%Y%m%d_%H%M%S).sql
```

### Output

Backup files are saved to `BACKUP_DIR` (`/backups` by default) as
`filmoteka_YYYYMMDD_HHMMSS.sql`. Each file is a plain SQL dump suitable for
`psql` restore.

### List backups

```http
GET /admin/backups
Authorization: Bearer <token>
```

Returns a sorted list (newest first) of `.sql` files in the backup directory:

```json
{
  "items": [
    {"filename": "filmoteka_20260610_120000.sql", "size_bytes": 1048576}
  ],
  "total": 1
}
```

### Restore via API (admin-only)

```http
POST /admin/restore/filmoteka_20260610_120000.sql
Authorization: Bearer <token>
```

Returns `202 Accepted` with a `job_id`. Poll until completed.

**Warning:** restoring into the live database can overwrite or conflict with
existing objects; the API path does not wrap the dump in `--clean`/drop logic.
Any changes made after the backup was created will be lost if you recreate the
database first.

### Via CLI (inside Docker)

```bash
docker exec -i filmoteka-api-1 psql -h db -U filmoteka -d filmoteka \
  < /backups/filmoteka_20260610_120000.sql
```

### Configuration

| Setting | Env var | Default | Description |
|---|---|---|---|
| `backup_dir` | `BACKUP_DIR` | `/backups` | Directory for SQL dump files |

In the legacy development Compose stack, mount a host directory when needed:

```yaml
services:
  api:
    volumes:
      - ./backups:/backups
```

Production Compose mounts a named volume `backups` at `/backups` for the API;
host-level production backups from `scripts/prod-backup.sh` are written to the
host `BACKUP_DIR` (`/var/backups/filmoteka`) instead.

### Testing the legacy API

```bash
# Create a backup
curl -X POST http://localhost:8000/admin/backup \
  -H "Authorization: Bearer $(admin_token)"

# List backups
curl http://localhost:8000/admin/backups \
  -H "Authorization: Bearer $(admin_token)"

# Restore
curl -X POST http://localhost:8000/admin/restore/filmoteka_20260610_120000.sql \
  -H "Authorization: Bearer $(admin_token)"
```
