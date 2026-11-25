#!/bin/bash
# From the Mac: put the last commit on the server and restart the app (a backup runs first).
#   deploy/update.sh            (HOST=root@listings by default: the server's Tailscale name)
# Only committed code goes; uncommitted changes, the iOS app and business data stay here. Code on the
# server belongs to root, so the app itself can't change it; data/, batches/ and inbox/ belong to the app.
set -euo pipefail
HOST=${HOST:-root@listings}
cd "$(dirname "$0")/.."
echo "Sending: $(git log --oneline -1)"
[ -z "$(git status --porcelain --untracked-files=no -- . ':!ios')" ] || echo "(Note: uncommitted changes are not sent.)"

ssh "$HOST" 'bash -s' <<'REMOTE'
set -euo pipefail
APP=/srv/ebay-listings
if systemctl is-active --quiet ebay-listings && [ -s /etc/ebay-listings/restic.env ]; then
    systemctl start backup.service || echo "Backup before the update failed; going ahead (see journalctl -u backup)."
fi
REMOTE
git archive --format=tar HEAD | ssh "$HOST" 'set -e; APP=/srv/ebay-listings
    tar -x --no-same-owner -C $APP --exclude=ios --exclude=tests
    chmod +x $APP/deploy/*.sh
    for d in data batches inbox; do mkdir -p $APP/$d; chown listings:listings $APP/$d; done
    [ -x $APP/.venv/bin/python ] || python3 -m venv $APP/.venv
    $APP/.venv/bin/pip install -q --upgrade pip
    $APP/.venv/bin/pip install -q -r $APP/requirements.txt
    cp $APP/deploy/*.service $APP/deploy/*.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --quiet ebay-listings backup.timer backup-check.timer
    if [ -f $APP/data/ebay.db ] && [ -f $APP/.env ]; then
        systemctl restart ebay-listings
        for i in $(seq 20); do curl -fsS -o /dev/null http://127.0.0.1:5050/login && break; sleep 1; done
        curl -fsS -o /dev/null http://127.0.0.1:5050/login && echo "Running." || { echo "Not answering:"; journalctl -u ebay-listings -n 30 --no-pager; exit 1; }
    else
        echo "Code is in place; no data yet (deploy/move.sh brings it)."
    fi'
