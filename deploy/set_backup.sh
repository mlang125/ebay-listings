#!/bin/bash
# From the Mac, once: connect the server's hourly backups to a Backblaze B2 bucket (deploy/README.md, step 3).
# Asks for the bucket's endpoint and name and the application key (typed here, not shown, never written to
# disk on the Mac). The server makes the backup password and shows it once: save it in your password manager,
# because without it the backups can't be opened.
set -euo pipefail
HOST=${HOST:-root@listings}
read -rp "B2 bucket endpoint (e.g. s3.us-east-005.backblazeb2.com): " ENDPOINT
read -rp "B2 bucket name: " BUCKET
read -rp "B2 keyID: " KEY_ID
read -rsp "B2 applicationKey (won't show): " KEY; echo
[ -n "$ENDPOINT" ] && [ -n "$BUCKET" ] && [ -n "$KEY_ID" ] && [ -n "$KEY" ] || { echo "All four are needed."; exit 1; }

printf '%s\n%s\n%s\n%s\n' "$ENDPOINT" "$BUCKET" "$KEY_ID" "$KEY" | ssh "$HOST" 'bash -c '"'"'
set -euo pipefail
read -r ENDPOINT; read -r BUCKET; read -r KEY_ID; read -r KEY
F=/etc/ebay-listings/restic.env
if grep -q "^RESTIC_PASSWORD=" $F 2>/dev/null; then
    PASSWORD=$(grep "^RESTIC_PASSWORD=" $F | cut -d= -f2-); NEW=0
else
    PASSWORD=$(head -c 24 /dev/urandom | base64 | tr -d "/+=" | head -c 32); NEW=1
fi
umask 077
cat > $F <<EOF
RESTIC_REPOSITORY=s3:https://$ENDPOINT/$BUCKET/ebay-listings
RESTIC_PASSWORD=$PASSWORD
AWS_ACCESS_KEY_ID=$KEY_ID
AWS_SECRET_ACCESS_KEY=$KEY
EOF
chown listings:listings $F
sudo -u listings bash -c "set -a; source $F; restic cat config >/dev/null 2>&1 || restic init"
systemctl start backup.service && echo "First backup done."
if [ $NEW = 1 ]; then
    echo
    echo "BACKUP PASSWORD (save it in your password manager now; it is shown only this once):"
    echo "    $PASSWORD"
fi
'"'"
