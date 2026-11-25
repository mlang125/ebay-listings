#!/bin/bash
# From the Mac, once: move the app and its data to the server. Stop the Mac's server first, so nothing
# changes here after the copy (two live copies would drift apart).
#   deploy/move.sh https://listings.<your-tailnet>.ts.net
# Afterwards set the Claude key (deploy/set_secret.sh) and point the phones at the new address.
set -euo pipefail
URL=${1:?Usage: deploy/move.sh https://listings.<your-tailnet>.ts.net}
HOST=${HOST:-root@listings}
APP=/srv/ebay-listings
cd "$(dirname "$0")/.."

if pgrep -f "cli.py serve" >/dev/null; then
    echo "The Mac's web app is still running. Stop it (Ctrl-C in its window), then run this again."; exit 1
fi

echo "== Code"
deploy/update.sh

echo "== Data (database, photos): $(du -sh data batches inbox | awk '{print $1}' | paste -sd+ -)"
rsync -a --delete --exclude thumbs/ --exclude 'ebay.db-wal' --exclude 'ebay.db-shm' data batches inbox "$HOST:$APP/"
ssh "$HOST" "chown -R listings:listings $APP/data $APP/batches $APP/inbox"

echo "== Settings (.env, with the server's lines)"
grep -v -E '^(BEHIND_PROXY|SECRETS_FILE|LABEL_URL)=' .env | cat - <(printf 'BEHIND_PROXY=1\nSECRETS_FILE=/etc/ebay-listings/secrets.json\nLABEL_URL=%s\n' "$URL") \
    | ssh "$HOST" "cat > $APP/.env && chown root:listings $APP/.env && chmod 640 $APP/.env"

echo "== eBay and USPS secrets (straight from the Keychain to the server; never written to disk here)"
.venv/bin/python deploy/export_secrets.py | ssh "$HOST" "umask 077; cat > /etc/ebay-listings/secrets.json.new &&
    if [ -f /etc/ebay-listings/secrets.json ]; then
        /srv/ebay-listings/.venv/bin/python -c 'import json,sys; old=json.load(open(sys.argv[1])); old.update(json.load(open(sys.argv[2]))); json.dump(old, open(sys.argv[2], \"w\"), indent=1)' /etc/ebay-listings/secrets.json /etc/ebay-listings/secrets.json.new
    fi
    mv /etc/ebay-listings/secrets.json.new /etc/ebay-listings/secrets.json && chown listings:listings /etc/ebay-listings/secrets.json"

echo "== HTTPS address and start"
ssh "$HOST" "tailscale serve --bg http://127.0.0.1:5050 >/dev/null && systemctl restart ebay-listings && sleep 3 &&
    curl -fsS -o /dev/null http://127.0.0.1:5050/login && echo Running."
echo
echo "Moved. Open $URL"
echo "Still to do: deploy/set_secret.sh anthropic-api-key   (the server's own Claude key, with a spending limit)"
