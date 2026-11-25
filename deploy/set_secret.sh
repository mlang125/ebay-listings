#!/bin/bash
# From the Mac: store one secret on the server (typed here, not shown, never written to disk on the Mac).
#   deploy/set_secret.sh anthropic-api-key
#   deploy/set_secret.sh usps-client-id      (and usps-client-secret)
set -euo pipefail
NAME=${1:?Usage: deploy/set_secret.sh <name>, e.g. anthropic-api-key}
HOST=${HOST:-root@listings}
read -rsp "Paste the value for $NAME (it won't show), then press Return: " VALUE; echo
[ -n "$VALUE" ] || { echo "Nothing entered."; exit 1; }
printf '%s' "$VALUE" | ssh "$HOST" "cd /srv/ebay-listings && sudo -u listings /srv/ebay-listings/.venv/bin/python -c '
import sys; from ebay import keychain
assert keychain.SECRETS_FILE, \"SECRETS_FILE is not set in .env\"
keychain.put(sys.argv[1], sys.stdin.read())' '$NAME' && systemctl restart ebay-listings && echo Saved."
