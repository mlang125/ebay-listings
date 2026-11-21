"""What the carrier says about our shipments: USPS tracking moves items past "label printed".

eBay knows a label was bought (it then calls the order shipped) but not whether the package ever left.
USPS does: its first real scan (accepted, picked up, in transit) makes the item SENT_TO_POST_OFFICE, and
delivery makes it DELIVERED. "Label created" and "awaiting item" events don't count as scans. Other carriers
are left to a person ("Dropped off" on the pick list).

The USPS API keys (from a free USPS developer app, developers.usps.com) live in the Keychain:
  security add-generic-password -U -s ebay-listings -a usps-client-id -w
  security add-generic-password -U -s ebay-listings -a usps-client-secret -w
Without them nothing is checked. Tracking only reads; it changes nothing at USPS or eBay.
"""

import datetime
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import db, keychain

BASE = "https://apis.usps.com"
CHECK_EVERY = datetime.timedelta(hours=2)  # per shipment; packages don't move faster than this matters
MAX_PER_RUN = 60                           # a sync stays quick; the rest wait for the next one
# Statuses that mean USPS doesn't have the package yet.
NOT_YET = ("label created", "pre-shipment", "awaiting item", "shipping label", "pre shipment")
_token = {"value": None, "expires": 0.0}


def configured():
    return bool(keychain.get("usps-client-id") and keychain.get("usps-client-secret"))


def _request(method, path, body=None, token=None):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError("USPS answered %s: %s" % (e.code, e.read().decode()[:300]))
    except urllib.error.URLError as e:
        raise RuntimeError("Couldn't reach USPS: %s" % e.reason)


def _access_token():
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    reply = _request("POST", "/oauth2/v3/token", {"grant_type": "client_credentials",
                                                  "client_id": keychain.get("usps-client-id"),
                                                  "client_secret": keychain.get("usps-client-secret")})
    _token.update(value=reply["access_token"], expires=time.time() + int(reply.get("expires_in") or 3600))
    return _token["value"]


def _fetch(tracking_number):
    """USPS's tracking record for one number."""
    return _request("GET", "/tracking/v3/tracking/%s?expand=DETAIL" % urllib.parse.quote(tracking_number),
                    token=_access_token())


def _event_time(e):
    return (e.get("eventTimestamp") or "")[:19] or None


def read(record):
    """A USPS tracking record as {"status", "status_at", "scanned_at", "delivered_at"}; times are ISO, or None."""
    events = record.get("trackingEvents") or []
    category = (record.get("statusCategory") or "").lower()
    status = record.get("status") or record.get("statusSummary") or record.get("statusCategory") or ""

    def real(e):
        words = (e.get("eventType") or e.get("event") or "").lower()
        return words and not any(n in words for n in NOT_YET)
    scans = sorted(_event_time(e) for e in events if real(e) and _event_time(e))
    delivered = [_event_time(e) for e in events if "delivered" in (e.get("eventType") or e.get("event") or "").lower()
                 and "not delivered" not in (e.get("eventType") or "").lower()]
    is_delivered = category == "delivered" or bool(delivered)
    is_scanned = is_delivered or bool(scans) or (category and not any(n in category for n in NOT_YET))
    latest = max((_event_time(e) for e in events if _event_time(e)), default=None)
    return {"status": status[:120] or None, "status_at": latest,
            "scanned_at": (scans[0] if scans else latest) if is_scanned else None,
            "delivered_at": (max(d for d in delivered if d) if any(delivered) else latest) if is_delivered else None}


def _advance(conn, order_id, status, data, user):
    from . import orders  # imported here: orders imports nothing from tracking
    for (sku,) in conn.execute("SELECT sku FROM order_lines WHERE order_id = ?", (order_id,)).fetchall():
        before = conn.execute("SELECT status FROM items WHERE sku = ?", (sku,)).fetchone()
        if before and before["status"] in ("BOUGHT", "LABEL_PRINTED", "PACKAGED", "SENT_TO_POST_OFFICE"):
            orders._advance(conn, sku, status, data, user)


def due(conn, now=None):
    """USPS shipments worth asking about: not delivered, items not settled, not checked in the last while."""
    cutoff = ((now or datetime.datetime.now()) - CHECK_EVERY).isoformat(timespec="seconds")
    return conn.execute(
        "SELECT DISTINCT s.* FROM shipments s JOIN order_lines ol ON ol.order_id = s.order_id JOIN items i ON i.sku = ol.sku"
        " WHERE s.delivered_at IS NULL AND upper(coalesce(s.carrier, '')) LIKE 'USPS%'"
        " AND i.status IN ('BOUGHT', 'LABEL_PRINTED', 'PACKAGED', 'SENT_TO_POST_OFFICE')"
        " AND (s.checked_at IS NULL OR s.checked_at < ?) ORDER BY s.checked_at IS NOT NULL, s.checked_at LIMIT ?",
        (cutoff, MAX_PER_RUN)).fetchall()


def check(conn, user=None, fetch=None):
    """Ask USPS about due shipments and move their items on. Returns {"checked", "sent", "delivered", "errors"}.
    `fetch` replaces the USPS call in tests."""
    fetch = fetch or _fetch
    counts = {"checked": 0, "sent": [], "delivered": [], "errors": []}
    for s in due(conn):
        try:
            found = read(fetch(s["tracking_number"]))
        except (RuntimeError, KeyError, ValueError) as e:
            counts["errors"].append("%s: %s" % (s["tracking_number"], e))
            if len(counts["errors"]) >= 3:
                break  # USPS is down or the keys are wrong: stop asking
            continue
        counts["checked"] += 1
        data = {"tracking": s["tracking_number"], "carrier_status": found["status"]}
        with conn:
            conn.execute("UPDATE shipments SET status = ?, status_at = ?, scanned_at = coalesce(scanned_at, ?),"
                         " delivered_at = coalesce(delivered_at, ?), checked_at = ? WHERE id = ?",
                         (found["status"], found["status_at"], found["scanned_at"], found["delivered_at"], db.now(), s["id"]))
            if found["delivered_at"]:
                _advance(conn, s["order_id"], "DELIVERED", data, user)
                counts["delivered"].append(s["tracking_number"])
            elif found["scanned_at"]:
                _advance(conn, s["order_id"], "SENT_TO_POST_OFFICE", data, user)
                counts["sent"].append(s["tracking_number"])
    if counts["checked"] or counts["errors"]:
        with conn:
            db.log_event(conn, "shipments", "tracking", "tracked", "sync", user, data={
                "checked": counts["checked"], "sent": len(counts["sent"]), "delivered": len(counts["delivered"]),
                "errors": len(counts["errors"])})
    return counts
