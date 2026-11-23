"""Find an item on eBay from its photo, before Claude drafts it.

eBay's Browse API image search returns live listings that look like the photo. When several are the same
product, they tell Claude the brand, name and model a person would otherwise have to look up, the words
other sellers use in their titles, the category, and what similar ones are asking (asking prices of active
listings, not sales). The first photo works best when it's a clear front shot: side and inside shots
mostly find look-alikes.

These calls only search and read; they change nothing on eBay. They use an application token (the app's
own keys, no seller sign-in) and are free, within eBay's daily call limit.
"""

import base64
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

from PIL import Image, ImageOps

from . import auth, config

SEARCH_EDGE = 1000  # pixels on the long edge: plenty for matching, quick to send
MATCHES = 10        # listings kept from the search
DETAILED = 3        # of those, how many get their item specifics read
_token = {"value": None, "expires": 0.0}


# Calculated shipping needs a buyer's location; without one eBay leaves most shipping costs out. A buyer in the
# middle of the country (Kansas City) gives a fair average.
BUYER_LOCATION = "contextualLocation=" + urllib.parse.quote("country=US,zip=64101")


def app_token():
    """An application token for eBay's buying APIs, reused until shortly before it expires."""
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]
    reply = auth._token_request({"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
    _token.update(value=reply["access_token"], expires=time.time() + int(reply.get("expires_in", 7200)))
    return _token["value"]


def _browse(method, path, body=None):
    """One Browse API request (a search or a read; never anything that changes eBay)."""
    req = urllib.request.Request(
        config.app()["api_base"] + "/buy/browse/v1" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + app_token(), "Content-Type": "application/json",
                 "Accept": "application/json", "X-EBAY-C-MARKETPLACE-ID": config.MARKETPLACE_ID,
                 "X-EBAY-C-ENDUSERCTX": BUYER_LOCATION},
        method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError("eBay search failed (%s): %s" % (e.code, e.read().decode()[:300]))


def _jpeg_base64(source):
    with Image.open(source) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((SEARCH_EDGE, SEARCH_EDGE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def _summary(s):
    category = (s.get("categories") or [{}])[0]
    return {
        "item_id": s.get("itemId"),
        "title": s.get("title"),
        "price": float(s["price"]["value"]) if s.get("price", {}).get("value") else None,
        "condition": s.get("condition"),
        "category_id": (s.get("leafCategoryIds") or [category.get("categoryId")])[0],
        "category": category.get("categoryName"),
        "url": s.get("itemWebUrl"),
        "image": (s.get("image") or {}).get("imageUrl"),
        "listing_id": s.get("legacyItemId"),
        "shipping": _shipping(s),
    }


def _shipping(s):
    """The cheapest shipping cost eBay shows for a listing, or None when it isn't given (calculated)."""
    costs = [float(o["shippingCost"]["value"]) for o in s.get("shippingOptions") or []
             if (o.get("shippingCost") or {}).get("value") is not None]
    return min(costs) if costs else None


def by_image(photo, limit=MATCHES):
    """Live eBay listings that look like `photo` (a path or open file), best first."""
    found = _browse("POST", "/item_summary/search_by_image?limit=%d" % limit, {"image": _jpeg_base64(photo)})
    return [_summary(s) for s in found.get("itemSummaries", [])]


def by_words(query, limit=MATCHES):
    """Live eBay listings for a keyword search, best first."""
    found = _browse("GET", "/item_summary/search?limit=%d&q=%s" % (limit, urllib.parse.quote(query)))
    return [_summary(s) for s in found.get("itemSummaries", [])]


def details(item_id):
    """A listing's item specifics, brand, identifiers and category path (one read)."""
    item = _browse("GET", "/item/" + urllib.parse.quote(item_id, safe=""))
    out = {"aspects": {a["name"]: a["value"] for a in item.get("localizedAspects", []) if a.get("value")},
           "category_path": (item.get("categoryPath") or "").replace("|", " > ")}
    for key in ("brand", "mpn", "gtin", "color", "material", "size"):
        if item.get(key):
            out[key] = item[key]
    return out


def pick_category(matches, top=5, votes=3):
    """The category most of the closest matches share (at least `votes` of the first `top`), or None when
    they disagree: then the photo probably didn't find this item, and the usual category search decides."""
    counted = Counter(m["category_id"] for m in matches[:top] if m.get("category_id"))
    if not counted:
        return None
    category_id, n = counted.most_common(1)[0]
    return category_id if n >= votes else None


def find(photo):
    """Matches for a photo, with the item specifics of the closest few that share the agreed category.
    Returns (matches, category id or None, that category's path or None)."""
    matches = by_image(photo)
    category_id = pick_category(matches)
    path = None
    for m in [m for m in matches if not category_id or m["category_id"] == category_id][:DETAILED]:
        try:
            m["details"] = details(m["item_id"])
            path = path or (m["details"]["category_path"] if m["category_id"] == category_id else None)
        except RuntimeError:
            continue  # a listing that ended meanwhile; the others are enough
    return matches, category_id, path


def for_prompt(matches):
    """The matches as plain lines for Claude."""
    lines = []
    for n, m in enumerate(matches, 1):
        line = "%d. %s | $%s | %s | category: %s" % (n, m["title"], "%.2f" % m["price"] if m["price"] else "?",
                                                     m.get("condition") or "?", m.get("category") or "?")
        d = m.get("details") or {}
        extra = dict(d.get("aspects") or {}, **{k: d[k] for k in ("brand", "mpn", "gtin") if d.get(k)})
        if extra:
            line += "\n   item specifics: " + "; ".join("%s: %s" % kv for kv in list(extra.items())[:25])
        lines.append(line)
    return "\n".join(lines)
