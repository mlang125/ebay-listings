"""The JSON API for the phone apps (see docs/API.md for the contract).

It shares the website's database functions and queries so the two can't drift apart. Requests sign in
with a bearer token instead of the website's session cookie; browsers never send those on their own,
so the API needs no CSRF token.
"""

import datetime
import functools
import hashlib
import os
import re
import secrets
import threading

from flask import Blueprint, current_app, g, jsonify, render_template, request, send_from_directory, url_for
from werkzeug.security import check_password_hash

from ebay import api as ebay_api, capture, comps, config, db, drafts, jobs, listings, orders, sales, similar, trading

from . import (CONDITIONS, ITEMS_SQL, ITEM_SORTS, LOCKOUT_MINUTES, MAX_FAILED_SIGN_INS, TITLE_MAX, TOTE_SORTS,
               USERS_SQL, _float, _item_filters, _parse_json, _password_mark, _sku, activity_rows, attention,
               change_user, count_tote, data_checks, draft_quantity, draft_state, edit_changes, item_action, order_by, problems,
               scrap_plan, scrap_tote, ship, sign_in_failures, sync_ebay, thumb_response, answer_questions,
               draft_batches, label_sheets, sticker_sheets, relist_candidates, scrap_batch, scrap_item,
               skip_questions)

blueprint = Blueprint("api", __name__, url_prefix="/api/v1")

MAX_LIMIT = 500
ERROR_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "bad_request",
               409: "conflict", 413: "bad_request", 429: "too_many_attempts", 500: "server_error"}


def error(status, message, code=None):
    """The one error shape: {"error": {"code": ..., "message": ...}} with a plain-English message."""
    return jsonify({"error": {"code": code or ERROR_CODES.get(status, "error"), "message": message}}), status


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def token_required(view):
    """Sign the request in from `Authorization: Bearer <token>`, or answer 401."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
        row = g.conn.execute(
            "SELECT t.id AS token_id, t.password_mark, u.* FROM api_tokens t JOIN users u ON u.id = t.user_id"
            " WHERE t.token_hash = ? AND t.revoked_at IS NULL AND u.active = 1", (_hash(token),)
        ).fetchone() if token else None
        if row is None or row["password_mark"] != _password_mark(row["password_hash"]):
            return error(401, "Sign in again.")
        g.user, g.token_id = row, row["token_id"]
        with g.conn:
            g.conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (db.now(), row["token_id"]))
        return view(*args, **kwargs)
    return wrapped


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _page():
    """(limit, offset) from the query string, within bounds."""
    limit = min(max(request.args.get("limit", 100, type=int), 1), MAX_LIMIT)
    return limit, max(request.args.get("offset", 0, type=int), 0)


def _user_json(u):
    return {"id": u["id"], "name": u["name"], "role": u["role"]}


ITEM_FIELDS = ("sku", "title", "status", "tote", "price", "quantity", "condition", "category", "notes", "cost",
               "cost_note", "missing_since", "relisted_as", "listing_id", "days_listed", "last_change",
               "suggested_price", "created_at", "updated_at", "image_url")


def _item_json(row):
    return {k: row[k] for k in ITEM_FIELDS if k in row.keys()}


# --- signing in ---

@blueprint.route("/auth/token", methods=["POST"])
def create_token():
    body = _body()
    name = str(body.get("name", "")).strip().lower()[:40]
    password = str(body.get("password", ""))
    device = str(body.get("device", "")).strip()[:80] or None
    if not name or not password:
        return error(400, "Enter your name and password.")
    if sign_in_failures(g.conn, name) >= MAX_FAILED_SIGN_INS:
        return error(429, "Too many wrong passwords for %s. Wait %d minutes and try again." % (name, LOCKOUT_MINUTES))
    user = g.conn.execute("SELECT * FROM users WHERE name = ? AND active = 1", (name,)).fetchone()
    if not (user and user["password_hash"] and check_password_hash(user["password_hash"], password)):
        with g.conn:
            db.log_event(g.conn, "user", name, "sign_in_failed", "api", data={"from": request.remote_addr, "device": device})
        return error(401, "Wrong name or password.")
    token = secrets.token_urlsafe(32)
    with g.conn:
        g.conn.execute("INSERT INTO api_tokens (user_id, token_hash, device, password_mark, created_at) VALUES (?, ?, ?, ?, ?)",
                       (user["id"], _hash(token), device, _password_mark(user["password_hash"]), db.now()))
        db.log_event(g.conn, "user", user["name"], "signed_in", "api", user["id"],
                     data={"from": request.remote_addr, "device": device})
    return jsonify({"token": token, "user": _user_json(user)}), 201


@blueprint.route("/auth/token", methods=["DELETE"])
@token_required
def revoke_token():
    with g.conn:
        g.conn.execute("UPDATE api_tokens SET revoked_at = ? WHERE id = ?", (db.now(), g.token_id))
        db.log_event(g.conn, "user", g.user["name"], "signed_out", "api", g.user["id"])
    return "", 204


@blueprint.route("/me")
@token_required
def me():
    return jsonify({"user": _user_json(g.user)})


# --- inventory ---

@blueprint.route("/items")
@token_required
def items():
    sql, params, filters = _item_filters()
    limit, offset = _page()
    total = g.conn.execute("SELECT COUNT(*) FROM (%s)" % sql, params).fetchone()[0]
    rows = g.conn.execute(sql + order_by(ITEM_SORTS, "sku", default_desc=True) + " LIMIT ? OFFSET ?",
                          params + [limit, offset]).fetchall()
    return jsonify({"items": [_item_json(r) for r in rows], "total": total, "limit": limit, "offset": offset,
                    "filters": {k: v for k, v in filters.items() if v}})


@blueprint.route("/items/<sku>")
@token_required
def item(sku):
    sku = _sku(sku)
    row = g.conn.execute(ITEMS_SQL + " WHERE i.sku = ?", (sku,)).fetchone()
    if row is None:
        return error(404, "No item %s." % sku)
    events = g.conn.execute(
        "SELECT e.at, e.action, e.from_status, e.to_status, e.data, e.actor, u.name AS user FROM events e"
        " LEFT JOIN users u ON u.id = e.user_id WHERE e.entity = 'item' AND e.entity_id = ? ORDER BY e.id DESC LIMIT 200",
        (sku,)).fetchall()
    listings = g.conn.execute("SELECT listing_id, env, price, listed_at, ended_at FROM listings WHERE sku = ?"
                              " ORDER BY listed_at DESC", (sku,)).fetchall()
    sales = g.conn.execute(
        "SELECT o.order_id, o.created_at, o.status, o.ship_by, ol.price, ol.quantity, " + orders.SHIPMENT_COLUMNS
        + " FROM order_lines ol JOIN orders o ON o.order_id = ol.order_id WHERE ol.sku = ? ORDER BY o.created_at DESC",
        (sku,)).fetchall()
    return jsonify({
        "item": _item_json(row),
        "listings": [dict(r) for r in listings],
        "sales": [dict(r) for r in sales],
        "history": [{**{k: e[k] for k in ("at", "action", "from_status", "to_status", "actor", "user")},
                     "data": _parse_json(e["data"])} for e in events],
    })


TOTES_SQL = """
    SELECT l.code, l.kind, l.notes, l.checked_at,
           SUM(i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')) AS on_hand,
           SUM(i.status = 'LISTED') AS listed,
           SUM(i.missing_since IS NOT NULL AND i.status NOT IN ('SENT_TO_POST_OFFICE', 'DELIVERED')) AS missing,
           SUM(CASE WHEN i.status = 'LISTED' THEN i.price * MAX(i.quantity, 1) END) AS value
    FROM locations l LEFT JOIN items i ON i.location_id = l.id
"""


@blueprint.route("/totes")
@token_required
def totes():
    sorts = {k: v for k, v in TOTE_SORTS.items() if k in ("code", "on_hand", "listed", "missing", "checked", "value")}
    rows = g.conn.execute(TOTES_SQL + " GROUP BY l.id HAVING on_hand > 0 OR l.kind = 'place'"
                          + order_by(sorts, "code", then="l.code")).fetchall()
    return jsonify({"totes": [dict(r) for r in rows], "total": len(rows), "next_free": db.suggest_tote(g.conn)})


@blueprint.route("/totes/<code>")
@token_required
def tote(code):
    try:
        code = db.check_code(code)
    except ValueError as e:
        return error(404, str(e))
    place = g.conn.execute(TOTES_SQL + " WHERE l.code = ? GROUP BY l.id", (code,)).fetchone()
    if place is None:
        return error(404, "No tote %s." % code)
    rows = g.conn.execute(ITEMS_SQL + " WHERE l.code = ? AND i.status NOT IN (?, ?) ORDER BY i.sku",
                          (code, *db.GONE)).fetchall()
    return jsonify({"tote": dict(place), "items": [_item_json(r) for r in rows]})


# --- changing items (our records only; nothing here touches eBay) ---

def _item_reply(sku, **extra):
    row = g.conn.execute(ITEMS_SQL + " WHERE i.sku = ?", (sku,)).fetchone()
    return jsonify({"item": _item_json(row), **extra})


def _act(skus, action, args):
    """Run item_action in one transaction: all of it happens, or none of it and a 400 says why."""
    try:
        with g.conn:
            return item_action(g.conn, skus, action, args, "api", g.user["id"]), None
    except ValueError as e:
        return None, error(400, str(e).rstrip(".") + ".")


def _known(sku):
    sku = _sku(sku)
    return sku if g.conn.execute("SELECT 1 FROM items WHERE sku = ?", (sku,)).fetchone() else None


@blueprint.route("/items/<sku>", methods=["PATCH"])
@token_required
def item_edit(sku):
    """Correct our records: notes and cost always; title and price only when the item isn't live on eBay."""
    sku = _known(sku)
    if not sku:
        return error(404, "No such item.")
    try:
        changes = edit_changes(_body())
        with g.conn:
            changed = db.edit_item(g.conn, sku, changes, "api", g.user["id"])
    except ValueError as e:
        return error(400, str(e))
    return _item_reply(sku, changed=changed)


@blueprint.route("/items/<sku>/thumb")
@token_required
def item_thumb(sku):
    """The item's thumbnail: a small JPEG, or a redirect to eBay's picture (no sign-in needed there)."""
    return thumb_response(g.conn, _sku(sku), g.batches_dir, current_app.config["DB_PATH"]) or error(404, "No picture yet.")


@blueprint.route("/items/<sku>/similar")
@token_required
def item_similar(sku):
    """Listings like this item for sale on eBay now, by photo (?by=image) or title (?by=title). Reads only."""
    sku = _sku(sku)
    if g.conn.execute("SELECT 1 FROM items WHERE sku = ?", (sku,)).fetchone() is None and drafts.get(g.conn, sku)[1] is None:
        return error(404, "No item %s." % sku)
    found = similar.find(g.conn, sku, "image" if request.args.get("by") == "image" else "title", g.batches_dir)
    return jsonify({**found, "sku": sku})


@blueprint.route("/items/<sku>/<action>", methods=["POST"])
@token_required
def item_do(sku, action):
    """move {"tote"}, missing {"missing": true/false, "note"}, status {"status", "note"}."""
    sku = _known(sku)
    if not sku:
        return error(404, "No such item.")
    body = _body()
    if action == "missing":
        action = "missing" if body.get("missing", True) else "found"
    elif action not in ("move", "status"):
        return error(404, "No such action.")
    done, err = _act([sku], action, body)
    return err or _item_reply(sku, done=done)


@blueprint.route("/items/<sku>/price-suggestion", methods=["POST"])
@token_required
def item_suggest(sku):
    """Record a lower (or higher) price to set on eBay by hand. Nothing is sent to eBay."""
    sku = _known(sku)
    if not sku:
        return error(404, "No such item.")
    body = _body()
    try:
        with g.conn:
            db.suggest_price(g.conn, sku, _float(body.get("price")), "api", g.user["id"],
                             str(body.get("note") or "").strip() or None)
    except ValueError as e:
        return error(400, str(e) + ".")
    return _item_reply(sku), 201


@blueprint.route("/items/<sku>/price-applied", methods=["POST"])
@token_required
def item_applied(sku):
    """Someone changed the price on eBay: record it, which clears the suggestion."""
    sku = _known(sku)
    if not sku:
        return error(404, "No such item.")
    price = _float(_body().get("price"))
    if price is None or price <= 0:
        return error(400, "Send the new eBay price.")
    with g.conn:
        old = g.conn.execute("SELECT price FROM items WHERE sku = ?", (sku,)).fetchone()[0]
        g.conn.execute("UPDATE items SET price = ?, updated_at = ? WHERE sku = ?", (price, db.now(), sku))
        db.log_event(g.conn, "item", sku, "price_applied", "api", g.user["id"], data={"from": old, "to": price})
    return _item_reply(sku)


@blueprint.route("/items/<sku>/relisted-as", methods=["POST"])
@token_required
def item_relisted(sku):
    """{"sku": "MV-00852"}: this cancelled, returned or ended item was listed again under that SKU."""
    sku = _known(sku)
    if not sku:
        return error(404, "No such item.")
    try:
        with g.conn:
            db.link_relist(g.conn, sku, _sku(str(_body().get("sku") or "")), "api", g.user["id"])
    except ValueError as e:
        return error(400, str(e) + ".")
    return _item_reply(sku)


@blueprint.route("/items/bulk", methods=["POST"])
@token_required
def items_bulk():
    """{"skus": [...], "action": "move" | "missing" | "found" | "status" | "drop", plus tote, status, note
    or percent}. All or nothing."""
    body = _body()
    skus = body.get("skus")
    if not isinstance(skus, list) or not all(isinstance(s, (str, int)) for s in skus):
        return error(400, "Send skus as a list.")
    skus = list(dict.fromkeys(_sku(str(s)) for s in skus))
    done, err = _act(skus, str(body.get("action") or ""), body)
    return err or jsonify({"done": done, "skus": skus})


# --- totes ---

def _code(code):
    try:
        return db.check_code(code), None
    except ValueError as e:
        return None, error(404 if code else 400, str(e))


def _sku_list(value):
    if not isinstance(value, list) or not all(isinstance(s, (str, int)) for s in value):
        raise ValueError("Send SKUs as a list.")
    return [_sku(str(s)) for s in value]


@blueprint.route("/totes/<code>/count", methods=["POST"])
@token_required
def tote_count(code):
    """{"here": [SKUs found], "extra": [SKUs found here that we had somewhere else]}. Items on hand
    that aren't in `here` become missing; the tote is recorded as checked."""
    code, err = _code(code)
    if err:
        return err
    body = _body()
    try:
        here, extra = _sku_list(body.get("here", [])), _sku_list(body.get("extra", []))
        with g.conn:
            result = count_tote(g.conn, code, here, extra, "api", g.user["id"])
    except ValueError as e:
        return error(400, str(e).rstrip(".") + ". Nothing was changed.")
    return jsonify(result)


def _scrap_json(plan):
    return {"items": [dict(r) for r in plan["items"]], "batches": [b["name"] for b in plan["batches"]],
            "kept": [{**dict(r), "why": why} for r, why in plan["kept"]]}


@blueprint.route("/totes/<code>/scrap")
@token_required
def tote_scrap_plan(code):
    """What scrapping the tote would delete and what would stay. Changes nothing. Admins only."""
    if g.user["role"] != "admin":
        return error(403, "Only admins can scrap totes.")
    code, err = _code(code)
    return err or jsonify(_scrap_json(scrap_plan(g.conn, code)))


@blueprint.route("/totes/<code>/scrap", methods=["POST"])
@token_required
def tote_scrap(code):
    """{"confirm": "<the tote's code>"}: delete the tote's never-listed items with their drafts and
    photos, and its photo batches once empty. Published items stay. Admins only; can't be undone."""
    if g.user["role"] != "admin":
        return error(403, "Only admins can scrap totes.")
    code, err = _code(code)
    if err:
        return err
    if str(_body().get("confirm") or "").strip().upper() != code:
        return error(400, "Send confirm: %s. Nothing was scrapped." % code)
    try:
        plan = scrap_tote(g.conn, code, "api", g.user["id"], current_app.config["BATCHES_DIR"], current_app.config["INBOX_DIR"])
    except ValueError as e:
        return error(400, str(e))
    return jsonify(_scrap_json(plan))


@blueprint.route("/totes/<code>/checked", methods=["POST"])
@token_required
def tote_checked(code):
    code, err = _code(code)
    if err:
        return err
    with g.conn:
        db.mark_checked(g.conn, code, "api", g.user["id"])
    return "", 204


@blueprint.route("/relists")
@token_required
def relists():
    """Cancelled, returned or ended items not yet linked to their relisting: `pairs` the server matched by
    title (link each with /items/{sku}/relisted-as), and `unlinked`, the rest."""
    pairs, titles, rows = relist_candidates(g.conn)
    return jsonify({"pairs": [{"old": o, "new": n, "old_title": titles.get(o), "new_title": titles.get(n)} for o, n in pairs],
                    "unlinked": [_item_json(r) for r in rows]})


def _print_base():
    return config.LABEL_URL or request.host_url.rstrip("/")


@blueprint.route("/print/labels")
@token_required
def print_labels():
    """Tote labels as a printable page (?codes=A5,A6), the same as the website's, for the phone to print."""
    try:
        codes = list(dict.fromkeys(db.check_code(c) for c in re.split(r"[\s,+]+", request.args.get("codes", "")) if c.strip()))
    except ValueError as e:
        return error(400, str(e))
    if not codes:
        return error(400, "Say which totes, e.g. ?codes=A5,A6.")
    base = _print_base()
    return render_template("labels.html", labels=label_sheets(g.conn, codes, base), base=base,
                           label_url_set=bool(config.LABEL_URL), printing=True)


@blueprint.route("/print/stickers")
@token_required
def print_stickers():
    """SKU stickers as a printable page (?skus=MV-00920,MV-00921), the same as the website's."""
    skus = list(dict.fromkeys(_sku(x) for x in re.split(r"[\s,]+", request.args.get("skus", "")) if x.strip()))
    if not skus:
        return error(400, "Say which SKUs, e.g. ?skus=MV-00920.")
    made, unknown = sticker_sheets(g.conn, skus, _print_base())
    if unknown:
        return error(404, "Unknown SKU: %s." % ", ".join(unknown))
    return render_template("stickers.html", stickers=made, skus=" ".join(skus), printing=True)


@blueprint.route("/totes/consolidate", methods=["POST"])
@token_required
def totes_consolidate():
    """{"codes": ["B4", "C6"], "into": "B4"} (no `into` = the next free tote). Into a tote that has
    items in it only when it's one of `codes`, so nobody adds to a full tote by mistake."""
    body = _body()
    try:
        codes = list(dict.fromkeys(db.check_code(str(c)) for c in body.get("codes") or []))
        if len(codes) < 2:
            raise ValueError("List at least two totes to combine.")
        into = db.check_code(body["into"]) if body.get("into") else db.suggest_tote(g.conn, freeing=codes)
        if into not in codes and into in db.totes_in_use(g.conn):
            raise ValueError("%s already has items in it; list it with the others to add to it." % into)
        with g.conn:
            moved = db.consolidate(g.conn, codes, into, "api", g.user["id"])
    except ValueError as e:
        return error(400, str(e))
    return jsonify({"into": into, "moved": moved})


@blueprint.route("/totes/<code>/split", methods=["POST"])
@token_required
def tote_split(code):
    """{"plan": {"MV-00012": "C3", "MV-00015": "D1"}}: send items from this tote to others."""
    code, err = _code(code)
    if err:
        return err
    plan = _body().get("plan")
    if not isinstance(plan, dict) or not plan:
        return error(400, "Send a plan: which SKU goes to which tote.")
    try:
        plan = {_sku(str(k)): db.check_code(str(v)) for k, v in plan.items()}
        with g.conn:
            db.split(g.conn, code, {k: v for k, v in plan.items() if v != code}, "api", g.user["id"])
    except ValueError as e:
        return error(400, str(e))
    return jsonify({"moved": sum(1 for v in plan.values() if v != code)})


# --- shipping ---

@blueprint.route("/picklist")
@token_required
def picklist():
    """Sold items waiting to ship, in tote order; `?days=0` for only those due today, 1 for tomorrow too."""
    days = request.args.get("days", "")
    rows = orders.pick_list(g.conn, int(days) if days.isdigit() else None)
    return jsonify({"items": [{**dict(r), "late": orders.late(r)} for r in rows], "total": len(rows), "last_sync": _last_sync()})


@blueprint.route("/pack", methods=["POST"])
@token_required
def pack():
    """{"skus": [...] (or "sku"), "step": "LABEL_PRINTED" | "PACKAGED" | "SENT_TO_POST_OFFICE" | "BOUGHT",
    "box": "..."}. Only items waiting to ship change; the rest come back in `skipped`."""
    body = _body()
    try:
        skus = _sku_list(body["skus"]) if "skus" in body else [_sku(str(body.get("sku") or ""))]
        box = str(body.get("box") or "").strip()[:40] if body.get("step") == "PACKAGED" else None
        with g.conn:
            changed, skipped = ship(g.conn, skus, str(body.get("step") or ""), "api", g.user["id"], box=box or None)
    except ValueError as e:
        return error(400, str(e).rstrip(".") + ".")
    return jsonify({"changed": changed, "skipped": skipped})


def _last_sync():
    return g.conn.execute("SELECT MAX(at) FROM events WHERE actor = 'sync'").fetchone()[0]


# --- eBay (read only: these fetch from eBay and change only our records) ---

@blueprint.route("/sync/orders", methods=["POST"])
@token_required
def sync_orders():
    """Fetch new orders from eBay. New sales lower an item's units left; at 0 it's BOUGHT. Then items
    whose listing ended unsold on eBay become ENDED (`ended`; `ended_error` if that check failed), and USPS
    tracking moves shipped items on (`tracking`: counts, or null without USPS keys; `tracking_error`)."""
    try:
        counts = sync_ebay(g.conn, g.user["id"])
    except (ebay_api.EbayError, SystemExit) as e:
        return error(502, "Couldn't get orders from eBay: %s" % e, "ebay_error")
    return jsonify({"orders": counts["orders"], "new_sales": counts["new_lines"], "changes": [
        {"sku": sku, "from": before, "to": after, "title": title} for sku, before, after, title in counts["changes"]],
        "ended": [{"sku": sku, "title": title} for sku, title in counts["ended"]], "ended_error": counts["ended_error"],
        "tracking": {"sent": len(counts["tracking"]["sent"]), "delivered": len(counts["tracking"]["delivered"])}
        if counts["tracking"] else None, "tracking_error": counts["tracking_error"]})


@blueprint.route("/sync/listings", methods=["POST"])
@token_required
def sync_listings():
    """Compare our LISTED items with eBay's live listings. Changes nothing: to act on it, end items
    with /items/bulk (status ENDED) and fix units left with /listings/quantities."""
    try:
        active = trading.active_listings()
    except (ebay_api.EbayError, SystemExit) as e:
        return error(502, "Couldn't get listings from eBay: %s" % e, "ebay_error")
    d = trading.compare(g.conn, active)
    with g.conn:
        db.log_event(g.conn, "listings", "check", "checked", "api", g.user["id"], data={
            "live": d["live"], "not_live": len(d["not_live"]), "unknown": len(d["unknown"]), "quantity": len(d["quantity"])})
    if not d["live"] and d["listed"]:
        return error(502, "eBay returned no live listings at all, which can't be right. Try again later.", "ebay_error")
    return jsonify({"live": d["live"], "listed": d["listed"], "not_live": [dict(r) for r in d["not_live"]],
                    "unknown": [dict(a) for a in d["unknown"]],
                    "quantity": [{**dict(r), "ebay_quantity": q} for r, q in d["quantity"]]})


@blueprint.route("/listings/quantities", methods=["POST"])
@token_required
def listings_quantities():
    """{"quantities": {"MV-00123": 2}}: take eBay's units left for listed items. Our records only; all or nothing."""
    quantities = _body().get("quantities")
    if not isinstance(quantities, dict) or not quantities:
        return error(400, "Send quantities: units left per SKU.")
    changed = 0
    try:
        with g.conn:
            for sku, qty in quantities.items():
                sku = _sku(str(sku))
                if not isinstance(qty, int) or isinstance(qty, bool) or qty < 0:
                    raise ValueError("Units left for %s must be a whole number." % sku)
                row = g.conn.execute("SELECT status FROM items WHERE sku = ?", (sku,)).fetchone()
                if row is None or row["status"] != "LISTED":
                    raise ValueError("%s isn't listed." % sku)
                changed += db.set_quantity(g.conn, sku, qty, "api", g.user["id"], note="eBay's count (listing check)")
    except ValueError as e:
        return error(400, "%s Nothing was changed." % e)
    return jsonify({"changed": changed})


# --- reports and people ---

def _plain(value):
    """Database rows and tuples as plain JSON values."""
    if hasattr(value, "keys"):
        return {k: _plain(value[k]) for k in value.keys()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


@blueprint.route("/home")
@token_required
def home():
    """What the home page shows: the attention list, counts by status, what's due to ship, today's work.
    Each attention entry names the list to open (`list`) and its filters, e.g. items with status MISSING."""
    counts = dict(g.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall())
    to_ship = orders.pick_list(g.conn)
    today = datetime.date.today().isoformat()
    return jsonify({
        "attention": [{"key": k, "count": n, "what": what, "list": ep, "filters": args}
                      for k, n, what, (ep, args) in attention(g.conn, current_app.config["DB_PATH"])],
        "counts": {st: counts[st] for st in db.STATUSES if counts.get(st)},
        "to_ship": len(to_ship),
        "overdue": [r["sku"] for r in to_ship if orders.late(r)],
        "due_today": [r["sku"] for r in to_ship if r["order_status"] == "unshipped" and r["ship_by"] == today],
        "today": [{"label": label, "count": n} for n, label in sales.today_counts(g.conn)],
        "last_sync": _last_sync(),
    })


@blueprint.route("/checks")
@token_required
def checks():
    """Records that look wrong (each check with up to 100 items), and when the listing check last ran."""
    found = data_checks(g.conn)
    return jsonify({
        "checks": [{"what": what, "why": why, "items": [{"sku": r[0], "title": r[1], "detail": r[2]} for r in rows]}
                   for what, why, rows in found],
        "last_listing_check": g.conn.execute(
            "SELECT MAX(at) FROM events WHERE entity = 'listings' AND action = 'checked'").fetchone()[0],
    })


@blueprint.route("/sales")
@token_required
def sales_report():
    return jsonify(_plain({"summary": sales.summary(g.conn), "months": sales.by_month(g.conn),
                           "bands": sales.price_bands(g.conn), "active": sales.active(g.conn)}))


@blueprint.route("/activity")
@token_required
def activity():
    """Events, newest first: `who` (a name, or "(none)"), `action`, `q` (a SKU or tote code), limit/offset."""
    limit, offset = _page()
    rows = activity_rows(g.conn, request.args.get("who", ""), request.args.get("action", ""),
                         request.args.get("q", "").strip().upper(), limit, offset)
    return jsonify({"events": [{**dict(r), "data": _parse_json(r["data"])} for r in rows],
                    "people": _plain(sales.by_user(g.conn))})


@blueprint.route("/users")
@token_required
def users():
    return jsonify({"users": [{"id": r["id"], "name": r["name"], "role": r["role"], "active": bool(r["active"]),
                               "last_in": r["last_in"], "changes": r["changes"]} for r in g.conn.execute(USERS_SQL)],
                    "roles": list(db.ROLES)})


@blueprint.route("/users", methods=["POST"])
@token_required
def users_change():
    """Admins only: {"action": "add" | "password" | "disable" | "enable" | "role", "name", "role", "password"}."""
    if g.user["role"] != "admin":
        return error(403, "Only admins can change people.")
    try:
        with g.conn:
            done, own_hash = change_user(g.conn, _body(), g.user, "api")
            if own_hash:  # keep this device signed in; every other sign-in ends
                g.conn.execute("UPDATE api_tokens SET password_mark = ? WHERE id = ?", (_password_mark(own_hash), g.token_id))
    except ValueError as e:
        return error(400, str(e))
    return jsonify({"done": done})


# --- capture (the camera flow) ---

def _batch_json(conn, batch_id):
    b = capture.batch_row(conn, batch_id)
    return {"id": b["id"], "name": b["name"], "tote": b["tote"], "source": b["source"], "created_at": b["created_at"],
            "finished_at": b["finished_at"], "note": capture.batch_note(b), "items": [
                {**i, "photos": [{"file": p, "url": url_for("api.photo", batch=b["name"], filename=p)} for p in i["photos"]]}
                for i in capture.items(conn, batch_id)]}


def _capture_call(fn, *args, **kwargs):
    """Run a capture change in a transaction; turn its refusals into API errors."""
    try:
        with g.conn:
            return fn(g.conn, *args, **kwargs), None
    except LookupError as e:
        return None, error(404, str(e.args[0]))
    except ValueError as e:  # CaptureError, and a bad tote code
        return None, error(400, str(e))


@blueprint.route("/batches", methods=["POST"])
@token_required
def batch_start():
    batch_id, err = _capture_call(capture.start_batch, _body().get("tote"), g.user["id"], batches_dir=g.batches_dir)
    return err or (jsonify({"batch": _batch_json(g.conn, batch_id)}), 201)


@blueprint.route("/batches")
@token_required
def batch_list():
    """Batches shot in the app, newest first; `?open=1` for ones still being shot."""
    sql = ("SELECT b.id FROM batches b WHERE b.source = 'app'"
           + (" AND b.finished_at IS NULL" if request.args.get("open") else "") + " ORDER BY b.id DESC LIMIT 100")
    return jsonify({"batches": [_batch_json(g.conn, r["id"]) for r in g.conn.execute(sql)]})


@blueprint.route("/batches/<int:batch_id>")
@token_required
def batch_get(batch_id):
    try:
        return jsonify({"batch": _batch_json(g.conn, batch_id)})
    except LookupError as e:
        return error(404, str(e))


@blueprint.route("/batches/<int:batch_id>", methods=["PATCH"])
@token_required
def batch_update(batch_id):
    """{"note": {"tags": [...], "text": "..."}}: the tote note, for every item in the batch (an item's own
    note wins where they disagree). Read when items are drafted; already drafted items keep their draft."""
    note = _body().get("note")
    if note is None:
        return error(400, "Send the tote note.")
    _, err = _capture_call(capture.set_batch_note, batch_id, note, g.user["id"])
    return err or jsonify({"batch": _batch_json(g.conn, batch_id)})


@blueprint.route("/batches/<int:batch_id>/items", methods=["POST"])
@token_required
def capture_new_item(batch_id):
    sku, err = _capture_call(capture.new_item, batch_id, g.user["id"])
    return err or (jsonify({"sku": sku, "batch": _batch_json(g.conn, batch_id)}), 201)


@blueprint.route("/batches/<int:batch_id>/items/<sku>", methods=["PATCH"])
@token_required
def capture_update_item(batch_id, sku):
    body = _body()
    _, err = _capture_call(capture.update_item, batch_id, _sku(sku), g.user["id"],
                           note=body.get("note"), photos=body.get("photos"))
    return err or jsonify({"batch": _batch_json(g.conn, batch_id)})


def _may_delete():
    if g.user["role"] not in ("admin", "lister"):
        return error(403, "Only admins and listers can delete items and batches.")
    return None


def _deleted_json(plan):
    return {"deleted": [r["sku"] for r in plan["items"]], "kept": [{"sku": r["sku"], "why": why} for r, why in plan["kept"]],
            "batch_deleted": bool(plan["batches"])}


def _scrap_call(fn, *args):
    try:
        return fn(g.conn, *args, "api", g.user["id"], g.batches_dir, current_app.config["INBOX_DIR"]), None
    except LookupError as e:
        return None, error(404, str(e.args[0]))
    except ValueError as e:
        return None, error(400, str(e))


@blueprint.route("/batches/<int:batch_id>/items/<sku>", methods=["DELETE"])
@token_required
def capture_delete_item(batch_id, sku):
    """Delete an item started by mistake, with its photos. Its SKU isn't reused."""
    sku = _sku(sku)
    if not g.conn.execute("SELECT 1 FROM drafts WHERE sku = ? AND batch_id = ?", (sku, batch_id)).fetchone():
        return error(404, "%s isn't in that batch." % sku)
    _, err = _scrap_call(scrap_item, sku)
    return err or ("", 204)


@blueprint.route("/batches/<int:batch_id>", methods=["DELETE"])
@token_required
def batch_delete(batch_id):
    """Delete a batch (a tote's shoot): its never-listed items with drafts and photos, then the batch.
    Published items stay. Listers and admins. -> {"deleted": [SKUs], "kept": [{"sku", "why"}], "batch_deleted"}"""
    denied = _may_delete()
    if denied:
        return denied
    plan, err = _scrap_call(scrap_batch, batch_id)
    return err or jsonify(_deleted_json(plan))


@blueprint.route("/drafts/batches/<name>", methods=["DELETE"])
@token_required
def drafts_batch_delete(name):
    """The same as DELETE /batches/{id}, by the batch's name (as the drafts list gives it)."""
    denied = _may_delete()
    if denied:
        return denied
    row = g.conn.execute("SELECT id FROM batches WHERE name = ?", (name,)).fetchone()
    if row is None:
        return error(404, "No batch %s." % name)
    plan, err = _scrap_call(scrap_batch, row["id"])
    return err or jsonify(_deleted_json(plan))


@blueprint.route("/drafts/<sku>", methods=["DELETE"])
@token_required
def draft_delete(sku):
    """Delete one never-listed item and its draft and photos. Listers and admins."""
    denied = _may_delete()
    if denied:
        return denied
    _, err = _scrap_call(scrap_item, _sku(sku))
    return err or ("", 204)


@blueprint.route("/batches/<int:batch_id>/items/<sku>/photos/<client_id>", methods=["PUT"])
@token_required
def capture_photo(batch_id, sku, client_id):
    """The photo is the request body (Content-Type image/jpeg or image/png), or a
    multipart field named `photo`. Sending the same client_id again is harmless."""
    upload = request.files.get("photo")
    content_type, data = (upload.mimetype, upload.read()) if upload else (request.content_type, request.get_data())
    result, err = _capture_call(capture.add_photo, batch_id, _sku(sku), client_id, content_type, data, g.user["id"],
                                 batches_dir=g.batches_dir)
    if err:
        return err
    filename, added = result
    return jsonify({"file": filename, "added": added}), 201 if added else 200


@blueprint.route("/batches/<int:batch_id>/items/<sku>/photos/<client_id>", methods=["DELETE"])
@token_required
def capture_delete_photo(batch_id, sku, client_id):
    _, err = _capture_call(capture.delete_photo, batch_id, _sku(sku), client_id, g.user["id"],
                           batches_dir=g.batches_dir)
    return err or ("", 204)


@blueprint.route("/batches/<int:batch_id>/finish", methods=["POST"])
@token_required
def capture_finish(batch_id):
    _, err = _capture_call(capture.finish_batch, batch_id, g.user["id"])
    return err or jsonify({"batch": _batch_json(g.conn, batch_id)})


@blueprint.route("/note-tags")
@token_required
def note_tags():
    """Quick choices for an item's note: this person's most used first, then the standard list."""
    return jsonify({"recent": capture.recent_tags(g.conn, g.user["id"]), "standard": capture.NOTE_TAGS})


@blueprint.route("/photos/<batch>/<filename>")
@token_required
def photo(batch, filename):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", batch):
        return error(404, "No such photo.")
    return send_from_directory(os.path.join(g.batches_dir, batch, "photos"), filename)



# --- drafting with Claude (background jobs) ---

@blueprint.route("/batches/drafts", methods=["POST"])
@token_required
def drafts_start():
    """{"batches": [41, 42], "model": "opus"}: draft every undrafted item in these finished batches with
    Claude, in the background. About $0.10 an item with Opus. Listers and admins only."""
    if g.user["role"] not in ("admin", "lister"):
        return error(403, "Only admins and listers can create drafts.")
    body = _body()
    ids = body.get("batches")
    if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return error(400, "Send batches as a list of batch IDs.")
    try:
        with g.conn:
            job_id, empty = jobs.start_drafts(g.conn, ids, g.user["id"], body.get("model"))
    except LookupError as e:
        return error(404, str(e))
    except ValueError as e:
        return error(400, str(e))
    args = (current_app.config["DB_PATH"], job_id, g.batches_dir)
    if current_app.config.get("JOBS_INLINE"):  # tests: run it now, with Claude faked
        jobs.run(*args)
    else:
        threading.Thread(target=jobs.run, args=args, daemon=True, name="job-%d" % job_id).start()
    job = jobs.get(g.conn, job_id)
    return jsonify({"job": job, "no_photos": empty,
                    "estimate_usd": jobs.estimate(job["params"]["model"], job["total"])}), 202


@blueprint.route("/jobs/<int:job_id>")
@token_required
def job_get(job_id):
    """Progress: status (queued, running, done, failed or interrupted), done of total, errors, cost so far.
    An interrupted job is finished by starting the same batches again; drafted items are skipped."""
    try:
        return jsonify({"job": jobs.get(g.conn, job_id)})
    except LookupError as e:
        return error(404, str(e))


@blueprint.route("/jobs")
@token_required
def job_list():
    rows = g.conn.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 20").fetchall()
    return jsonify({"jobs": [jobs.get(g.conn, r["id"]) for r in rows]})



# --- reviewing drafts (the website's Drafts pages) ---

DRAFT_TEXT = ("title", "condition_description", "category_id", "description", "comp_query")
PACKAGE = ("weight_oz", "length_in", "width_in", "height_in")


def _draft_json(batch, item):
    data = {k: v for k, v in item.items() if not k.startswith("_")}
    return {"sku": item["sku"], "batch": batch, "version": item["_version"], "state": draft_state(item),
            "problems": problems(item), "draft": data, "conditions": [{"value": v, "label": l} for v, l in CONDITIONS],
            "photos": [{"file": p, "url": url_for("api.photo", batch=batch, filename=p)} for p in item.get("photos", [])]}


def apply_draft(item, body):
    """Copy the fields present in a JSON body into the draft, checking each. Returns the changed names."""
    new = {}
    for key in DRAFT_TEXT:
        if key in body:
            new[key] = str(body[key] or "").replace("\r\n", "\n").strip()
    if "title" in new and len(new["title"]) > TITLE_MAX:
        raise ValueError("The title must be at most %d characters." % TITLE_MAX)
    if "price" in body:
        new["price"] = _float(body["price"])
        if new["price"] is None or new["price"] <= 0:
            raise ValueError("Price must be a number above 0.")
        new["price"] = round(new["price"], 2)
    if "condition" in body:
        if body["condition"] not in dict(CONDITIONS):
            raise ValueError("Unknown condition %s." % body["condition"])
        new["condition"] = body["condition"]
    if "aspects" in body:
        aspects = body["aspects"]
        if not isinstance(aspects, dict) or not all(isinstance(v, list) for v in aspects.values()):
            raise ValueError("Aspects are {name: [values]}.")
        new["aspects"] = {str(k).strip(): [str(v).strip() for v in vs if str(v).strip()]
                          for k, vs in aspects.items() if str(k).strip()}
        new["aspects"] = {k: v for k, v in new["aspects"].items() if v}
    if "needs_check" in body:
        if not isinstance(body["needs_check"], list):
            raise ValueError("needs_check is a list of questions.")
        new["needs_check"] = [str(q).strip() for q in body["needs_check"] if str(q).strip()]
    if "package" in body:
        if not isinstance(body["package"], dict):
            raise ValueError("package is {weight_oz, length_in, width_in, height_in}.")
        new["package"] = dict(item.get("package") or {})
        for k in PACKAGE:
            if k in body["package"]:
                value = _float(body["package"][k])
                if value is None or value <= 0:
                    raise ValueError("%s must be a number above 0." % k)
                new["package"][k] = value
    if "skip" in body:
        new["skip"] = str(body["skip"] or "").strip() or None
    if "quantity" in body:
        quantity = draft_quantity(body["quantity"])
        if quantity != (item.get("quantity") or 1):  # a draft without one counts as 1
            new["quantity"] = quantity
    changed = []
    for key, value in new.items():
        if value in (None, "") and key in ("skip", "comp_query"):
            if item.pop(key, None) is not None:
                changed.append(key)
        elif item.get(key) != value:
            item[key] = value
            changed.append(key)
    if "title" in changed:
        item.pop("title_trimmed_from", None)  # a person has looked at the title since it was cut
    return changed


def _load_draft(sku):
    batch, item = drafts.get(g.conn, _sku(sku))
    if item is None:
        return None, None, error(404, "No draft for %s." % _sku(sku))
    return batch, item, None


@blueprint.route("/drafts")
@token_required
def drafts_list():
    """Every batch with drafts, newest first, with counts: ready, needs work, published, skipped."""
    return jsonify({"batches": draft_batches(g.conn)})


@blueprint.route("/drafts/batches/<name>")
@token_required
def drafts_batch(name):
    """One batch's drafts in order, each with its state, problems, title, price and first photo."""
    loaded = drafts.load(g.conn, name)
    if loaded is None:
        return error(404, "No drafts in batch %s." % name)
    return jsonify({"name": name, "tote": loaded["tote"], "items": [
        {"sku": i["sku"], "title": i.get("title"), "price": i.get("price"), "quantity": i.get("quantity") or 1,
         "state": draft_state(i),
         "problems": problems(i),
         "photo": url_for("api.photo", batch=name, filename=i["photos"][0]) if i.get("photos") else None}
        for i in loaded["items"]]})


@blueprint.route("/drafts/<sku>/comps", methods=["POST"])
@token_required
def draft_comps(sku):
    """Update the price estimate: similar live listings on eBay (read only), saved on the draft."""
    batch, item, err = _load_draft(sku)
    if err:
        return err
    messages = []
    try:
        comps.refresh_active(g.conn, batch, {item["sku"]}, log=messages.append, user=g.user["id"], actor="api")
    except (ebay_api.EbayError, SystemExit) as e:
        return error(502, "Couldn't get comps: %s" % e, "ebay_error")
    batch, item = drafts.get(g.conn, item["sku"])
    return jsonify(_draft_json(batch, item))


@blueprint.route("/drafts/<sku>")
@token_required
def draft_get(sku):
    batch, item, err = _load_draft(sku)
    return err or jsonify(_draft_json(batch, item))


@blueprint.route("/drafts/<sku>", methods=["PATCH"])
@token_required
def draft_edit(sku):
    """Change any of a draft's fields. Send the `version` you loaded: if someone saved it since,
    the reply is 409 with their version, and nothing is overwritten."""
    batch, item, err = _load_draft(sku)
    if err:
        return err
    if item.get("published", {}).get(config.ENV):
        return error(409, "Already published; change it on eBay instead.", "conflict")
    body = _body()
    version = body.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        return error(400, "Send the draft's version.")
    try:
        changed = apply_draft(item, body)
    except ValueError as e:
        return error(400, str(e))
    if changed:
        try:
            with g.conn:
                drafts.save(g.conn, item, "api", g.user["id"], changed=changed, version=version)
        except drafts.Conflict:
            batch, theirs = drafts.get(g.conn, item["sku"])
            reply = jsonify({"error": {"code": "conflict", "message": "Someone saved this draft while you were "
                                       "editing it, so your changes weren't saved."}, "current": _draft_json(batch, theirs)})
            return reply, 409
    batch, item = drafts.get(g.conn, item["sku"])
    return jsonify({**_draft_json(batch, item), "changed": changed})


@blueprint.route("/drafts/<sku>/answers", methods=["POST"])
@token_required
def draft_answers(sku):
    """{"version", "answers": [{"question", "answer"}]}: answers to the draft's open questions go to
    Claude (a few cents; listers and admins only), which rewrites the draft to match. Questions must be
    from needs_check as loaded; answered ones close. 409 with the current draft if someone saved since."""
    if g.user["role"] not in ("admin", "lister"):
        return error(403, "Only admins and listers can apply answers.")
    batch, item, err = _load_draft(sku)
    if err:
        return err
    body = _body()
    version = body.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        return error(400, "Send the draft's version.")
    raw = body.get("answers")
    if not isinstance(raw, list) or not all(isinstance(a, dict) for a in raw):
        return error(400, "answers is a list of {question, answer}.")
    try:
        changed, summary = answer_questions(g.conn, item, [(str(a.get("question") or ""), str(a.get("answer") or ""))
                                                           for a in raw], "api", g.user["id"], version=version)
    except ValueError as e:
        return error(400, str(e))
    except drafts.Conflict:
        batch, theirs = drafts.get(g.conn, item["sku"])
        return jsonify({"error": {"code": "conflict", "message": "Someone saved this draft while you were answering, "
                                  "so nothing changed."}, "current": _draft_json(batch, theirs)}), 409
    batch, item = drafts.get(g.conn, item["sku"])
    return jsonify({**_draft_json(batch, item), "changed": changed, "summary": summary})


@blueprint.route("/drafts/<sku>/skip", methods=["POST"])
@token_required
def draft_skip(sku):
    """{"version", "questions": [...]} (or "all": true): close open questions without answering. Free (no
    Claude), and a skipped question is never asked again. 409 with the current draft if someone saved since."""
    batch, item, err = _load_draft(sku)
    if err:
        return err
    body = _body()
    version = body.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        return error(400, "Send the draft's version.")
    chosen = list(item.get("needs_check") or []) if body.get("all") is True else body.get("questions")
    if not isinstance(chosen, list) or not all(isinstance(q, str) for q in chosen):
        return error(400, "questions is a list of the questions to skip.")
    try:
        skip_questions(g.conn, item, chosen, "api", g.user["id"], version=version)
    except ValueError as e:
        return error(400, str(e))
    except drafts.Conflict:
        batch, theirs = drafts.get(g.conn, item["sku"])
        return jsonify({"error": {"code": "conflict", "message": "Someone saved this draft meanwhile, so nothing "
                                  "was skipped."}, "current": _draft_json(batch, theirs)}), 409
    batch, item = drafts.get(g.conn, item["sku"])
    return jsonify(_draft_json(batch, item))


@blueprint.route("/drafts/publish", methods=["POST"])
@token_required
def drafts_publish():
    """{"skus": [...], "retry": false}: list ready drafts on eBay. Listers and admins only. Drafts that aren't
    ready are left out with the reasons (`not_ready`); drafts eBay refuses are noted on the draft and listed in
    `refused` with eBay's reason, and the rest still go. Trouble that would fail them all (read-only mode,
    sign-in, an eBay outage) stops the run: 502 with the error. `retry` (one draft, from its own screen)
    sends a draft again despite eBay's last refusal."""
    if g.user["role"] not in ("admin", "lister"):
        return error(403, "Only admins and listers can publish.")
    try:
        skus = list(dict.fromkeys(_sku(str(s)) for s in _body().get("skus") or []))
    except TypeError:
        skus = []
    if not skus:
        return error(400, "Send the SKUs to publish.")
    retry = _body().get("retry") is True  # one draft from its own screen: try again despite eBay's last refusal
    by_batch, blocked = {}, {}
    for sku in skus:
        batch, item = drafts.get(g.conn, sku)
        if item is None:
            blocked[sku] = ["No draft"]
        elif draft_state(item, retry) != "ready":
            blocked[sku] = problems(item, retry) or [draft_state(item, retry)]
        else:
            by_batch.setdefault(batch, set()).add(sku)
    messages, refused, failed = [], {}, None
    for batch, batch_skus in by_batch.items():
        try:
            refused.update(listings.publish(g.conn, batch, batch_skus, user=g.user["id"], actor="api", log=messages.append) or {})
        except (ebay_api.EbayError, SystemExit) as e:
            failed = e
            break
    messages = [m for m in messages if ": uploading " not in m]  # progress lines, not news
    reply = {"messages": messages, "not_ready": blocked, "refused": refused}
    if failed is not None:
        code = "read_only" if isinstance(failed, ebay_api.ReadOnly) else "ebay_error"
        return jsonify({**reply, "error": {"code": code, "message": "Not published: %s" % failed}}), 502
    return jsonify(reply)
