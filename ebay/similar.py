"""Listings on eBay like one of ours, by its photo or by its title, for pricing at a glance.

Only listings for sale now (eBay keeps sold prices out of its API), with item price plus the cheapest
shipping. The "open on eBay" link goes to the website's sold listings for the same words instead,
so the popup and the website give both sides. eBay's own image-search pages can't be linked to (their
address only works in the browser that uploaded the photo), so a photo search links to the words of
its closest match. Reads only; results are kept for a while so reopening the popup costs nothing.
"""

import re
import statistics
import time
import urllib.parse

from . import drafts, images, lookup

LIMIT = 50
QUERY_WORDS = 8  # eBay finds little for a full 80-character title; the first words carry the item
KEEP_SECONDS = 30 * 60
_cache = {}


def query_words(title):
    """A shorter search from a title: its first few words, without punctuation eBay would trip on."""
    words = re.sub(r"[^\w'&/.-]+", " ", title or "").split()
    return " ".join(words[:QUERY_WORDS])


def sold_url(query):
    """eBay's website: sold listings for these words, most recent first."""
    return "https://www.ebay.com/sch/i.html?" + urllib.parse.urlencode(
        {"_nkw": query, "LH_Sold": "1", "LH_Complete": "1", "_sop": "13"})


def summary(rows):
    totals = sorted(r["total"] for r in rows if r["total"] is not None)
    if not totals:
        return {"count": 0}
    return {"count": len(totals), "median": round(statistics.median(totals), 2), "low": totals[0], "high": totals[-1]}


def _row(m):
    total = m["price"] + (m["shipping"] or 0) if m["price"] is not None else None
    return {"title": m["title"], "price": m["price"], "shipping": m["shipping"], "total": total,
            "condition": m.get("condition"), "url": m.get("url"), "listing_id": m.get("listing_id"),
            "image": images.sized(m.get("image"), 140)}


def find(conn, sku, by, batches_dir=None):
    """{"by", "query", "rows", "summary", "web_url", "error"} for one of our items. `by` is "image" or "title".
    Our own listings are left out."""
    key = (sku, by)
    if key in _cache and time.time() - _cache[key][0] < KEEP_SECONDS:
        return _cache[key][1]
    item = conn.execute("SELECT title FROM items WHERE sku = ?", (sku,)).fetchone()
    title = item["title"] if item else None
    if not title:
        title = (drafts.get(conn, sku)[1] or {}).get("title")
    ours = {r[0] for r in conn.execute("SELECT listing_id FROM listings")}
    out = {"by": by, "query": None, "rows": [], "summary": {"count": 0}, "web_url": None, "error": None}
    try:
        if by == "image":
            source = images.search_source(conn, sku, batches_dir)
            if source is None:
                out["error"] = "This item has no photo to search with yet."
                return out
            matches = lookup.by_image(source, LIMIT)
        else:
            out["query"] = query_words(title)
            if not out["query"]:
                out["error"] = "This item has no title to search with yet."
                return out
            matches = lookup.by_words(out["query"], LIMIT)
    except Exception as e:
        out["error"] = "eBay search didn't work: %s" % str(e)[:200]
        return out  # not kept: try again next time
    out["rows"] = [_row(m) for m in matches if m.get("listing_id") not in ours]
    out["summary"] = summary(out["rows"])
    if by == "image":
        out["query"] = query_words(out["rows"][0]["title"]) if out["rows"] else query_words(title)
    out["web_url"] = sold_url(out["query"]) if out["query"] else None
    _cache[key] = (time.time(), out)
    return out
