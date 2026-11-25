# ebay-listings: notes for Claude

A resale business's eBay tool: drafts listings from tote photos, publishes through eBay's
Sell APIs, tracks every item's tote and status in SQLite, and has a Flask web app for the
owner's small team (more workers later). README.md explains the commands and pages;
docs/ROADMAP.md has the plan.

## Hard rules

- **The GitHub repo is public.** Never commit business data: CSVs, the database, photos,
  drafts, `.env`, buyer details, sales figures, addresses, policy IDs, keys. `.gitignore`
  covers `data/`, `batches/`, `inbox/`, `*.csv`, `.env`. Check `git diff --cached` before committing.
- **Never change anything on eBay** (publish, revise or end listings, offers, photo uploads,
  policies) and never message buyers. `.env` has `EBAY_READ_ONLY=1`, which makes the code refuse;
  leave it on. Read-only calls (order sync, comps, categories, the listing check) are fine but keep them rare.
  Trading API calls are POSTs even when they only read, so `ebay/trading.py` has its own allow-list
  (`READ_CALLS`, just GetMyeBaySelling). Only ever add calls that change nothing on eBay.
- **Keep Claude API calls rare and small.** The key is for the drafter; don't run
  `draft-test` or other paid calls unless the owner asks.
- **The real database is `data/ebay.db`.** Change its schema only with a new numbered migration in
  `ebay/db.py` (never edit an old one). Back it up first (`cp data/ebay.db data/ebay-before-<what>.db`).
  Experiment on copies.
- **Every change to an item records who did it** (`db.log_event`, `db.set_status`, `db.move` with a user).
  Keep it that way for anything new.
- **Commits list only the owner as author**: no Co-Authored-By or "Generated with" lines.
- Don't touch other repositories, especially valify-all and valify-data-pipeline.
- No buyer names, emails or addresses are stored anywhere; keep it that way.

## Server

`deploy/` runs it on a DigitalOcean droplet reached only over Tailscale (`deploy/README.md` has the steps):
gunicorn (one process, threads) behind `tailscale serve` for HTTPS, secrets in `/etc/ebay-listings/secrets.json`
(`SECRETS_FILE` in .env; `ebay/keychain.py` reads it instead of the macOS Keychain), hourly encrypted restic
backups to Backblaze B2 (`deploy/backup.sh`; status on the Checks page) and an hourly copy pulled to the Mac.
`deploy/update.sh` sends the last commit and restarts. Once moved, the server's database is the real one.

## Working on it

- Python 3.12 venv: `.venv/bin/python cli.py ...`. Web app: `.venv/bin/python cli.py serve`
  (port 5050; `--lan` for phones on the home wifi; it restarts itself when Python code changes, debugger off).
  Server-rendered Flask + Jinja, one stylesheet
  (`web/static/style.css`, light and dark), no JS framework. Keep it that way: small, plain, works on a phone.
- Test: `.venv/bin/python tests/test_web.py` runs the whole web app against a temp copy of the
  real database with eBay and Claude faked. Run it after every change; extend it for new features.
- Shell quirks on this Mac: `cat` is aliased to bat and `cp` is aliased; use `/bin/cat`, `/bin/cp`, `/bin/ls`.
- Match the existing code: short functions, plain SQL with `?` parameters (so a move to Postgres
  stays easy), docstrings that say why, user-facing text in plain English.

## Current state

Real inventory and order history are loaded (see `cli.py items`, `cli.py sales`). Totes are
`<letter><number>`; `OT` = other place, `UN` = needs a tote. Drafts live in the `drafts` table
(JSON per SKU). Photos uploaded in the web app land in `inbox/<tote>-<date>/` (numbered in upload
order; `batches.source = 'upload'`). Drafting one means: split at the whiteboard divider photos, write
`batches/<batch>/drafts.json` plus `batches/<batch>/photos/`, then `cli.py import-drafts <batch>`. The drafter also reads the owner's `ASSUMPTIONS.md` and `CHECKLIST.md` (repo root) into its prompt for every
request (`drafter.seller_notes`); add drafting rules there, not in the code, when they're the owner's preferences.
Example listings the owner liked live in `data/listing_examples.json` (gitignored: listing data) and go in as a style
reference (`drafter.style_examples`). Before drafting, `ebay/lookup.py` searches eBay by the first photo (Browse API,
app token, read only, free) and Claude gets the matches; when 3 of the top 5 agree they set the category. Claude's
questions (`needs_check`) are optional advice: they never block publishing, at most 3, never about weight or size;
skipping is free and skipped or answered questions are never asked again (`settled_questions`). What does block is
`problems()`, including required item specifics still empty (`drafter.missing_required`). The Claude API drafter (`ebay/drafter.py`) is tested (Opus 5.5 is best, about
$0.10/item).

The phone app API (`web/api.py`, documented in `docs/API.md`) covers everything the website does. The iOS app (`ios/`,
SwiftUI) has a screen for all of it; a new website feature needs its API endpoint and app screen too. DEBUG builds
take `-debugToken`, `-server`, `-tab`, `-debugShoot`, `-debugDraft <sku>`, `-debugOpen <tote|sku|sales|...|label:A5>`
and `-debugSimilar image|title` (opens the eBay sheet on the item that -debugOpen shows)
for simulator checks. The website
and the API share the logic for changes (`item_action`, `edit_changes`, `count_tote`, `ship`, `change_user`,
`attention`, `data_checks` in `web/__init__.py`); put new logic there, not in a route, so they can't drift.
App batches (`batches.source = 'app'`, `ebay/capture.py`) hold items shot one by one with a typed note instead
of the whiteboard. A batch can also have a tote note (`batches.note`, set in the app) that the drafter
reads for every item in it; the item's own note wins. Create drafts (`ebay/jobs.py`) is the one thing that spends Claude money: it runs only when a
lister or admin starts it, at most 300 items a job. Tests fake the drafter (`JOBS_INLINE` runs jobs inline).

Thumbnails (`ebay/images.py`, macro `thumb` in `_macros.html`, `/items/<sku>/thumb`): a draft's first photo made small,
else the listing's picture on eBay (`items.image_url`; NULL = not looked up, "" = eBay has none). `cli.py pictures` fills
them all (reads only); each order sync fills up to 50 new ones. The camera and magnifier icons next to an item open
"like this on eBay" (`ebay/similar.py`): live listings by photo or title, price + shipping, plus a link to eBay's sold
listings for the same words (eBay's own image-search pages can't be linked to: their address only works in the browser
that uploaded the photo).

Order sync (`orders.sync`, the "Get new orders from eBay" button) only reads orders: a new sale lowers the
item's `quantity` (units still listed) and at 0 the item becomes BOUGHT. eBay calls an order shipped as soon as a label
is bought, so that makes the item LABEL_PRINTED (not SENT_TO_POST_OFFICE) and records the tracking number in `shipments`;
`ebay/tracking.py` (USPS keys in the Keychain: usps-client-id, usps-client-secret) then moves it to SENT_TO_POST_OFFICE
at the first carrier scan and DELIVERED on delivery. The pick list keeps labelled items until they're gone. After it, `orders.sync_ended` reads eBay's Unsold list
and marks ENDED the LISTED items whose listing ended unsold (positive evidence only; a relist under the same SKU
is left alone). Items merely missing from the live list are left for a person on the listing check (Checks page,
`trading.active_listings` + `trading.compare`). Every sync and listing check logs an event, which is where "last checked" comes from.

## Unattended work (owner away, 2026-11-10)

Improve the website. Focus: inventory management, a better UI, sorting and filtering. Ideas, roughly in order:

1. Sortable columns on the items, tote and totes tables (click a header), with the sort kept in the URL.
2. Items page: filter by tote, status and price range together; show age (days listed) and last change.
3. Bulk actions on items and tote pages: select rows, then move to a tote, mark missing, or set status.
4. A "needs attention" home page: items in UN, missing items, cancelled and not relisted, stale listings
   (listed 90+ days), totes never checked.
5. Tote labels: a printable page per tote (big code and a QR code linking to its page; the QR as inline SVG,
   no external service).
6. Phone polish: tables that read well at phone width, bigger tap targets, sticky header.
7. Item page: edit title, price and notes for items in the database (not on eBay), with history.
8. Price changes on eBay are out of scope while read-only is on: record suggestions only.

Work on the branch `auto/improvements`, commit each finished improvement separately with a clear
message, run the test before each commit, and don't push. The owner reviews and merges.
