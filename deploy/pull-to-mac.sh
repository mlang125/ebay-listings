#!/bin/bash
# The at-home copy: pull the server's database (the backup copy) and photos to this Mac, over Tailscale.
# Time Machine then copies them again. Runs hourly while the Mac is awake once installed:
#   deploy/pull-to-mac.sh install     (a launchd job; `deploy/pull-to-mac.sh uninstall` removes it)
#   deploy/pull-to-mac.sh             (one pull now)
# Goes to ~/ebay-listings-backup, not this repo's data/, so it never mixes with the development copy.
set -euo pipefail
HOST=${HOST:-root@listings}
DEST="$HOME/ebay-listings-backup"
LABEL=local.ebaylistings.pull
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

case "${1:-}" in
install)
    mkdir -p "$HOME/Library/LaunchAgents" "$DEST"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$SELF</string></array>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$DEST/pull.log</string>
  <key>StandardErrorPath</key><string>$DEST/pull.log</string>
</dict></plist>
EOF
    launchctl unload "$PLIST" 2>/dev/null || true
    launchctl load "$PLIST"
    echo "Installed: pulls every hour into $DEST (log: $DEST/pull.log)."
    exit 0 ;;
uninstall)
    launchctl unload "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed. The copies in $DEST stay."
    exit 0 ;;
esac

mkdir -p "$DEST"
echo "$(date '+%Y-%m-%d %H:%M') pulling"
# -o BatchMode: never stop to ask for a password; if the server can't be reached, try again next hour.
SSH="ssh -o BatchMode=yes -o ConnectTimeout=20"
rsync -a -e "$SSH" "$HOST:/var/backups/ebay-listings/ebay.db" "$DEST/ebay.db.new" && mv "$DEST/ebay.db.new" "$DEST/ebay.db"
rsync -a -e "$SSH" --exclude thumbs/ --exclude 'ebay.db*' "$HOST:/srv/ebay-listings/data" "$HOST:/srv/ebay-listings/batches" \
    "$HOST:/srv/ebay-listings/inbox" "$DEST/"
echo "$(date '+%Y-%m-%d %H:%M') done"
