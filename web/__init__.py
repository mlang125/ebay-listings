"""The web app: review and publish drafts, look up items and totes, print the pick list.

Server-rendered Flask pages over the same code the CLI uses, all reading and writing the
database. Every change is recorded under the signed-in person. Run it with `cli.py serve`.
"""

import csv
import datetime
import functools
import hashlib
import io
import json
import os
import re
import secrets
import shutil

import segno
from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, send_from_directory, session, url_for
from markupsafe import Markup
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from ebay import api as ebay_api, comps, config, db, drafter, drafts, images, jobs, listings, orders, sales, similar, trading, tracking

BATCH_RE = re.compile(r"^[\w.-]+$")

# Inventory API condition values offered in the editor. Which ones a category accepts varies;
# eBay rejects a bad one at publish time with a clear error.
CONDITIONS = [
    ("NEW", "New"),
    ("NEW_OTHER", "New other / open box"),
    ("NEW_WITH_DEFECTS", "New with defects"),
    ("LIKE_NEW", "Like new"),
    ("CERTIFIED_REFURBISHED", "Certified refurbished"),
    ("SELLER_REFURBISHED", "Seller refurbished"),
    ("USED_EXCELLENT", "Used / pre-owned"),
    ("USED_VERY_GOOD", "Used: very good"),
    ("USED_GOOD", "Used: good"),
    ("USED_ACCEPTABLE", "Used: acceptable"),
    ("FOR_PARTS_OR_NOT_WORKING", "For parts or not working"),
]

TITLE_MAX = 80
UPLOAD_TYPES = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".zip")
MAX_FAILED_SIGN_INS = 10  # per name, within LOCKOUT_MINUTES, since the last good sign-in
LOCKOUT_MINUTES = 15
PAGE_SIZE = 200  # rows per page on the items list
STUCK_DAYS = 3  # a label or a packed box this old should have gone to the post office


def create_app(db_path=None, batches_dir=None, inbox_dir=None):
    app = Flask(__name__)
    app.config.update(
        DB_PATH=db_path or config.DB_PATH,
        BATCHES_DIR=batches_dir or os.path.join(config.ROOT, "batches"),
        INBOX_DIR=inbox_dir or os.path.join(config.ROOT, "inbox"),
        MAX_CONTENT_LENGTH=3 * 1024 ** 3,  # a whole tote's photos in one upload
        SECRET_KEY=_secret_key(os.path.dirname(db_path or config.DB_PATH)),
        PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
        SESSION_COOKIE_SAMESITE="Lax",
        # On the server (BEHIND_PROXY=1 in .env) the site is only reached over HTTPS, through a proxy on the
        # same machine: cookies are never sent over plain HTTP, and the visitor's address comes from the proxy.
        SESSION_COOKIE_SECURE=config.BEHIND_PROXY,
    )
    if config.BEHIND_PROXY:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    _routes(app)
    app.register_blueprint(api.blueprint)
    return app


def _secret_key(data_dir):
    """Random key for signing session cookies, made once and kept in data/ (which git ignores)."""
    path = os.path.join(data_dir, "web_secret_key")
    if not os.path.exists(path):
        os.makedirs(data_dir, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


# --- drafts ------------------------------------------------------------------


def _load_batch(batch):
    loaded = drafts.load(g.conn, batch)
    if loaded is None:
        abort(404)
    return loaded


def _draft(batch_drafts, sku):
    for item in batch_drafts["items"]:
        if item["sku"] == sku:
            return item
    abort(404)


def draft_state(item, retry=False):
    if item.get("published", {}).get(config.ENV):
        return "published"
    if item.get("skip"):
        return "skipped"
    if problems(item, retry):
        return "needs work"
    return "ready"


def problems(item, retry=False):
    """Reasons a draft can't be published yet. Open questions aren't among them: they're advice, which a
    person answers or skips (eBay would refuse a listing for these, never for an open question).
    eBay's last refusal counts until the draft is edited, so a batch publish doesn't send it again
    unchanged; `retry` (publishing this one draft from its own page) leaves it out and tries anyway."""
    found = []
    refused = item.get("publish_error")
    if refused and not retry:
        found.append("eBay refused it: %s" % refused["message"])
    if item.get("captured") and not (item.get("drafted_by") or item.get("title")):
        found.insert(0, "Not drafted yet (shot in the app; Create drafts there)")
    if not item.get("title"):
        found.append("No title")
    elif len(item["title"]) > TITLE_MAX:
        found.append("Title is %d characters (max %d)" % (len(item["title"]), TITLE_MAX))
    if not item.get("price") or item["price"] <= 0:
        found.append("No price")
    if not item.get("photos"):
        found.append("No photos")
    if not item.get("category_id"):
        found.append("No category")
    missing = drafter.missing_required(item)
    if missing:
        found.append("eBay requires these item specifics: %s" % ", ".join(missing))
    return found


def settled_questions(item):
    """Questions already answered or skipped on this draft: never to be asked again."""
    return [a["question"] for a in item.get("answers") or []] + [s["question"] for s in item.get("skipped_questions") or []]


def skip_questions(conn, item, questions, actor, user, version=None):
    """Close open questions without answering them (no Claude call, nothing changes in the listing). They're
    remembered, so neither drafting again nor Apply answers asks them again. An "eBay requires: ..." question
    from an older draft becomes the required item specifics it names, which still have to be filled in.
    Raises ValueError or drafts.Conflict. Returns how many closed."""
    if item.get("published", {}).get(config.ENV):
        raise ValueError("Already published; change it on eBay instead.")
    open_now = item.get("needs_check") or []
    chosen = [q for q in open_now if q in set(questions)]
    if not chosen:
        raise ValueError("Those questions aren't open any more; reload the draft.")
    at = db.now()
    for q in chosen:
        if q.startswith("eBay requires: "):
            item["required_aspects"] = list(dict.fromkeys((item.get("required_aspects") or []) + [
                a.strip() for a in q[len("eBay requires: "):].split(",") if a.strip()]))
    item["needs_check"] = [q for q in open_now if q not in chosen]
    item["skipped_questions"] = (item.get("skipped_questions") or []) + [
        {"question": q, "user": user, "at": at} for q in chosen]
    with conn:
        drafts.save(conn, item, actor, user, changed=["needs_check"], version=version)
    return len(chosen)


def _aspects_text(aspects):
    return "\n".join("%s: %s" % (k, " | ".join(v)) for k, v in aspects.items())


def _parse_aspects(text):
    aspects = {}
    for line in text.splitlines():
        if ":" in line:
            name, values = line.split(":", 1)
            values = [v.strip() for v in values.split("|") if v.strip()]
            if name.strip() and values:
                aspects[name.strip()] = values
    return aspects


QUANTITY_MAX = 999


def draft_quantity(value):
    """How many identical units to list, from a form or JSON value: a whole number from 1 to QUANTITY_MAX.
    Blank means 1. Raises ValueError in plain English."""
    text = "" if value is None else str(value).strip()
    if not text:
        return 1
    try:
        n = int(text)
    except ValueError:
        raise ValueError("Quantity must be a whole number (how many identical ones you have).")
    if not 1 <= n <= QUANTITY_MAX:
        raise ValueError("Quantity must be from 1 to %d." % QUANTITY_MAX)
    return n


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def edit_changes(fields):
    """Validated changes to our records from a form or JSON body, for db.edit_item. Only the fields
    present are changed; an empty cost or price means unknown. Raises ValueError with a message."""
    changes = {}
    for key in ("notes", "cost_note"):
        if key in fields:
            changes[key] = str(fields.get(key) or "").strip() or None
    for key in ("cost", "price"):
        if key in fields:
            raw = fields.get(key)
            text = "" if raw is None else str(raw).strip().lstrip("$")
            value = _float(text)
            if text and value is None:
                raise ValueError("%s must be a number." % key.capitalize())
            changes[key] = round(value, 2) if value is not None else None
    if "title" in fields:
        changes["title"] = str(fields.get("title") or "").strip()
        if not changes["title"] or len(changes["title"]) > TITLE_MAX:
            raise ValueError("The title must be 1 to %d characters." % TITLE_MAX)
    return changes


def item_action(conn, skus, action, args, actor, user):
    """One action on every SKU: move (args tote), missing, found, status (args status, note) or drop
    (args percent: record a lower price suggestion). Used by the website and the API. Raises ValueError
    before or during the changes, so the caller's transaction leaves nothing half done. Returns what happened."""
    if not skus:
        raise ValueError("Pick at least one item")
    unknown = [s for s in skus if not conn.execute("SELECT 1 FROM items WHERE sku = ?", (s,)).fetchone()]
    if unknown:
        raise ValueError("Unknown SKU: %s" % ", ".join(unknown))
    n, many = len(skus), "items" if len(skus) > 1 else "item"
    if action == "move":
        code = db.check_code(args.get("tote"))
        for sku in skus:
            db.move(conn, sku, code, actor, user)
        return "Moved %d %s to %s." % (n, many, code)
    if action in ("missing", "found"):
        for sku in skus:
            db.set_missing(conn, sku, action == "missing", actor, user, note=(args.get("note") or "").strip() or None)
        return "Marked %d %s %s." % (n, many, action)
    if action == "status":
        status = args.get("status", "")
        if status not in db.STATUSES:
            raise ValueError("Pick a status")
        note = (args.get("note") or "").strip() or None
        data = {"note": note, "manual": True, **({"bulk": n} if n > 1 else {})}
        for sku in skus:
            db.set_status(conn, sku, status, actor, user, data=data)
        return "Set %d %s to %s." % (n, many, status)
    if action == "drop":
        percent = _float(args.get("percent"))
        if percent is None or not 0 < percent < 90:
            raise ValueError("Enter a price drop between 1 and 89 percent")
        rows = conn.execute("SELECT sku, status, price FROM items WHERE sku IN (%s)" % ",".join("?" * n), skus).fetchall()
        not_listed = [r["sku"] for r in rows if r["status"] != "LISTED" or not r["price"]]
        if not_listed:
            raise ValueError("Only listed items with a price can get a price suggestion: %s" % ", ".join(not_listed))
        for r in rows:
            db.suggest_price(conn, r["sku"], db.price_drop(r["price"], percent), actor, user, note="%g%% drop" % percent)
        return ("Suggested a %g%% lower price for %d %s. Change them on eBay, then press Applied on each."
                % (percent, n, many))
    raise ValueError("Pick an action")


def count_tote(conn, code, here, extra, actor, user):
    """Record going through a tote: items on hand that aren't in `here` become missing, ticked ones are
    found, `extra` SKUs (seen there but recorded elsewhere) move in, and the tote is marked checked.
    Raises ValueError, before changing anything, for an unknown SKU. Returns counts and a message."""
    here, extra = set(here), list(dict.fromkeys(extra))
    unknown = [s for s in extra if not conn.execute("SELECT 1 FROM items WHERE sku = ?", (s,)).fetchone()]
    if unknown:
        raise ValueError("Unknown SKU: %s" % ", ".join(unknown))
    listed = db.on_hand(conn, code)
    was_missing = {r[0] for r in conn.execute(
        "SELECT sku FROM items WHERE missing_since IS NOT NULL AND sku IN (%s)" % ",".join("?" * len(listed)),
        listed)} if listed else set()
    for sku in listed:
        db.set_missing(conn, sku, sku not in here, actor, user, note="tote count")
    moved = [s for s in extra if s not in listed]
    for sku in moved:
        db.move(conn, sku, code, actor, user)
        db.set_missing(conn, sku, False, actor, user, note="tote count")
    db.mark_checked(conn, code, actor, user)
    missing = [s for s in listed if s not in here]
    new_missing = [s for s in missing if s not in was_missing]
    found = [s for s in listed if s in here and s in was_missing]
    parts = ["%d here" % (len(listed) - len(missing))]
    if missing:
        parts.append("%d missing%s" % (len(missing), " (%d new)" % len(new_missing) if len(new_missing) < len(missing) else ""))
    if found:
        parts.append("%d found again" % len(found))
    if moved:
        parts.append("%d moved in" % len(moved))
    return {"here": len(listed) - len(missing), "missing": missing, "new_missing": new_missing, "found": found,
            "moved_in": moved, "message": "%s counted: %s." % (code, ", ".join(parts))}


SHIP_STEPS = ("BOUGHT", "LABEL_PRINTED", "PACKAGED", "SENT_TO_POST_OFFICE")


def ship(conn, skus, step, actor, user, box=None):
    """Move sold items to a shipping step. Only items still waiting to ship change (and not ones
    already at that step). Returns (changed, skipped)."""
    if step not in SHIP_STEPS:
        raise ValueError("Pick a shipping step")
    waiting = {r["sku"]: r["status"] for r in orders.pick_list(conn)}
    changed = [s for s in dict.fromkeys(skus) if s in waiting and waiting[s] != step]
    for sku in changed:
        db.set_status(conn, sku, step, actor, user, data={"package": box} if box else None)
    return changed, [s for s in dict.fromkeys(skus) if s not in changed]


def _apply_form(item, form):
    """Copy the editor's fields into the draft. Returns the names of fields that changed. Raises ValueError
    for a bad quantity before changing anything."""
    quantity = draft_quantity(form["quantity"]) if "quantity" in form else None
    new = {
        "title": form["title"].strip(),
        "price": _float(form["price"]),
        "condition": form["condition"],
        "condition_description": form["condition_description"].strip(),
        "category_id": form["category_id"].strip(),
        "description": form["description"].replace("\r\n", "\n").strip(),
        "aspects": _parse_aspects(form["aspects"]),
        "needs_check": [l.strip() for l in form["needs_check"].splitlines() if l.strip()],
        "comp_query": form["comp_query"].strip(),
        "package": {
            k: _float(form[k]) if _float(form[k]) is not None else item.get("package", {}).get(k)
            for k in ("weight_oz", "length_in", "width_in", "height_in")
        },
    }
    if quantity is not None and quantity != (item.get("quantity") or 1):
        new["quantity"] = quantity  # a draft without one counts as 1, so saving 1 isn't a change
    changed = []
    for key, value in new.items():
        if key == "comp_query" and not value:
            if item.pop("comp_query", None) is not None:
                changed.append(key)
            continue
        if item.get(key) != value:
            item[key] = value
            changed.append(key)
    skip = form.get("skip", "").strip()
    if skip != (item.get("skip") or ""):
        if skip:
            item["skip"] = skip
        else:
            item.pop("skip", None)
        changed.append("skip")
    if "title" in changed:
        item.pop("title_trimmed_from", None)  # a person has looked at the title since it was cut
    return changed


# --- sorting ------------------------------------------------------------------


def order_by(columns, default, default_desc=False, then="i.sku"):
    """ORDER BY for ?sort=<key>&dir=asc|desc. Only keys in `columns` (key -> SQL expression,
    or a tuple of them) are accepted, so the URL can't inject SQL. Remembers the choice in g.sort."""
    key = request.args.get("sort", default)
    if key not in columns:
        key = default
    desc = request.args.get("dir", "desc" if default_desc and key == default else "asc") == "desc"
    g.sort = (key, desc)
    exprs = columns[key] if isinstance(columns[key], tuple) else (columns[key],)
    # NULLs (unknown tote, no price) go last in either direction.
    parts = ["%s IS NULL, %s %s" % (e, e, "DESC" if desc else "ASC") for e in exprs]
    return " ORDER BY " + ", ".join(parts) + (", " + then if then else "")


def sort_url(key):
    """Link for a column header: sort by `key`, flipping the direction if it's already the sort."""
    current, desc = g.get("sort", (None, False))
    args = request.args.to_dict()
    args.pop("page", None)
    args["sort"] = key
    args["dir"] = "asc" if current == key and desc else "desc" if current == key else "asc"
    return url_for(request.endpoint, **(request.view_args or {}), **args)


def sort_mark(key):
    current, desc = g.get("sort", (None, False))
    return ("▼" if desc else "▲") if current == key else ""


# --- request plumbing ----------------------------------------------------------


def _password_mark(password_hash):
    """A short fingerprint of a user's password hash, kept in their session.
    Setting a new password changes it, which signs that person out everywhere."""
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


def sign_in_failures(conn, name):
    """Wrong passwords for this name in the lockout window since its last good sign-in (website and apps)."""
    since = (datetime.datetime.now() - datetime.timedelta(minutes=LOCKOUT_MINUTES)).isoformat(timespec="seconds")
    return conn.execute(
        "SELECT COUNT(*) FROM events WHERE entity = 'user' AND entity_id = ? AND action = 'sign_in_failed' AND at >= ?"
        " AND id > COALESCE((SELECT MAX(id) FROM events WHERE entity = 'user' AND entity_id = ? AND action = 'signed_in'), 0)",
        (name, since, name)).fetchone()[0]


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def require_role(*roles):
    """Stop with 403 unless the signed-in person has one of these roles."""
    if g.user is None or g.user["role"] not in roles:
        abort(403, "Only %s can do that." % " or ".join(r + "s" for r in roles))


def change_user(conn, form, me, actor):
    """An admin's change to the people list, from a form or JSON body: action add (name, role, password),
    password (name, password), disable, enable or role (name, role). Logged. Returns (what happened,
    the new password hash when `me` changed their own password, else None). Raises ValueError."""
    action, name = form.get("action"), str(form.get("name") or "").strip().lower()
    password, role = str(form.get("password") or ""), form.get("role")
    own_hash = None
    if action == "add":
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{1,30}", name):
            raise ValueError("Names are 2-31 letters or digits, starting with a letter.")
        if role not in db.ROLES:
            raise ValueError("Pick a role.")
        if conn.execute("SELECT 1 FROM users WHERE name = ?", (name,)).fetchone():
            raise ValueError("There's already a %s." % name)
        if len(password) < 8:
            raise ValueError("Passwords need at least 8 characters.")
        conn.execute("INSERT INTO users (name, role, created_at, password_hash) VALUES (?, ?, ?, ?)",
                     (name, role, db.now(), generate_password_hash(password)))
        done = "Added %s (%s)." % (name, role)
    else:
        target = conn.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        if target is None:
            raise ValueError("No user %s." % name)
        if action == "password":
            if len(password) < 8:
                raise ValueError("Passwords need at least 8 characters.")
            new_hash = generate_password_hash(password)
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, target["id"]))
            own_hash = new_hash if target["id"] == me["id"] else None
            done = "New password set for %s. They're signed out everywhere else." % name
        elif action in ("disable", "enable"):
            if target["id"] == me["id"]:
                raise ValueError("You can't turn off your own account.")
            conn.execute("UPDATE users SET active = ? WHERE id = ?", (action == "enable", target["id"]))
            done = "%s is %s." % (name, "back on" if action == "enable" else "turned off and can't sign in")
        elif action == "role" and role in db.ROLES:
            if target["id"] == me["id"] and role != "admin":
                raise ValueError("You can't take away your own admin role.")
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, target["id"]))
            done = "%s is now a %s." % (name, role)
        else:
            raise ValueError("Pick an action.")
    db.log_event(conn, "user", name, "user_" + action, actor, me["id"],
                 data={"role": role} if action in ("add", "role") else None)
    return done, own_hash


USERS_SQL = ("SELECT u.*, (SELECT MAX(at) FROM events WHERE entity = 'user' AND entity_id = u.name"
             " AND action = 'signed_in') AS last_in, (SELECT COUNT(*) FROM events WHERE user_id = u.id) AS changes"
             " FROM users u ORDER BY u.active DESC, u.name")


def activity_rows(conn, who="", action="", q="", limit=100, offset=0):
    """Events newest first, optionally by person (name, or "(none)" for unattended), action and SKU or code."""
    sql = "SELECT e.*, u.name AS user FROM events e LEFT JOIN users u ON u.id = e.user_id WHERE 1 = 1"
    params = []
    if who == "(none)":
        sql += " AND e.user_id IS NULL"
    elif who:
        sql += " AND u.name = ?"
        params.append(who)
    if action:
        sql += " AND e.action = ?"
        params.append(action)
    if q:
        sql += " AND e.entity_id = ?"
        params.append(q)
    return conn.execute(sql + " ORDER BY e.id DESC LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()


# The home page's "needs attention" list: (key, what, SQL count, the list to open as (endpoint, filters)).
ON_HAND = "i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')"
ATTENTION = [
    ("unbinned", "in UN, waiting for a tote",
     "SELECT COUNT(*) FROM items i JOIN locations l ON l.id = i.location_id WHERE l.code = 'UN' AND " + ON_HAND,
     ("items", {"tote": "UN", "status": "ON_HAND"})),
    ("stuck", "labelled or packed %d+ days ago and not shipped yet" % STUCK_DAYS,
     "SELECT COUNT(*) FROM items i WHERE i.status IN ('LABEL_PRINTED', 'PACKAGED')"
     " AND (SELECT replace(e.at, 'T', ' ') FROM events e WHERE e.entity = 'item' AND e.entity_id = i.sku"
     "      AND e.action = 'status' ORDER BY e.id DESC LIMIT 1)"
     " < datetime('now', 'localtime', '-%d days')" % STUCK_DAYS,
     ("picklist", {})),
    ("missing", "marked missing", "SELECT COUNT(*) FROM items i WHERE i.missing_since IS NOT NULL AND " + ON_HAND,
     ("items", {"status": "MISSING"})),
    ("not_relisted", "cancelled or returned and not relisted",
     "SELECT COUNT(*) FROM items WHERE status IN (%s) AND relisted_as IS NULL" % ",".join("'%s'" % st for st in db.RELISTABLE),
     ("relists", {})),
    ("stale", "listed 90+ days (consider a price drop)",
     "SELECT COUNT(*) FROM items i WHERE i.status = 'LISTED' AND {DAYS_LISTED} >= 90",
     ("items", {"status": "LISTED", "min_days": 90, "sort": "days", "dir": "desc"})),
    ("suggested", "price suggestions to change on eBay",
     "SELECT COUNT(*) FROM items i WHERE i.status = 'LISTED' AND {LATEST_SUGGESTION} IS NOT NULL",
     ("items", {"status": "SUGGESTED"})),
    ("no_tote", "on hand with no known tote", "SELECT COUNT(*) FROM items i WHERE i.location_id IS NULL AND " + ON_HAND,
     ("items", {"tote": "?", "status": "ON_HAND"})),
    ("unchecked_totes", "totes never checked",
     "SELECT COUNT(DISTINCT l.id) FROM locations l JOIN items i ON i.location_id = l.id"
     " WHERE l.kind = 'tote' AND l.checked_at IS NULL AND " + ON_HAND,
     ("totes", {"unchecked": 1})),
]


BACKUP_STALE_HOURS = 3  # backups run hourly (deploy/backup.sh); this long without a good one is a problem


def backup_status(db_path=None):
    """The last backup run on the server ({"at", "result", "what", "problem"}), or None where there are no
    backups (the Mac). `problem` says what's wrong in plain words, or is None."""
    path = os.path.join(os.path.dirname(db_path or config.DB_PATH), "backup_status.json")
    try:
        with open(path) as f:
            status = json.load(f)
    except (OSError, ValueError):
        return None
    status["problem"] = None
    if status.get("result") != "ok":
        status["problem"] = "The last backup failed (%s)." % status.get("what", "backup")
    else:
        try:
            age = datetime.datetime.now() - datetime.datetime.fromisoformat(status["at"])
            if age > datetime.timedelta(hours=BACKUP_STALE_HOURS):
                status["problem"] = "No backup for %d hours." % (age.total_seconds() // 3600)
        except (KeyError, ValueError):
            status["problem"] = "The backup status can't be read."
    return status


def attention(conn, db_path=None):
    """Things someone should look at: [(key, count, what, (endpoint, filters))], zero counts left out."""
    found = []
    backup = backup_status(db_path)
    if backup and backup["problem"]:
        found.append(("backup", 1, backup["problem"] + " (see Checks)", ("checks", {})))
    for key, what, sql, target in ATTENTION:
        n = conn.execute(sql.replace("{DAYS_LISTED}", DAYS_LISTED).replace("{LATEST_SUGGESTION}", db.LATEST_SUGGESTION)).fetchone()[0]
        found.append((key, n, what, target))
    problems = sum(len(rows) for _, _, rows in data_checks(conn, limit=1))
    found.append(("record_problems", problems, "kind%s of record problem (see Checks)" % ("" if problems == 1 else "s"),
                  ("checks", {})))
    return [f for f in found if f[1]]


# Record problems worth fixing by hand: (what, why it matters, SQL giving sku, title, detail).
DATA_CHECKS = [
    ("Listed with no price", "The sales numbers and price drops need it.",
     "SELECT sku, title, NULL FROM items WHERE status = 'LISTED' AND (price IS NULL OR price <= 0)"),
    ("No title", "Nobody can find it by searching.",
     "SELECT sku, title, status FROM items WHERE status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')"
     " AND (title IS NULL OR TRIM(title) = '')"),
    ("Title over 80 characters", "eBay cuts titles at 80.",
     "SELECT sku, title, LENGTH(title) || ' characters' FROM items WHERE status IN ('PENDING', 'LISTED') AND LENGTH(title) > 80"),
    ("Listed with no eBay listing ID", "It can't be matched to orders, so a sale won't update it.",
     "SELECT i.sku, i.title, NULL FROM items i WHERE i.status = 'LISTED'"
     " AND NOT EXISTS (SELECT 1 FROM listings l WHERE l.sku = i.sku)"),
    ("Same title listed more than once", "Fine for two of the same thing; otherwise it may be listed twice.",
     "SELECT i.sku, i.title, l.code FROM items i LEFT JOIN locations l ON l.id = i.location_id WHERE i.status = 'LISTED'"
     " AND LOWER(TRIM(i.title)) IN (SELECT LOWER(TRIM(title)) FROM items WHERE status = 'LISTED'"
     " GROUP BY LOWER(TRIM(title)) HAVING COUNT(*) > 1) ORDER BY LOWER(TRIM(i.title)), i.sku"),
    ("Sold with no order", "Sales numbers miss it. Usually an order sync fixes it.",
     "SELECT i.sku, i.title, i.status FROM items i"
     " WHERE i.status IN ('BOUGHT', 'LABEL_PRINTED', 'PACKAGED', 'SENT_TO_POST_OFFICE', 'DELIVERED')"
     " AND NOT EXISTS (SELECT 1 FROM order_lines o WHERE o.sku = i.sku)"),
    ("Cost at or above the price", "It loses money if it sells at this price.",
     "SELECT sku, title, printf('cost $%.2f, price $%.2f', cost, price) FROM items"
     " WHERE status IN ('PENDING', 'LISTED') AND cost IS NOT NULL AND price IS NOT NULL AND cost >= price"),
    ("Shipped but still marked missing", "Missing only matters for items on hand.",
     "SELECT sku, title, status FROM items WHERE status IN ('SENT_TO_POST_OFFICE', 'DELIVERED') AND missing_since IS NOT NULL"),
]

RESOLVE_COST = 0.05  # about what one "Apply answers" costs with Opus (text only, no photos)


def answer_questions(conn, item, answers, actor, user, version=None):
    """Apply a person's answers to a draft's open questions with one small Claude request: it rewrites
    the title, condition, condition notes, description and item specifics to match, the answered
    questions close, and the answers are kept on the draft (`answers`) as its record. `answers` is
    [(question, answer)] with questions from needs_check; blank answers are left out. Raises
    ValueError (plain English) or drafts.Conflict. Returns (changed field names, Claude's summary)."""
    if item.get("published", {}).get(config.ENV):
        raise ValueError("Already published; change it on eBay instead.")
    open_now = item.get("needs_check") or []
    answers = [(q.strip(), " ".join(a.split())) for q, a in answers if a and a.strip()]
    if not answers:
        raise ValueError("Type an answer to at least one question.")
    if any(q not in open_now for q, _ in answers):
        raise ValueError("The questions changed since you loaded the page; reload and answer again.")
    model = (item.get("drafted_by") or {}).get("model") or drafter.MODELS["opus"]
    try:
        out, run = drafter.resolve(drafter.client(), model, item, answers, settled=settled_questions(item))
    except (RuntimeError, SystemExit) as e:
        raise ValueError("Claude couldn't apply the answers: %s" % e)
    before = {k: item.get(k) for k in drafter.RESOLVED_FIELDS + ("needs_check",)}
    for key in drafter.RESOLVED_FIELDS:
        if out[key] or key == "aspects":
            item[key] = out[key]
    if item.get("condition") not in dict(CONDITIONS):
        item["condition"] = before["condition"]
    drafter.fit_title(item)
    answered = {q for q, _ in answers}
    still = [q for q in open_now if q not in answered]
    # Claude may raise a follow-up, but never one already answered, skipped or open, and never past the cap.
    follow = drafter.clean_questions(out["still_open"], settled=settled_questions(item) + list(answered) + still)
    item["needs_check"] = still + follow[:max(0, drafter.MAX_QUESTIONS - len(still))]
    at = db.now()
    item["answers"] = (item.get("answers") or []) + [
        {"question": q, "answer": a, "user": user, "at": at} for q, a in answers]
    item["resolved_by"] = (item.get("resolved_by") or []) + [dict(run, at=at, summary=out["summary"])]
    changed = [k for k, v in before.items() if item.get(k) != v] + ["answers"]
    with conn:
        drafts.save(conn, item, actor, user, changed=changed, version=version)
    return changed, out["summary"]


SCRAPPABLE = ("PENDING", "SKIPPED")  # never listed


def _keep_reason(conn, r):
    """Why an item can't be scrapped (published, sold, past PENDING/SKIPPED, a relist target), or None."""
    if conn.execute("SELECT 1 FROM listings WHERE sku = ?", (r["sku"],)).fetchone():
        return "it was published on eBay"
    if r["status"] not in SCRAPPABLE:
        return "it's %s" % r["status"].replace("_", " ").lower()
    if conn.execute("SELECT 1 FROM order_lines WHERE sku = ?", (r["sku"],)).fetchone():
        return "it has sales"
    if conn.execute("SELECT 1 FROM items WHERE relisted_as = ?", (r["sku"],)).fetchone():
        return "it's the relist of another item"
    return None


def _plan(conn, rows, batches):
    """Split items into those that go and those that stay [(row, why)]; keep the batches that end up empty."""
    items, kept = [], []
    for r in rows:
        why = _keep_reason(conn, r)
        (kept.append((r, why)) if why else items.append(r))
    going = {r["sku"] for r in items}
    emptied = []
    for b in batches:
        left = {r[0] for r in conn.execute("SELECT sku FROM items WHERE batch_id = ? UNION SELECT sku FROM drafts"
                                           " WHERE batch_id = ?", (b["id"], b["id"]))}
        if left <= going:
            emptied.append(b)
    return {"items": items, "kept": kept, "batches": emptied}


def scrap_plan(conn, code):
    """What scrapping a tote would do: `items` (never listed, so they go), `kept` [(row, why)] (they
    stay: published, sold, or another item points at them) and `batches` (its photo batches that end
    up empty, so they go too). Changes nothing."""
    rows = conn.execute(
        "SELECT i.sku, i.title, i.status, i.batch_id FROM items i JOIN locations l ON l.id = i.location_id"
        " WHERE l.code = ? ORDER BY i.sku", (code,)).fetchall()
    batches = conn.execute("SELECT b.* FROM batches b JOIN locations l ON l.id = b.location_id WHERE l.code = ?"
                           " ORDER BY b.id", (code,)).fetchall()
    return _plan(conn, rows, batches)


def batch_scrap_plan(conn, batch_id):
    """What deleting one batch (a shoot of a tote) would do: the same shape as scrap_plan."""
    batch = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if batch is None:
        raise LookupError("No batch %s." % batch_id)
    rows = conn.execute(
        "SELECT sku, title, status, batch_id FROM items WHERE batch_id = ? OR sku IN"
        " (SELECT sku FROM drafts WHERE batch_id = ?) ORDER BY sku", (batch_id, batch_id)).fetchall()
    return dict(_plan(conn, rows, [batch]), batch=batch)


def _carry_out(conn, plan, entity, entity_id, actor, user, batches_dir, inbox_dir):
    """Delete the plan's items (with drafts and photos) and emptied batches, and record it in one event.
    Item histories stay in events, so their SKUs are never handed out again (db.next_sku)."""
    busy = {s for j in jobs._live(conn) for s in j["params"]["skus"]} & {r["sku"] for r in plan["items"]}
    if busy:
        raise ValueError("Claude is drafting %s right now; delete it when that's finished." % ", ".join(sorted(busy)))
    if not plan["items"] and not plan["batches"]:
        raise ValueError("Nothing here can be deleted: " + "; ".join("%s: %s" % (r["sku"], why) for r, why in plan["kept"])
                         if plan["kept"] else "Nothing here to delete.")
    files = []
    with conn:
        for r in plan["items"]:
            row = conn.execute("SELECT d.data, b.name FROM drafts d JOIN batches b ON b.id = d.batch_id WHERE d.sku = ?",
                               (r["sku"],)).fetchone()
            if row:
                files += [os.path.join(batches_dir, row["name"], "photos", p) for p in json.loads(row["data"]).get("photos", [])]
            conn.execute("DELETE FROM drafts WHERE sku = ?", (r["sku"],))
            conn.execute("DELETE FROM items WHERE sku = ?", (r["sku"],))
        for b in plan["batches"]:
            conn.execute("DELETE FROM drafts WHERE batch_id = ?", (b["id"],))
            conn.execute("DELETE FROM batches WHERE id = ?", (b["id"],))
        db.log_event(conn, entity, entity_id, "scrapped", actor, user, data={
            "skus": [r["sku"] for r in plan["items"]], "batches": [b["name"] for b in plan["batches"]],
            "kept": [r["sku"] for r, _ in plan["kept"]]})
    # Files go only once the records are gone, so a failure above leaves everything as it was.
    for path in files:
        if os.path.isfile(path):
            os.remove(path)
    for b in plan["batches"]:
        for base in (batches_dir, inbox_dir):
            folder = os.path.join(base, b["name"])
            if b["name"] and os.path.dirname(os.path.abspath(folder)) == os.path.abspath(base) and os.path.isdir(folder):
                shutil.rmtree(folder)
    return plan


def scrap_tote(conn, code, actor, user, batches_dir, inbox_dir):
    """Empty a tote of test or mistaken items: every item in it that was never listed is deleted with
    its draft and photos, and its photo batches that end up empty go too. Published items stay. The
    tote's code stays (empty, ready to reuse), and one event on the tote records who scrapped what."""
    plan = scrap_plan(conn, code)
    if not plan["items"] and not plan["batches"]:
        raise ValueError("Nothing in %s can be scrapped." % code)
    return _carry_out(conn, plan, "location", code, actor, user, batches_dir, inbox_dir)


def scrap_batch(conn, batch_id, actor, user, batches_dir, inbox_dir):
    """Delete one batch (a tote's shoot, still being shot or drafted): its never-listed items with their
    drafts and photos, and the batch itself once nothing is left in it. Published items stay. The tote
    code isn't touched."""
    plan = batch_scrap_plan(conn, batch_id)
    return _carry_out(conn, plan, "batch", plan["batch"]["name"], actor, user, batches_dir, inbox_dir)


def scrap_item(conn, sku, actor, user, batches_dir, inbox_dir):
    """Delete one never-listed item with its draft and photos (a mistake or a test). Its batch stays."""
    row = conn.execute("SELECT sku, title, status, batch_id FROM items WHERE sku = ?", (sku,)).fetchone()
    if row is None:
        raise LookupError("No item %s." % sku)
    why = _keep_reason(conn, row)
    if why:
        raise ValueError("%s can't be deleted: %s." % (sku, why))
    return _carry_out(conn, {"items": [row], "kept": [], "batches": []}, "item", sku, actor, user, batches_dir, inbox_dir)


def draft_batches(conn):
    """Every batch that has drafts, newest first, with how many items are ready, need work or are published."""
    out = []
    for name in drafts.batch_names(conn):
        batch_drafts = drafts.load(conn, name)
        states = [draft_state(i) for i in batch_drafts["items"]]
        out.append({
            "name": name,
            "tote": batch_drafts["tote"],
            "total": len(states),
            "ready": states.count("ready"),
            "needs_work": states.count("needs work"),
            "published": states.count("published"),
            "skipped": states.count("skipped"),
            "open": states.count("ready") + states.count("needs work"),
        })
    return out


def label_sheets(conn, codes, base):
    """Tote labels to print: each tote's code, its page's address and that address as a QR code."""
    return [{"code": c, "url": base + url_for("tote", code=c), "qr": _qr_svg(base + url_for("tote", code=c)),
             "count": len(db.on_hand(conn, c))} for c in codes]


def sticker_sheets(conn, skus, base):
    """SKU stickers to print: (stickers, unknown SKUs). Each has the SKU, a short title and a QR code."""
    rows = {r["sku"]: r for r in conn.execute(
        "SELECT i.sku, i.title, l.code AS tote FROM items i LEFT JOIN locations l ON l.id = i.location_id"
        " WHERE i.sku IN (%s)" % ",".join("?" * len(skus)), skus)} if skus else {}
    made = [{"sku": s, "title": rows[s]["title"] or "", "tote": rows[s]["tote"],
             "qr": _qr_svg(base + url_for("item", sku=s))} for s in skus if s in rows]
    return made, [s for s in skus if s not in rows]


def relist_candidates(conn):
    """(suggested [(old, new)] pairs, titles by SKU, other unlinked cancelled/returned/ended items)."""
    pairs = db.suggest_relists(conn)
    suggested = {old for old, _ in pairs}
    titles = dict(conn.execute("SELECT sku, title FROM items WHERE sku IN (%s)" % ",".join("?" * len(pairs) * 2),
                               [x for p in pairs for x in p]).fetchall()) if pairs else {}
    rows = [r for r in conn.execute(
        ITEMS_SQL + " WHERE i.status IN (?, ?, ?) AND i.relisted_as IS NULL ORDER BY l.code IS NULL, l.code, i.sku",
        db.RELISTABLE) if r["sku"] not in suggested]
    return pairs, titles, rows


def sync_ebay(conn, user):
    """"Get new orders": the order sync, then items whose listing ended unsold on eBay become ENDED, then
    USPS tracking (when its keys are set) moves shipped items to sent or delivered. Reads only. If a later
    step fails the earlier ones still count; its error comes back as ended_error or tracking_error."""
    counts = orders.sync(conn, user=user)
    counts["ended"], counts["ended_error"] = [], None
    try:
        counts["ended"] = orders.sync_ended(conn, user)
    except (ebay_api.EbayError, SystemExit) as e:
        counts["ended_error"] = str(e)
    counts["tracking"], counts["tracking_error"] = None, None
    if tracking.configured():
        counts["tracking"] = tracking.check(conn, user)
        if counts["tracking"]["errors"]:
            counts["tracking_error"] = counts["tracking"]["errors"][0]
    try:  # thumbnails for new items (a few lookups; anything left waits for the next sync)
        images.fill(conn, user, actor="sync", limit=50, log=lambda *a: None)
    except Exception:
        pass  # a picture is never worth failing the order sync over
    return counts


def thumb_response(conn, sku, batches_dir, db_path):
    """An item's thumbnail: its draft's first photo made small, else eBay's picture (a redirect), else None.
    Browsers keep it for a day, so a page of thumbnails is only fetched once."""
    photo = images.local_photo(conn, sku, batches_dir)
    if photo:
        resp = send_file(images.local_thumb(photo, os.path.join(os.path.dirname(db_path), "thumbs")), mimetype="image/jpeg")
    else:
        row = conn.execute("SELECT image_url FROM items WHERE sku = ?", (sku,)).fetchone()
        if not row or not row["image_url"]:
            return None
        resp = redirect(images.sized(row["image_url"], 140))
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


def data_checks(conn, limit=100):
    """Each check as (what, why, rows), rows limited to `limit`."""
    return [(what, why, conn.execute(sql + ("" if "ORDER BY" in sql else " ORDER BY 1") + " LIMIT ?", (limit,)).fetchall())
            for what, why, sql in DATA_CHECKS]



def _routes(app):
    @app.before_request
    def open_db():
        g.conn = db.connect(app.config["DB_PATH"])
        g.batches_dir = app.config["BATCHES_DIR"]
        g.user = None
        if request.path.startswith("/api/"):
            return  # web/api.py signs requests in with a bearer token
        if "user_id" in session:
            g.user = g.conn.execute(
                "SELECT * FROM users WHERE id = ? AND active = 1", (session["user_id"],)
            ).fetchone()
            if g.user is not None and session.get("pw") != _password_mark(g.user["password_hash"]):
                g.user = None  # password changed since this sign-in
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        if request.method == "POST" and request.form.get("csrf") != session["csrf"]:
            abort(400, "Form expired. Go back, reload the page and try again.")

    # Errors get a plain page in the app's own look, with a way back, instead of the bare default.
    ERROR_TITLES = {400: "That didn't work", 403: "Not allowed", 404: "Not found", 405: "Not allowed",
                    413: "Too big", 500: "Something went wrong"}

    @app.errorhandler(HTTPException)
    def http_error(e):
        if request.path.startswith("/api/"):
            return api.error(e.code, e.description)
        return render_template("error.html", code=e.code, title=ERROR_TITLES.get(e.code, e.name),
                               message=e.description if e.code != 404 else None), e.code

    @app.errorhandler(500)
    def server_error(e):
        # Flask has already written the traceback to the server's terminal.
        if request.path.startswith("/api/"):
            return api.error(500, "Something went wrong on the server; the details are in its terminal.")
        return render_template("error.html", code=500, title=ERROR_TITLES[500], message=None), 500

    @app.teardown_request
    def close_db(exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    # Which nav link a page belongs to, so the nav can show where you are.
    SECTIONS = {"drafts_index": "drafts", "upload": "drafts", "batch": "drafts", "draft": "drafts",
                "items": "items", "item": "items", "item_edit": "items",
                "totes": "totes", "tote": "totes", "tote_count": "totes", "consolidate": "totes", "labels": "totes",
                "quick_move": "move", "picklist": "picklist", "pack": "picklist", "relists": "relists", "checks": "checks",
                "sales_page": "sales", "activity": "activity", "listings_check": "checks", "users": "users", "home": "home"}

    @app.context_processor
    def helpers():
        return {"csrf": session.get("csrf"), "env": config.ENV, "read_only": config.READ_ONLY, "money": _money_fmt,
                "sort_url": sort_url, "sort_mark": sort_mark, "event_details": event_details,
                "section": SECTIONS.get(request.endpoint)}

    # --- sign in ---

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            name = request.form["name"].strip().lower()[:40]
            if sign_in_failures(g.conn, name) >= MAX_FAILED_SIGN_INS:
                flash("Too many wrong passwords for %s. Wait %d minutes and try again." % (name, LOCKOUT_MINUTES), "error")
                return render_template("login.html"), 429
            row = g.conn.execute(
                "SELECT * FROM users WHERE name = ? AND active = 1", (request.form["name"].strip().lower(),)
            ).fetchone()
            if row and row["password_hash"] and check_password_hash(row["password_hash"], request.form["password"]):
                with g.conn:
                    db.log_event(g.conn, "user", row["name"], "signed_in", "web", row["id"],
                                 data={"from": request.remote_addr})
                session.clear()
                session.permanent = True
                session["user_id"] = row["id"]
                session["pw"] = _password_mark(row["password_hash"])
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home"))
            with g.conn:
                db.log_event(g.conn, "user", request.form["name"].strip().lower()[:40], "sign_in_failed", "web",
                             data={"from": request.remote_addr})
            flash("Wrong name or password.", "error")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        if g.user is not None:
            with g.conn:
                db.log_event(g.conn, "user", g.user["name"], "signed_out", "web", g.user["id"])
        session.clear()
        return redirect(url_for("login"))

    # --- home ---

    @app.route("/")
    @login_required
    def home():
        counts = dict(g.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall())
        to_ship = orders.pick_list(g.conn)
        today = datetime.date.today().isoformat()
        batches = _batch_summaries()
        return render_template(
            "home.html",
            counts=[(s, counts.get(s, 0)) for s in db.STATUSES if counts.get(s)],
            to_ship=to_ship,
            overdue=[r for r in to_ship if orders.late(r)],
            due_today=[r for r in to_ship if r["order_status"] == "unshipped" and r["ship_by"] == today],
            batches=[b for b in batches if b["open"]],
            attention=_attention(g.conn),
            today_counts=sales.today_counts(g.conn),
            last_sync=_last_sync(),
        )

    def _last_sync():
        """When orders were last fetched from eBay (any order sync writes events as actor 'sync')."""
        return g.conn.execute("SELECT MAX(at) FROM events WHERE actor = 'sync'").fetchone()[0]

    def _attention(conn):
        return [(n, what, url_for(endpoint, **args)) for _, n, what, (endpoint, args) in attention(conn, app.config["DB_PATH"])]

    @app.route("/checks")
    @login_required
    def checks():
        """Records that look wrong. Nothing here changes anything; each row links to the item to fix."""
        found = data_checks(g.conn)
        return render_template("checks.html", found=[f for f in found if f[2]], clean=[f[0] for f in found if not f[2]],
                               statuses=db.STATUSES, suggestion=db.suggest_tote(g.conn),
                               backup=backup_status(app.config["DB_PATH"]),
                               last_check=g.conn.execute("SELECT MAX(at) FROM events WHERE entity = 'listings'"
                                                         " AND action = 'checked'").fetchone()[0],
                               codes=sorted(db.totes_in_use(g.conn) | set(db.PLACES)))

    # --- drafts ---

    def _batch_summaries():
        return draft_batches(g.conn)

    @app.route("/drafts")
    @login_required
    def drafts_index():
        return render_template("drafts.html", batches=_batch_summaries(), waiting=_uploads_waiting())

    def _uploads_waiting():
        """Uploaded photo batches that don't have drafts yet."""
        drafted = set(drafts.batch_names(g.conn))
        out = []
        for b in g.conn.execute(
                "SELECT b.name, b.created_at, l.code AS tote, u.name AS who FROM batches b"
                " LEFT JOIN locations l ON l.id = b.location_id LEFT JOIN users u ON u.id = b.photographer_id"
                " WHERE b.source = 'upload' ORDER BY b.created_at DESC"):
            folder = os.path.join(app.config["INBOX_DIR"], b["name"])
            if b["name"] not in drafted and os.path.isdir(folder):
                out.append(dict(b, files=len(os.listdir(folder))))
        return out

    @app.route("/drafts/upload", methods=["GET", "POST"])
    @login_required
    def upload():
        """Photos (or a zip) of one tote, from a phone or laptop, saved to inbox/<batch>/ for drafting."""
        if request.method == "POST":
            try:
                tote = db.check_code(request.form.get("tote"))
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("upload"))
            files = [f for f in request.files.getlist("photos") if f.filename]
            bad = [f.filename for f in files if not f.filename.lower().endswith(UPLOAD_TYPES)]
            if not files or bad:
                flash("Choose photos (JPEG, PNG, HEIC) or a zip%s." % (": not %s" % ", ".join(bad[:3]) if bad else ""), "error")
                return redirect(url_for("upload"))
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
            name = "%s-%s" % (tote.lower(), stamp)
            folder = os.path.join(app.config["INBOX_DIR"], name)
            n = 1
            while os.path.exists(folder) or g.conn.execute("SELECT 1 FROM batches WHERE name = ?", (name,)).fetchone():
                n += 1
                name = "%s-%s-%d" % (tote.lower(), stamp, n)
                folder = os.path.join(app.config["INBOX_DIR"], name)
            os.makedirs(folder)
            # Numbered in upload order, which is the order the phone picked them in (dividers between items).
            for i, f in enumerate(files, 1):
                f.save(os.path.join(folder, "%03d-%s" % (i, secure_filename(f.filename) or "photo")))
            with g.conn:
                batch = db.batch_id(g.conn, name, tote, "upload")
                g.conn.execute("UPDATE batches SET photographer_id = ? WHERE id = ?", (g.user["id"], batch))
                db.log_event(g.conn, "batch", name, "uploaded", "web", g.user["id"], data={"tote": tote, "files": len(files)})
            flash("Uploaded %d files as batch %s. It's ready for drafting." % (len(files), name), "ok")
            return redirect(url_for("drafts_index"))
        return render_template("upload.html", codes=sorted(db.totes_in_use(g.conn) | set(db.PLACES)),
                               suggestion=db.suggest_tote(g.conn))

    @app.route("/drafts/<batch>")
    @login_required
    def batch(batch):
        batch_drafts = _load_batch(batch)
        rows = [dict(item=i, state=draft_state(i), problems=problems(i)) for i in batch_drafts["items"]]
        return render_template("batch.html", batch=batch, drafts=batch_drafts, rows=rows)

    @app.route("/drafts/<batch>/<sku>", methods=["GET", "POST"])
    @login_required
    def draft(batch, sku):
        batch_drafts = _load_batch(batch)
        item = _draft(batch_drafts, sku)
        published = item.get("published", {}).get(config.ENV)
        if request.method == "POST":
            if published:
                flash("Already published; change it on eBay instead.", "error")
                return redirect(request.url)
            loaded_version = request.form.get("version", type=int)
            try:
                changed = _apply_form(item, request.form)
            except ValueError as e:
                flash(str(e), "error")
                return render_template("draft.html", **_draft_context(batch, batch_drafts, item))
            if item["price"] is None:
                flash("Price must be a number.", "error")
                return render_template("draft.html", **_draft_context(batch, batch_drafts, item))
            if changed:
                try:
                    with g.conn:
                        drafts.save(g.conn, item, "web", g.user["id"], changed=changed, version=loaded_version)
                except drafts.Conflict:
                    who = g.conn.execute(
                        "SELECT u.name, d.updated_at FROM drafts d LEFT JOIN users u ON u.id = d.updated_by WHERE d.sku = ?",
                        (sku,)).fetchone()
                    flash("%s saved this draft at %s while you were editing it, so your changes weren't saved. "
                          "Your version is below: Save again to replace theirs, or reload to see theirs."
                          % (who["name"] or "Someone", who["updated_at"][11:16]), "error")
                    item["_version"] = drafts.get(g.conn, sku)[1]["_version"]
                    return render_template("draft.html", **_draft_context(batch, batch_drafts, item))
                flash("Saved.", "ok")
            if request.form.get("then") == "publish":
                return _publish(batch, {sku}, back=url_for("draft", batch=batch, sku=sku), retry=True)
            return redirect(request.url)
        return render_template("draft.html", **_draft_context(batch, batch_drafts, item))

    def _draft_context(batch, batch_drafts, item):
        skus = [i["sku"] for i in batch_drafts["items"]]
        pos = skus.index(item["sku"])
        conditions = list(CONDITIONS)
        if item.get("condition") not in dict(conditions):
            conditions.append((item.get("condition"), item.get("condition")))
        return dict(
            batch=batch,
            drafts=batch_drafts,
            item=item,
            state=draft_state(item),
            quantity_max=QUANTITY_MAX,
            problems=problems(item),
            published=item.get("published", {}).get(config.ENV),
            conditions=conditions,
            aspects_text=_aspects_text(item.get("aspects", {})),
            prev_sku=skus[pos - 1] if pos > 0 else None,
            next_sku=skus[pos + 1] if pos + 1 < len(skus) else None,
            title_max=TITLE_MAX,
            can_resolve=g.user["role"] in ("admin", "lister"),
            resolve_cost=RESOLVE_COST,
        )

    @app.route("/drafts/<batch>/<sku>/answers", methods=["POST"])
    @login_required
    def draft_answers(batch, sku):
        """Answers typed under the open questions go to Claude, which rewrites the draft to match."""
        item = _draft(_load_batch(batch), sku)
        if g.user["role"] not in ("admin", "lister"):
            flash("Only admins and listers can apply answers (it's a Claude request).", "error")
            return redirect(url_for("draft", batch=batch, sku=sku))
        answers = [(request.form.get("q_%d" % i, ""), request.form.get("a_%d" % i, ""))
                   for i in range(request.form.get("count", 0, type=int))]
        try:
            changed, summary = answer_questions(g.conn, item, answers, "web", g.user["id"],
                                                version=request.form.get("version", type=int))
            flash("Answers applied. %s" % summary, "ok")
            if "title" in changed and item.get("title_trimmed_from"):
                flash("The title was cut to %d characters; check it." % TITLE_MAX, "ok")
        except ValueError as e:
            flash(str(e), "error")
        except drafts.Conflict:
            flash("Someone saved this draft while you were answering, so nothing changed. Here's their version; "
                  "answer again.", "error")
        return redirect(url_for("draft", batch=batch, sku=sku))

    @app.route("/drafts/<batch>/<sku>/skip", methods=["POST"])
    @login_required
    def draft_skip(batch, sku):
        """Close one open question (or all of them) without answering: free, and never asked again."""
        item = _draft(_load_batch(batch), sku)
        chosen = list(item.get("needs_check") or []) if request.form.get("skip_all") else request.form.getlist("skip")
        try:
            n = skip_questions(g.conn, item, chosen, "web", g.user["id"], version=request.form.get("version", type=int))
            flash("Skipped %d question%s." % (n, "" if n == 1 else "s"), "ok")
        except ValueError as e:
            flash(str(e), "error")
        except drafts.Conflict:
            flash("Someone saved this draft meanwhile, so nothing was skipped. Here's their version.", "error")
        return redirect(url_for("draft", batch=batch, sku=sku))

    @app.route("/drafts/<batch>/delete", methods=["POST"])
    @login_required
    def batch_delete(batch):
        """Delete a batch: its never-listed items with drafts and photos, then the batch. Published items stay."""
        require_role("admin", "lister")
        row = g.conn.execute("SELECT id FROM batches WHERE name = ?", (batch,)).fetchone()
        if row is None:
            abort(404)
        try:
            plan = scrap_batch(g.conn, row["id"], "web", g.user["id"], app.config["BATCHES_DIR"], app.config["INBOX_DIR"])
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("batch", batch=batch))
        flash("Deleted %d item%s from %s." % (len(plan["items"]), "" if len(plan["items"]) == 1 else "s", batch)
              + (" Kept: %s." % "; ".join("%s (%s)" % (r["sku"], why) for r, why in plan["kept"]) if plan["kept"] else ""), "ok")
        return redirect(url_for("drafts_index") if plan["batches"] else url_for("batch", batch=batch))

    @app.route("/drafts/<batch>/<sku>/delete", methods=["POST"])
    @login_required
    def draft_delete(batch, sku):
        """Delete one never-listed item with its draft and photos."""
        require_role("admin", "lister")
        try:
            scrap_item(g.conn, sku, "web", g.user["id"], app.config["BATCHES_DIR"], app.config["INBOX_DIR"])
        except (ValueError, LookupError) as e:
            flash(str(e.args[0]), "error")
            return redirect(url_for("draft", batch=batch, sku=sku))
        flash("Deleted %s." % sku, "ok")
        return redirect(url_for("batch", batch=batch) if drafts.load(g.conn, batch) else url_for("drafts_index"))

    @app.route("/drafts/<batch>/<sku>/comps", methods=["POST"])
    @login_required
    def draft_comps(batch, sku):
        messages = []
        try:
            comps.refresh_active(g.conn, batch, {sku}, log=messages.append, user=g.user["id"], actor="web")
            flash("Price estimate updated.", "ok")
        except (ebay_api.EbayError, SystemExit) as e:
            flash("Couldn't get comps: %s" % e, "error")
        return redirect(url_for("draft", batch=batch, sku=sku))

    @app.route("/drafts/<batch>/publish", methods=["POST"])
    @login_required
    def batch_publish(batch):
        ready = {i["sku"] for i in _load_batch(batch)["items"] if draft_state(i) == "ready"}
        if not ready:
            flash("Nothing is ready to publish.", "error")
            return redirect(url_for("batch", batch=batch))
        return _publish(batch, ready, back=url_for("batch", batch=batch))

    def _publish(batch, skus, back, retry=False):
        require_role("admin", "lister")
        batch_drafts = _load_batch(batch)
        blocked = {i["sku"]: problems(i, retry) for i in batch_drafts["items"]
                   if i["sku"] in skus and draft_state(i, retry) != "ready"}
        for sku, found in blocked.items():
            flash("%s not published: %s" % (sku, "; ".join(found) or draft_state(_draft(batch_drafts, sku))), "error")
        skus = skus - set(blocked)
        if skus:
            messages = []
            try:
                listings.publish(g.conn, batch, skus, user=g.user["id"], actor="web", log=messages.append)
            except (ebay_api.EbayError, SystemExit) as e:
                messages.append("Publishing stopped: %s" % e)
            for m in messages:
                if " not published: " in m or m.startswith("Publishing stopped"):
                    flash(m, "error")
                elif ": uploading " not in m:  # photo upload lines are progress, not news
                    flash(m, "ok")
        return redirect(back)

    @app.route("/items/<sku>/thumb")
    @login_required
    def thumb(sku):
        return thumb_response(g.conn, sku, g.batches_dir, app.config["DB_PATH"]) or abort(404)

    @app.route("/items/<sku>/similar")
    @login_required
    def similar_listings(sku):
        """The popup's contents: listings like this item on eBay, by photo or by title."""
        by = "image" if request.args.get("by") == "image" else "title"
        return render_template("_similar.html", sku=sku, s=similar.find(g.conn, sku, by, g.batches_dir))

    @app.route("/photos/<batch>/<path:filename>")
    @login_required
    def photo(batch, filename):
        if not BATCH_RE.match(batch):
            abort(404)
        return send_from_directory(os.path.join(g.batches_dir, batch, "photos"), filename)

    # --- items and totes ---


    @app.route("/move", methods=["GET", "POST"])
    @login_required
    def quick_move():
        """Binning on a phone: the tote stays filled in, type SKU after SKU."""
        tote = request.values.get("tote", "").strip().upper()
        if request.method == "POST":
            sku = _sku(request.form.get("sku"))
            try:
                tote = db.check_code(tote)
                row = g.conn.execute(ITEMS_SQL + " WHERE i.sku = ?", (sku,)).fetchone()
                if row is None:
                    raise ValueError("No item %s." % (sku or "(empty)"))
                if row["tote"] == tote:
                    flash("%s is already in %s." % (sku, tote), "ok")
                else:
                    with g.conn:
                        db.move(g.conn, sku, tote, "web", g.user["id"])
                    flash("%s → %s (was %s): %s" % (sku, tote, row["tote"] or "unknown", row["title"]), "ok")
            except ValueError as e:
                flash(str(e), "error")
            return redirect(url_for("quick_move", tote=tote))
        recent = g.conn.execute(
            "SELECT e.entity_id AS sku, e.at, i.title FROM events e JOIN items i ON i.sku = e.entity_id"
            " WHERE e.action = 'moved' AND e.user_id = ? AND json_extract(e.data, '$.to') = ? AND e.at >= ?"
            " ORDER BY e.id DESC LIMIT 30",
            (g.user["id"], tote, (datetime.datetime.now() - datetime.timedelta(hours=12)).isoformat(timespec="seconds")),
        ).fetchall() if tote else []
        return render_template("move.html", tote=tote, recent=recent,
                               codes=sorted(db.totes_in_use(g.conn) | set(db.PLACES)), suggestion=db.suggest_tote(g.conn))

    PACK_STEPS = {"LABEL_PRINTED": "Label printed", "PACKAGED": "Packed", "SENT_TO_POST_OFFICE": "Dropped off"}

    @app.route("/pack", methods=["GET", "POST"])
    @login_required
    def pack():
        """The packing table: pick a step, then enter or scan SKU after SKU. Only items waiting to ship change."""
        step = request.values.get("step", "PACKAGED")
        if step not in PACK_STEPS:
            abort(400)
        box = request.values.get("box", "").strip()[:40] if step == "PACKAGED" else ""
        if request.method == "POST":
            sku = _sku(request.form.get("sku"))
            waiting = {r["sku"]: r for r in orders.pick_list(g.conn)}
            if sku not in waiting:
                known = g.conn.execute("SELECT status FROM items WHERE sku = ?", (sku,)).fetchone()
                flash("%s isn't waiting to ship%s." % (sku or "(empty)", " (it's %s)" % known["status"].replace("_", " ").lower()
                                                        if known else ": no such item"), "error")
            elif waiting[sku]["status"] == step:
                flash("%s is already %s." % (sku, PACK_STEPS[step].lower()), "ok")
            else:
                with g.conn:
                    db.set_status(g.conn, sku, step, "web", g.user["id"], data={"package": box} if box else None)
                flash("%s %s%s: %s" % (sku, PACK_STEPS[step].lower(), " in " + box if box else "", waiting[sku]["title"]), "ok")
            return redirect(url_for("pack", step=step, box=box or None))
        left = [r for r in orders.pick_list(g.conn) if r["status"] != step]
        boxes = [r[0] for r in g.conn.execute(
            "SELECT json_extract(data, '$.package') AS p FROM events WHERE action = 'status' AND to_status = 'PACKAGED'"
            " AND p IS NOT NULL GROUP BY p ORDER BY COUNT(*) DESC LIMIT 20")]
        return render_template("pack.html", step=step, steps=PACK_STEPS, left=left, box=box, boxes=boxes)

    @app.route("/find")
    @login_required
    def find():
        """The search box in the top bar: a SKU (or just its number) opens the item, a tote code opens
        the tote, anything else searches item titles."""
        q = request.args.get("q", "").strip()
        sku = _sku(q)
        if g.conn.execute("SELECT 1 FROM items WHERE sku = ?", (sku,)).fetchone():
            return redirect(url_for("item", sku=sku))
        if q.upper() in db.PLACES or db.TOTE_CODE_RE.match(q.upper()) and q.upper() in db.totes_in_use(g.conn):
            return redirect(url_for("tote", code=q.upper()))
        # Words that match exactly one item open it; anything else shows the list.
        matches = g.conn.execute("SELECT sku FROM items WHERE sku LIKE ? OR title LIKE ? LIMIT 2",
                                 ["%" + q + "%"] * 2).fetchall() if q else []
        if len(matches) == 1:
            return redirect(url_for("item", sku=matches[0]["sku"]))
        return redirect(url_for("items", q=q))


    @app.route("/items")
    @login_required
    def items():
        sql, params, f = _item_filters()
        # Value counts only what's still here: shipped items' prices are sales, not stock.
        total, value, unpriced = g.conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN status NOT IN (?, ?) THEN price * MAX(quantity, 1) END),"
            " COUNT(CASE WHEN status NOT IN (?, ?) AND price IS NULL THEN 1 END) FROM (%s)" % sql,
            [*db.GONE, *db.GONE] + params).fetchone()
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(max(request.args.get("page", 1, type=int), 1), pages)
        rows = g.conn.execute(sql + order_by(ITEM_SORTS, "sku", default_desc=True) + " LIMIT ? OFFSET ?",
                              params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        totes = [r["code"] for r in g.conn.execute(
            "SELECT DISTINCT l.code FROM locations l JOIN items i ON i.location_id = l.id"
            " ORDER BY l.kind = 'place', substr(l.code, 1, 1), CAST(substr(l.code, 2) AS INTEGER)")]
        args = request.args.to_dict()
        args.pop("page", None)
        return render_template("items.html", rows=rows, total=total, value=value, unpriced=unpriced, f=f, statuses=db.STATUSES, totes=totes,
                               filtered=any(f.values()), suggestion=db.suggest_tote(g.conn),
                               page=page, pages=pages, first=(page - 1) * PAGE_SIZE + 1, args=args)

    @app.route("/items.csv")
    @login_required
    def items_csv():
        """Everything the current filters match, as a spreadsheet."""
        sql, params, _ = _item_filters()
        rows = g.conn.execute(sql + order_by(ITEM_SORTS, "sku", default_desc=True), params).fetchall()
        out = io.StringIO()
        writer = csv.writer(out)
        columns = ["sku", "status", "tote", "price", "suggested_price", "cost", "title", "days_listed", "last_change",
                   "listing_id", "missing_since", "notes"]
        writer.writerow(columns)
        writer.writerows([r[c] for c in columns] for r in rows)
        name = "items-%s.csv" % datetime.date.today().isoformat()
        return app.response_class(out.getvalue(), mimetype="text/csv",
                                  headers={"Content-Disposition": "attachment; filename=" + name})

    @app.route("/items/<sku>", methods=["GET", "POST"])
    @login_required
    def item(sku):
        row = g.conn.execute(ITEMS_SQL + " WHERE i.sku = ?", (sku,)).fetchone()
        if row is None:
            abort(404)
        if request.method == "POST":
            with g.conn:
                if request.form.get("tote"):
                    try:
                        code = db.check_code(request.form["tote"])
                    except ValueError as e:
                        flash(str(e), "error")
                        return redirect(url_for("item", sku=sku))
                    db.move(g.conn, sku, code, "web", g.user["id"])
                    flash("Moved to %s." % code, "ok")
                if request.form.get("relisted_as", "").strip():
                    try:
                        db.link_relist(g.conn, sku, request.form["relisted_as"].strip().upper(), "web", g.user["id"])
                        flash("Linked: relisted as %s." % request.form["relisted_as"].strip().upper(), "ok")
                    except ValueError as e:
                        flash(str(e), "error")
                if request.form.get("status") and request.form["status"] != row["status"]:
                    db.set_status(g.conn, sku, request.form["status"], "web", g.user["id"],
                                  data={"note": request.form.get("note", "").strip() or None, "manual": True})
                    flash("Status set to %s." % request.form["status"], "ok")
            return redirect(url_for("item", sku=sku))
        events = g.conn.execute(
            "SELECT e.*, u.name AS user FROM events e LEFT JOIN users u ON u.id = e.user_id"
            " WHERE e.entity = 'item' AND e.entity_id = ? ORDER BY e.at DESC, e.id DESC",
            (sku,),
        ).fetchall()
        item_listings = g.conn.execute("SELECT * FROM listings WHERE sku = ? ORDER BY listed_at DESC", (sku,)).fetchall()
        item_sales = g.conn.execute(
            "SELECT o.*, ol.price AS line_price, " + orders.SHIPMENT_COLUMNS + " FROM order_lines ol"
            " JOIN orders o ON o.order_id = ol.order_id WHERE ol.sku = ? ORDER BY o.created_at DESC",
            (sku,),
        ).fetchall()
        # Neighbours in the same tote (items still on hand, by SKU), for stepping through a tote.
        siblings = [r[0] for r in g.conn.execute(
            "SELECT i.sku FROM items i WHERE i.location_id = (SELECT location_id FROM items WHERE sku = ?)"
            " AND i.status NOT IN (?, ?) ORDER BY i.sku", (sku, *db.GONE))] if row["tote"] else []
        at = siblings.index(sku) if sku in siblings else None
        neighbours = (siblings[at - 1] if at else None,
                      siblings[at + 1] if at is not None and at + 1 < len(siblings) else None,
                      at + 1 if at is not None else None, len(siblings))
        # The last move can be undone while the item is still where that move put it.
        last_move = next((e for e in events if e["action"] == "moved"), None)
        undo_move = None
        if last_move and row["status"] not in db.GONE:
            moved = _parse_json(last_move["data"]) or {}
            if moved.get("from") and moved.get("to") == row["tote"]:
                undo_move = (last_move["id"], moved["from"])
        relist_of = g.conn.execute("SELECT sku FROM items WHERE relisted_as = ?", (sku,)).fetchall()
        suggestion = g.conn.execute("SELECT " + db.LATEST_SUGGESTION + " FROM items i WHERE i.sku = ?", (sku,)).fetchone()[0]
        batch_name, draft_item = drafts.get(g.conn, sku)
        draft_batch = batch_name if row["status"] == "PENDING" else None
        photos = [(batch_name, p) for p in (draft_item or {}).get("photos", [])
                  if os.path.exists(os.path.join(g.batches_dir, batch_name or "", "photos", p))]
        return render_template("item.html", row=row, events=events, listings=item_listings, sales=item_sales,
                               statuses=db.STATUSES, parse_json=_parse_json, relist_of=relist_of,
                               relistable=db.RELISTABLE, off_ebay=row["status"] in db.OFF_EBAY,
                               suggestion=suggestion, draft_batch=draft_batch, title_max=TITLE_MAX, photos=photos,
                               undo_move=undo_move, neighbours=neighbours)

    @app.route("/items/<sku>/edit", methods=["POST"])
    @login_required
    def item_edit(sku):
        """Correct our records: notes and cost always; title and price only when it's not live on eBay."""
        try:
            changes = edit_changes(request.form)
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("item", sku=sku))
        try:
            with g.conn:
                changed = db.edit_item(g.conn, sku, changes, "web", g.user["id"])
            flash("Saved: %s." % ", ".join(changed) if changed else "Nothing changed.", "ok")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("item", sku=sku))

    @app.route("/items/<sku>/suggest", methods=["POST"])
    @login_required
    def item_suggest(sku):
        try:
            with g.conn:
                db.suggest_price(g.conn, sku, _float(request.form.get("price", "").strip().lstrip("$")), "web",
                                 g.user["id"], request.form.get("note", "").strip() or None)
            flash("Price suggestion recorded. Change it on eBay, then press Applied.", "ok")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(url_for("item", sku=sku))

    @app.route("/items/<sku>/applied", methods=["POST"])
    @login_required
    def item_applied(sku):
        """Someone changed the price on eBay: record it and clear the suggestion."""
        price = _float(request.form.get("price"))
        row = g.conn.execute("SELECT price FROM items WHERE sku = ?", (sku,)).fetchone()
        if row is None or price is None:
            abort(400)
        with g.conn:
            g.conn.execute("UPDATE items SET price = ?, updated_at = ? WHERE sku = ?", (price, db.now(), sku))
            db.log_event(g.conn, "item", sku, "price_applied", "web", g.user["id"], data={"from": row["price"], "to": price})
        flash("Recorded the new eBay price of %s." % _money_fmt(price), "ok")
        return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/") else url_for("item", sku=sku))

    @app.route("/items/bulk", methods=["POST"])
    @login_required
    def items_bulk():
        """One action on every ticked item: move, missing, found or set status. All or nothing."""
        skus = list(dict.fromkeys(s.upper() for s in request.form.getlist("sku")))
        action = request.form.get("action", "")
        back = request.form.get("back", "")
        back = back if back.startswith("/") and not back.startswith("//") else url_for("items")
        if not skus:
            flash("Tick at least one item first.", "error")
            return redirect(back)
        user = g.user["id"]
        try:
            with g.conn:
                done = item_action(g.conn, skus, action, request.form, "web", user)
            flash(done, "ok")
        except ValueError as e:
            flash("%s. Nothing was changed." % str(e).rstrip("."), "error")
        return redirect(back)

    @app.route("/items/<sku>/missing", methods=["POST"])
    @login_required
    def item_missing(sku):
        try:
            with g.conn:
                db.set_missing(g.conn, sku, request.form.get("missing") == "1", "web", g.user["id"])
        except ValueError as e:
            flash(str(e), "error")
        back = request.form.get("back", "")
        return redirect(back if back.startswith("/") and not back.startswith("//") else url_for("item", sku=sku))

    @app.route("/relists", methods=["GET", "POST"])
    @login_required
    def relists():
        if request.method == "POST":
            pairs = [p.split(":") for p in request.form.getlist("pair")]
            with g.conn:
                for old, new in pairs:
                    db.link_relist(g.conn, old, new, "web", g.user["id"])
            flash("Linked %d relisted items." % len(pairs), "ok")
            return redirect(url_for("relists"))
        pairs, titles, rows = relist_candidates(g.conn)
        return render_template("relists.html", pairs=pairs, titles=titles, rows=rows)

    @app.route("/totes")
    @login_required
    def totes():
        rows = g.conn.execute(
            "SELECT l.code, l.kind, l.notes, l.checked_at, SUM(i.missing_since IS NOT NULL AND i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')) AS missing,"
            " SUM(i.status = 'LISTED') AS listed, SUM(i.status IN ('PENDING', 'SKIPPED', 'ENDED', 'CANCELLED', 'RETURNED')) AS unlisted,"
            " SUM(i.status IN ('BOUGHT', 'LABEL_PRINTED', 'PACKAGED')) AS to_ship,"
            " SUM(i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')) AS on_hand,"
            " SUM(CASE WHEN i.status = 'LISTED' THEN i.price END) AS value"
            " FROM locations l LEFT JOIN items i ON i.location_id = l.id"
            + (" WHERE l.kind = 'tote' AND l.checked_at IS NULL" if request.args.get("unchecked") else "")
            + " GROUP BY l.id"
            + (" HAVING SUM(i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')) > 0" if request.args.get("unchecked") else "")
            + order_by(TOTE_SORTS, "code", then="l.code")
        ).fetchall()
        return render_template("totes.html", rows=rows, suggestion=db.suggest_tote(g.conn),
                               unchecked=bool(request.args.get("unchecked")))

    def _codes(text):
        return [db.check_code(c) for c in re.split(r"[\s,+]+", text or "") if c.strip()]

    @app.route("/totes/consolidate", methods=["GET", "POST"])
    @login_required
    def consolidate():
        try:
            codes = list(dict.fromkeys(_codes(request.values.get("codes"))))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("totes"))
        if len(codes) < 2:
            flash("Enter at least two totes to combine, e.g. B4 C6.", "error")
            return redirect(url_for("totes"))
        suggestion = db.suggest_tote(g.conn, freeing=codes)
        if request.method == "POST":
            choice = request.form.get("into")
            try:
                into = db.check_code(request.form.get("custom") if choice == "custom" else choice)
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("consolidate", codes=" ".join(codes)))
            if into not in codes and into in db.totes_in_use(g.conn):
                flash("%s already has items in it. Pick it only if you mean to add to it: list it with the others." % into, "error")
                return redirect(url_for("consolidate", codes=" ".join(codes)))
            with g.conn:
                n = db.consolidate(g.conn, codes, into, "web", g.user["id"])
            flash("Moved %d items into %s. Relabel the tote as %s." % (n, into, into), "ok")
            return redirect(url_for("tote", code=into))
        totes = [(c, len(db.on_hand(g.conn, c))) for c in codes]
        return render_template("consolidate.html", codes=codes, totes=totes, suggestion=suggestion)

    @app.route("/totes/<code>", methods=["GET", "POST"])
    @login_required
    def tote(code):
        code = code.upper()
        if request.method == "POST":
            try:
                with g.conn:
                    if request.form.get("skus"):
                        skus = [s.upper() for s in re.split(r"[\s,]+", request.form["skus"]) if s]
                        unknown = [s for s in skus if not g.conn.execute("SELECT 1 FROM items WHERE sku = ?", (s,)).fetchone()]
                        if unknown:
                            raise ValueError("Unknown SKU: %s. Nothing moved." % ", ".join(unknown))
                        for s in skus:
                            db.move(g.conn, s, code, "web", g.user["id"])
                        flash("Moved %d items into %s." % (len(skus), code), "ok")
                    plan = {k[len("to_"):]: db.check_code(v) for k, v in request.form.items()
                            if k.startswith("to_") and v.strip() and db.check_code(v) != code}
                    if plan:
                        db.split(g.conn, code, plan, "web", g.user["id"])
                        flash("Moved %d items: %s." % (len(plan), ", ".join(
                            "%d to %s" % (list(plan.values()).count(t), t) for t in sorted(set(plan.values())))), "ok")
            except ValueError as e:
                flash(str(e), "error")
            return redirect(url_for("tote", code=code))
        rows = g.conn.execute(ITEMS_SQL + " WHERE l.code = ?" + order_by(ITEM_SORTS, "status"), (code,)).fetchall()
        here = [r for r in rows if r["status"] not in db.GONE]
        gone = [r for r in rows if r["status"] in db.GONE]
        place = g.conn.execute("SELECT * FROM locations WHERE code = ?", (code,)).fetchone()
        codes = sorted(db.totes_in_use(g.conn) | set(db.PLACES))
        checked = g.conn.execute(
            "SELECT e.at, u.name FROM events e LEFT JOIN users u ON u.id = e.user_id"
            " WHERE e.entity = 'location' AND e.entity_id = ? AND e.action = 'checked' ORDER BY e.id DESC LIMIT 1", (code,)
        ).fetchone()
        history = g.conn.execute(
            "SELECT e.*, u.name AS user FROM events e LEFT JOIN users u ON u.id = e.user_id"
            " WHERE (e.entity = 'location' AND e.entity_id = ?)"
            " OR (e.entity = 'location' AND e.action = 'merged' AND json_extract(e.data, '$.into') = ?)"
            " OR (e.entity = 'item' AND e.action = 'moved'"
            "     AND (json_extract(e.data, '$.to') = ? OR json_extract(e.data, '$.from') = ?))"
            " ORDER BY e.id DESC LIMIT 50", (code, code, code, code)).fetchall()
        return render_template("tote.html", code=code, place=place, rows=here, gone=gone, codes=codes,
                               suggestion=db.suggest_tote(g.conn), checked=checked, statuses=db.STATUSES,
                               history=history)

    @app.route("/labels")
    @login_required
    def labels():
        """Printable 4x6 tote labels: the code in big letters and a QR code that opens the tote's page."""
        try:
            codes = list(dict.fromkeys(_codes(request.args.get("codes", ""))))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("totes"))
        if not codes:
            codes = sorted(db.totes_in_use(g.conn), key=lambda c: (c in db.PLACES, c[0], int(c[1:]) if c[1:].isdigit() else 0))
        base = config.LABEL_URL or request.host_url.rstrip("/")
        return render_template("labels.html", labels=label_sheets(g.conn, codes, base), base=base,
                               label_url_set=bool(config.LABEL_URL))

    @app.route("/stickers")
    @login_required
    def stickers():
        """Small SKU stickers (2.25 x 1.25 in): the SKU, a short title and a QR code that opens the item."""
        skus = list(dict.fromkeys(_sku(s) for s in request.args.getlist("sku")
                                  + re.split(r"[\s,]+", request.args.get("skus", "")) if s.strip()))
        made, unknown = sticker_sheets(g.conn, skus, config.LABEL_URL or request.host_url.rstrip("/"))
        if unknown:
            flash("Unknown SKU: %s." % ", ".join(unknown), "error")
        return render_template("stickers.html", stickers=made, skus=" ".join(skus))

    @app.route("/totes/<code>/count", methods=["GET", "POST"])
    @login_required
    def tote_count(code):
        """Go through a tote with a phone: tick what's there. Unticked items become missing, ticked
        ones are found, extra SKUs typed in move here, and the tote is recorded as checked."""
        try:
            code = db.check_code(code)
        except ValueError:
            abort(404)
        if request.method == "POST":
            extra = [_sku(s) for s in re.split(r"[\s,]+", request.form.get("extra", "")) if s.strip()]
            try:
                with g.conn:
                    result = count_tote(g.conn, code, request.form.getlist("here"), extra, "web", g.user["id"])
            except ValueError as e:
                flash("%s. Nothing was changed." % e, "error")
                return redirect(url_for("tote_count", code=code))
            flash(result["message"], "ok")
            return redirect(url_for("tote", code=code))
        rows = g.conn.execute(ITEMS_SQL + " WHERE l.code = ? AND i.status NOT IN (?, ?) ORDER BY i.sku",
                              (code, *db.GONE)).fetchall()
        return render_template("count.html", code=code, rows=rows)

    @app.route("/totes/<code>/scrap", methods=["GET", "POST"])
    @login_required
    def tote_scrap(code):
        """Admins delete a tote's test or mistaken items (never listed ones only), after typing its code."""
        require_role("admin")
        try:
            code = db.check_code(code)
        except ValueError:
            abort(404)
        if request.method == "POST":
            if request.form.get("confirm", "").strip().upper() != code:
                flash("Type %s to confirm. Nothing was scrapped." % code, "error")
                return redirect(url_for("tote_scrap", code=code))
            try:
                plan = scrap_tote(g.conn, code, "web", g.user["id"], app.config["BATCHES_DIR"], app.config["INBOX_DIR"])
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("tote_scrap", code=code))
            flash("Scrapped %d item%s and %d photo batch%s from %s." % (
                len(plan["items"]), "" if len(plan["items"]) == 1 else "s",
                len(plan["batches"]), "" if len(plan["batches"]) == 1 else "es", code), "ok")
            for r, why in plan["kept"]:
                flash("%s stayed: %s." % (r["sku"], why), "ok")
            return redirect(url_for("tote", code=code))
        return render_template("scrap.html", code=code, plan=scrap_plan(g.conn, code))

    @app.route("/totes/<code>/checked", methods=["POST"])
    @login_required
    def tote_checked(code):
        code = code.upper()
        with g.conn:
            db.mark_checked(g.conn, code, "web", g.user["id"])
        flash("Recorded that %s was checked." % code, "ok")
        return redirect(url_for("tote", code=code))

    # --- shipping ---

    @app.route("/picklist")
    @login_required
    def picklist():
        days = request.args.get("days", "")
        rows = orders.pick_list(g.conn, int(days) if days.isdigit() else None)
        groups = []
        for r in rows:
            if not groups or groups[-1][0] != r["tote"]:
                groups.append((r["tote"], []))
            groups[-1][1].append(r)
        last_sync = _last_sync()
        return render_template("picklist.html", groups=groups, count=len(rows), days=days,
                               today=datetime.date.today().isoformat(), printed=db.now()[:16].replace("T", " "),
                               last_sync=last_sync)

    @app.route("/picklist/status", methods=["POST"])
    @login_required
    def picklist_status():
        """Set one or many pick-list items to a shipping step. Only items still waiting to ship change."""
        status = request.form["status"]
        if status not in ("BOUGHT", "LABEL_PRINTED", "PACKAGED", "SENT_TO_POST_OFFICE"):
            abort(400)
        skus = request.form.getlist("sku")
        if not skus:
            flash("Tick the items first.", "error")
            return redirect(url_for("picklist", days=request.form.get("days", "")))
        with g.conn:
            changed, _ = ship(g.conn, skus, status, "web", g.user["id"])
        label = status.replace("_", " ").lower()
        if len(skus) > 1 or len(changed) < len(skus):
            flash("%d marked %s." % (len(changed), label) + (
                " %d skipped (already there, or not waiting to ship)." % (len(skus) - len(changed)) if len(changed) < len(skus) else ""), "ok")
        return redirect(url_for("picklist", days=request.form.get("days", "")))

    @app.route("/listings/check", methods=["POST"])
    @login_required
    def listings_check():
        """Ask eBay which listings are live (read only) and show what differs. Nothing changes here:
        ending items happens only when someone confirms on the page, through the bulk status action."""
        try:
            active = trading.active_listings()
        except (ebay_api.EbayError, SystemExit) as e:
            flash("Couldn't get listings from eBay: %s" % e, "error")
            return redirect(url_for("checks"))
        diff = trading.compare(g.conn, active)
        with g.conn:
            db.log_event(g.conn, "listings", "check", "checked", "web", g.user["id"], data={
                "live": diff["live"], "not_live": len(diff["not_live"]), "unknown": len(diff["unknown"]),
                "quantity": len(diff["quantity"])})
        if not diff["live"] and diff["listed"]:
            flash("eBay returned no live listings at all, which can't be right; nothing to review. Try again later.", "error")
            return redirect(url_for("checks"))
        return render_template("listings_check.html", d=diff)

    @app.route("/listings/quantities", methods=["POST"])
    @login_required
    def listings_quantities():
        """Take eBay's units-left for the ticked listed items (from the listing check). Our records only."""
        changed = 0
        try:
            with g.conn:
                for sku in request.form.getlist("sku"):
                    quantity = int(request.form.get("qty_" + sku, ""))
                    status = g.conn.execute("SELECT status FROM items WHERE sku = ?", (sku,)).fetchone()
                    if status is None or status["status"] != "LISTED":
                        raise ValueError("%s isn't listed; nothing was changed." % sku)
                    changed += db.set_quantity(g.conn, sku, quantity, "web", g.user["id"], note="eBay's count (listing check)")
            flash("Updated units left on %d item%s." % (changed, "" if changed == 1 else "s"), "ok")
        except ValueError as e:
            flash(str(e) if "nothing was changed" in str(e) else "Bad quantity; nothing was changed.", "error")
        return redirect(url_for("checks"))

    @app.route("/sync", methods=["POST"])
    @login_required
    def sync():
        try:
            counts = sync_ebay(g.conn, g.user["id"])
            flash("%d orders checked, %d new sales." % (counts["orders"], counts["new_lines"]), "ok")
            for sku, before, after, title in counts["changes"]:
                flash("%s: %s → %s  %s" % (sku, before, after, title), "ok")
            for sku, title in counts["ended"]:
                flash("%s: LISTED → ENDED (ended on eBay)  %s" % (sku, title), "ok")
            if counts["ended_error"]:
                flash("Couldn't check for ended listings: %s" % counts["ended_error"], "error")
            t = counts["tracking"]
            if t and (t["sent"] or t["delivered"]):
                flash("USPS tracking: %d dropped off, %d delivered." % (len(t["sent"]), len(t["delivered"])), "ok")
            if counts["tracking_error"]:
                flash("Couldn't check USPS tracking: %s" % counts["tracking_error"], "error")
        except (ebay_api.EbayError, SystemExit) as e:
            flash("Order sync failed: %s" % e, "error")
        return redirect(request.form.get("back") or url_for("picklist"))

    # --- people ---

    @app.route("/users", methods=["GET", "POST"])
    @login_required
    def users():
        """Admins add people, reset passwords and turn accounts off. Everything is logged."""
        if request.method == "POST":
            require_role("admin")
            try:
                with g.conn:
                    done, new_hash = change_user(g.conn, request.form, g.user, "web")
                if new_hash:
                    session["pw"] = _password_mark(new_hash)  # stay signed in here
                flash(done, "ok")
            except ValueError as e:
                flash(str(e), "error")
            return redirect(url_for("users"))
        rows = g.conn.execute(USERS_SQL).fetchall()
        return render_template("users.html", rows=rows, roles=db.ROLES, is_admin=g.user["role"] == "admin")

    # --- activity and numbers ---

    @app.route("/activity")
    @login_required
    def activity():
        who = request.args.get("who", "")
        action = request.args.get("action", "")
        q = request.args.get("q", "").strip().upper()
        page = max(request.args.get("page", 1, type=int), 1)
        rows = activity_rows(g.conn, who, action, q, 101, (page - 1) * 100)
        users = [r["name"] for r in g.conn.execute("SELECT name FROM users ORDER BY name")]
        actions = [r["action"] for r in g.conn.execute("SELECT DISTINCT action FROM events ORDER BY action")]
        return render_template("activity.html", rows=rows[:100], more=len(rows) > 100, page=page, who=who,
                               action=action, q=q, users=users, actions=actions, parse_json=_parse_json,
                               people=sales.by_user(g.conn), weeks=sales.by_week(g.conn),
                               week_labels=[label for label, _ in sales.TODAY])

    @app.route("/sales")
    @login_required
    def sales_page():
        return render_template("sales.html", s=sales.summary(g.conn), months=sales.by_month(g.conn),
                               bands=sales.price_bands(g.conn), active=sales.active(g.conn))


# Days since the item's latest listing went up, and when anything last happened to it.
DAYS_LISTED = "CAST(julianday('now') - julianday((SELECT MAX(listed_at) FROM listings WHERE sku = i.sku)) AS INTEGER)"
LAST_CHANGE = "(SELECT MAX(at) FROM events WHERE entity = 'item' AND entity_id = i.sku)"

# Sortable columns: URL key -> SQL.
ITEM_SORTS = {
    "sku": "i.sku",
    "status": "i.status",
    "tote": ("substr(l.code, 1, 1)", "CAST(substr(l.code, 2) AS INTEGER)"),
    "price": "i.price",
    "title": "lower(i.title)",
    "days": DAYS_LISTED,
    "changed": LAST_CHANGE,
}
TOTE_SORTS = {
    "code": ("l.kind = 'place'", "substr(l.code, 1, 1)", "CAST(substr(l.code, 2) AS INTEGER)"),
    "listed": "listed",
    "unlisted": "unlisted",
    "to_ship": "to_ship",
    "missing": "missing",
    "checked": "l.checked_at",
    "on_hand": "on_hand",
    "value": "value",
}

ITEMS_SQL = """
    SELECT i.*, l.code AS tote,
           (SELECT listing_id FROM listings WHERE sku = i.sku ORDER BY listed_at DESC LIMIT 1) AS listing_id,
           %s AS days_listed, %s AS last_change, %s AS suggested_price
    FROM items i LEFT JOIN locations l ON l.id = i.location_id
""" % (DAYS_LISTED, LAST_CHANGE, db.LATEST_SUGGESTION)


def _sku(text):
    """A SKU from what someone typed or scanned: 'MV-00920', 'mv920', just '920', or a sticker's
    QR code (the item's address, ending in /items/MV-00920)."""
    text = (text or "").strip()
    if "/items/" in text:
        text = text.rsplit("/items/", 1)[1].split("?")[0].strip("/")
    text = text.upper()
    if re.fullmatch(r"\d{1,5}", text):
        return "MV-%05d" % int(text)
    if re.fullmatch(r"MV-?\d{1,5}", text):
        return "MV-%05d" % int(text.replace("MV", "").strip("-"))
    return text


def _item_filters():
    """The items page's filters from the URL, as (SQL, params, cleaned-up values)."""
    f = {k: request.args.get(k, "").strip() for k in ("q", "status", "tote", "min_price", "max_price", "min_days")}
    where, params = ["1 = 1"], []
    if f["q"]:
        where.append("(i.sku LIKE ? OR i.title LIKE ?)")
        params += ["%" + f["q"] + "%"] * 2
    if f["status"] == "MISSING":
        where.append("i.missing_since IS NOT NULL")
    elif f["status"] == "SUGGESTED":
        where.append("i.status = 'LISTED' AND " + db.LATEST_SUGGESTION + " IS NOT NULL")
    elif f["status"] == "ON_HAND":
        where.append("i.status NOT IN (?, ?)")
        params += list(db.GONE)
    elif f["status"]:
        where.append("i.status = ?")
        params.append(f["status"])
    if f["tote"] == "?":
        where.append("i.location_id IS NULL")
    elif f["tote"]:
        where.append("l.code = ?")
        params.append(f["tote"].upper())
    for key, test in (("min_price", "i.price >= ?"), ("max_price", "i.price <= ?"), ("min_days", DAYS_LISTED + " >= ?")):
        value = _float(f[key])
        if value is not None:
            where.append(test)
            params.append(value)
        else:
            f[key] = ""
    return ITEMS_SQL + " WHERE " + " AND ".join(where), params, f


def _qr_svg(text):
    """A QR code as inline SVG markup (sized by CSS)."""
    out = io.BytesIO()
    segno.make(text, error="m").save(out, kind="svg", border=2, xmldecl=False, svgns=True, omitsize=True,
                                     svgclass="qr", nl=False)
    return Markup(out.getvalue().decode())


def _money_fmt(value):
    return "${:,.2f}".format(value) if isinstance(value, (int, float)) else ""  # also a draft with no price yet


def _parse_json(text):
    return json.loads(text) if text else None


def _show(value):
    if value is None:
        return "empty"
    if isinstance(value, float):
        return "%.2f" % value
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


def event_details(data_json):
    """An event's data as one readable line, e.g. "price: 12.99 → 14.00; notes: empty → box is dented"."""
    data = _parse_json(data_json)
    if not data:
        return ""
    if isinstance(data.get("from"), dict) and isinstance(data.get("to"), dict):
        return "; ".join("%s: %s → %s" % (k, _show(data["from"].get(k)), _show(data["to"].get(k))) for k in data["to"])
    return "; ".join("%s: %s" % (k, _show(v)) for k, v in data.items() if v is not None)


from . import api  # noqa: E402  (the JSON API; imports helpers above)
