#!/bin/bash
# Encrypted, versioned off-site backup of everything the app can't recreate: the database (a consistent
# copy, taken while the app runs), photos, the web sign-in key and .env (no secrets in it on the server).
# Runs hourly (backup.timer). Old copies thin out: every hour for 2 days, every day for 30, every month
# for a year. `backup.sh check` (monthly, backup-check.timer) restores the latest copy and opens it.
# Each run leaves its result in data/backup_status.json, which the website's Checks page shows.
#
# Needs /etc/ebay-listings/restic.env (made by setup.sh, filled in from deploy/README.md):
#   RESTIC_REPOSITORY, RESTIC_PASSWORD, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
set -euo pipefail

APP=/srv/ebay-listings
COPY=/var/backups/ebay-listings
STATUS=$APP/data/backup_status.json
set -a; source /etc/ebay-listings/restic.env; set +a

status() {  # ok|failed, what
    printf '{"at": "%s", "result": "%s", "what": "%s"}\n' "$(date +%Y-%m-%dT%H:%M:%S)" "$1" "$2" > "$STATUS.tmp"
    mv "$STATUS.tmp" "$STATUS"
}
trap 'status failed "${STEP:-backup}"' ERR

if [ "${1:-}" = "check" ]; then
    STEP="restore test"
    rm -rf /tmp/restore-test && mkdir -p /tmp/restore-test
    restic restore latest --target /tmp/restore-test --include "$COPY/ebay.db" --no-lock
    "$APP/.venv/bin/python" - /tmp/restore-test$COPY/ebay.db <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] > 0
PY
    restic check --read-data-subset=5% --no-lock
    rm -rf /tmp/restore-test
    status ok "restore test"
    exit 0
fi

STEP="database copy"
mkdir -p "$COPY"
"$APP/.venv/bin/python" - "$APP/data/ebay.db" "$COPY/ebay.db.tmp" <<'PY'
import sqlite3, sys
src, dst = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
src.backup(dst)  # SQLite's own online backup: consistent even while the app writes
dst.close()
PY
mv "$COPY/ebay.db.tmp" "$COPY/ebay.db"

STEP="upload"
restic backup --quiet --tag hourly "$COPY" "$APP/data" "$APP/batches" "$APP/inbox" "$APP/.env" \
    --exclude "$APP/data/ebay.db" --exclude "$APP/data/ebay.db-wal" --exclude "$APP/data/ebay.db-shm" \
    --exclude "$APP/data/thumbs" --exclude "$STATUS"

if [ "$(date +%H)" = "03" ]; then  # once a day: drop copies past their keep date
    STEP="cleanup"
    restic forget --quiet --keep-hourly 48 --keep-daily 30 --keep-monthly 12 --prune
fi
status ok "backup"
