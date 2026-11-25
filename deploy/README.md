# Running the app on a server

The app runs on a small DigitalOcean server that only your team's devices can reach, through Tailscale
(a private network: each person installs the Tailscale app and signs in once). Nothing on the server is
open to the internet. The address is `https://listings.<your-tailnet>.ts.net`, with a real certificate.

Backups, all automatic:

| Copy | What | How often |
|---|---|---|
| DigitalOcean backups | the whole server, restorable in a few clicks | weekly, last 4 kept |
| Backblaze B2 (restic, encrypted) | database, photos, settings; any hour of the last 2 days, any day of the last 30, any month of the last year | hourly; a restore test every month |
| Your Mac (`~/ebay-listings-backup`, then Time Machine) | database and photos | hourly while the Mac is awake |

The website's Checks page shows the last backup, and the home page warns if one failed or none ran for 3 hours.

## Costs (check the current prices when you sign up)

- DigitalOcean Basic droplet, 2 GB: about $12/month, plus about $2.40/month for weekly backups.
- Tailscale: its free plan is for non-commercial use; a business needs a paid plan (tailscale.com/pricing).
- Backblaze B2: a few cents a month at this size.
- Claude: unchanged (about $0.115 an item drafted).

## Step 1: Tailscale (you)

1. Make an account at tailscale.com and pick the plan.
2. Install Tailscale on this Mac and your iPhone and sign in with that account.
3. In the admin console, DNS page: turn on **MagicDNS** and **HTTPS Certificates**. Note the tailnet name
   shown there (something like `tail1234.ts.net`).

## Step 2: the server (you, then Claude)

1. DigitalOcean: Create > Droplets. Ubuntu **24.04 LTS**, a US region (New York is closest to Chicago),
   Basic > Regular > **2 GB / 1 CPU**, tick **weekly backups**, authentication **SSH key** (paste this Mac's
   public key: `pbcopy < ~/.ssh/id_ed25519.pub`), hostname `listings`.
2. Give Claude the droplet's IP address. Claude runs `setup.sh` on it, which prints a Tailscale sign-in
   link: open it to add the server to your tailnet. From then on the public address stops answering; the
   server is reached as `listings` over Tailscale only.
3. Claude sends the code (`deploy/update.sh`).

## Step 3: off-site backups (you)

1. Backblaze: make an account, then B2 > Buckets > Create a bucket: private, any name (e.g.
   `yourshop-listings-backup`). Note its **endpoint** (e.g. `s3.us-east-005.backblazeb2.com`).
2. Application Keys > Add a key: access to **that bucket only**, read and write. Note the keyID and
   applicationKey (shown once).
3. Run `deploy/set_backup.sh` in the terminal (in Claude Code: `! deploy/set_backup.sh`) and paste them in.
   It shows the **backup password once: save it in your password manager.** Without it the backups can't be
   opened; with it, anyone holding the B2 key could read them.

## Step 4: move (Claude, about 30 minutes, nobody using the app)

1. Stop the app on the Mac.
2. `deploy/move.sh https://listings.<your-tailnet>.ts.net` copies the database, photos and settings, sends
   the eBay and USPS secrets straight from the Keychain to the server, and starts it.
3. **The Claude key (you):** at console.anthropic.com make a new API key just for the server, in a
   workspace with a monthly spending limit (e.g. $150). Then `! deploy/set_secret.sh anthropic-api-key` and
   paste it. A break-in on the server could then never spend more than that.
4. `deploy/pull-to-mac.sh install` starts the hourly copy to this Mac.

From then on the server's database is the real one. The Mac's `data/` is an old copy for development and
tests: don't run `cli.py serve` or changing `cli.py` commands against it.

## Step 5: phones and workers

- Each phone: install Tailscale, sign in, then in the Listings app set the server to
  `https://listings.<your-tailnet>.ts.net`.
- A worker: invite them in the Tailscale admin console (Users > Invite); they install Tailscale and sign in.
  Removing them there cuts their access at once, whatever passwords they know.
- Tote labels and stickers printed before the move point at the Mac's old address: the app's own scanner
  still reads them (it only needs the SKU or tote in the code); a phone's camera app won't. Reprint labels as
  you go.

## Day to day

- **New code:** commit on the Mac, then `deploy/update.sh` (backs up, sends the last commit, restarts).
- **`cli.py` commands on the server:** `ssh root@listings`, then
  `cd /srv/ebay-listings && sudo -u listings .venv/bin/python cli.py <command>`.
- **Logs:** `journalctl -u ebay-listings -n 100` (the app), `journalctl -u backup -n 50` (backups).
- **Restore one file or the database from B2:** on the server, `set -a; source /etc/ebay-listings/restic.env`,
  then `restic snapshots` and `restic restore <id> --target /tmp/restore --include <path>`.
- **The eBay sign-in** lasts about 18 months: when it runs out, run `cli.py login` on the Mac, then
  `deploy/move.sh`'s secrets step again (or ask Claude).
- **Security updates** install themselves; the server reboots at 4am when a kernel update needs it.
