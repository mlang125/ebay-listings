#!/bin/bash
# One-time setup of a fresh Ubuntu 24.04 DigitalOcean droplet, run as root (see deploy/README.md):
#   bash setup.sh
# Safe to run again. Afterwards nothing on the server is reachable from the internet: the website and
# SSH work only over Tailscale, and the site is served at https://<name>.<tailnet>.ts.net.
set -euo pipefail

APP=/srv/ebay-listings
TZ_NAME=America/Chicago   # the app stores local times; keep the owner's timezone

echo "== Timezone, updates and tools"
timedatectl set-timezone "$TZ_NAME"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get upgrade -yq
apt-get install -yq python3-venv python3-dev build-essential unattended-upgrades restic rsync ufw
# Security updates install themselves daily; a kernel update reboots at 4am (the app restarts on its own).
cat > /etc/apt/apt.conf.d/52ebay-listings <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "04:00";
EOF

echo "== The app's user and folders"
id listings >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/listings --shell /usr/sbin/nologin listings
mkdir -p "$APP" /etc/ebay-listings /var/backups/ebay-listings
chown listings:listings "$APP" /var/backups/ebay-listings
chown listings:listings /etc/ebay-listings && chmod 700 /etc/ebay-listings
touch /etc/ebay-listings/restic.env && chown listings:listings /etc/ebay-listings/restic.env && chmod 600 /etc/ebay-listings/restic.env

echo "== SSH: keys only"
cat > /etc/ssh/sshd_config.d/50-ebay-listings.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
EOF
systemctl reload ssh

echo "== Tailscale"
if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh   # Tailscale's official installer
fi
tailscale status >/dev/null 2>&1 || tailscale up --hostname=listings   # prints a sign-in link: open it once

echo "== Firewall: nothing in from the internet, everything over Tailscale"
ufw default deny incoming
ufw default allow outgoing
ufw allow in on tailscale0
ufw --force enable

echo "== Services"
if [ -f "$APP/deploy/ebay-listings.service" ]; then
    cp "$APP"/deploy/ebay-listings.service "$APP"/deploy/backup.service "$APP"/deploy/backup.timer \
       "$APP"/deploy/backup-check.service "$APP"/deploy/backup-check.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable ebay-listings backup.timer backup-check.timer
fi

echo
echo "Done. Check: 'tailscale status' shows this server, and 'ufw status' shows only tailscale0 allowed."
echo "From now on connect with: ssh root@listings   (over Tailscale; the public address no longer answers)"
