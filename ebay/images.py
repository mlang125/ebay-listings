"""Each item's main picture, for thumbnails and for searching eBay by photo.

Two sources: a draft's first photo on this computer (items drafted here), and the listing's picture on
eBay (`items.image_url`, everything else: most inventory came from a CSV with no photos). Filling
image_url only reads eBay: the live listings' gallery pictures in one paged call, then the Browse API
for the rest (sold or ended listings still answer there).
"""

import io
import os
import re
import urllib.request

from PIL import Image, ImageOps

from . import config, db, drafts, lookup, trading

THUMB_EDGE = 160  # pixels; shown at about 44, sharp on a phone's 3x screen


def sized(url, edge):
    """An eBay picture link at another size (eBay serves s-l64 up to s-l1600 from the same address)."""
    return re.sub(r"/s-l\d+\.", "/s-l%d." % edge, url) if url else url


def local_photo(conn, sku, batches_dir=None):
    """The path of a draft's first photo on this computer, or None."""
    batch, item = drafts.get(conn, sku)
    if not item or not item.get("photos"):
        return None
    path = os.path.join(batches_dir or os.path.join(config.ROOT, "batches"), batch, "photos", item["photos"][0])
    return path if os.path.exists(path) else None


def local_thumb(photo, thumbs_dir):
    """A small JPEG of a local photo, made once and kept in thumbs_dir (remade if the photo changes)."""
    os.makedirs(thumbs_dir, exist_ok=True)
    out = os.path.join(thumbs_dir, re.sub(r"[^\w.-]", "_", os.path.relpath(photo, os.path.dirname(os.path.dirname(photo)))))
    if not os.path.exists(out) or os.path.getmtime(out) < os.path.getmtime(photo):
        with Image.open(photo) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((THUMB_EDGE, THUMB_EDGE))
            img.save(out, "JPEG", quality=80)
    return out


def search_source(conn, sku, batches_dir=None):
    """Something lookup.by_image can read for this item (a local photo, or eBay's picture downloaded), or None."""
    photo = local_photo(conn, sku, batches_dir)
    if photo:
        return photo
    row = conn.execute("SELECT image_url FROM items WHERE sku = ?", (sku,)).fetchone()
    if not row or not row["image_url"]:
        return None
    with urllib.request.urlopen(sized(row["image_url"], 500), timeout=20) as resp:
        return io.BytesIO(resp.read())


def _missing(conn):
    return conn.execute(
        "SELECT i.sku, (SELECT listing_id FROM listings WHERE sku = i.sku ORDER BY listed_at DESC LIMIT 1) AS listing_id"
        " FROM items i WHERE i.image_url IS NULL").fetchall()


def fill(conn, user=None, actor="cli", limit=None, log=print):
    """Look up eBay pictures for items not looked up yet (image_url NULL; "" = eBay has none). Reads only. `limit` caps the one-by-one lookups
    (the order sync passes a small one so it stays quick). Returns how many items got a picture."""
    missing = [r for r in _missing(conn) if r["listing_id"]]
    if not missing:
        return 0
    found = {}
    if len(missing) > 20:  # many at once (the first run): the live listings in one paged call
        found = {a["listing_id"]: a["image"] for a in trading.active_listings() if a.get("image")}
    one_by_one = [r for r in missing if r["listing_id"] not in found][:limit]
    for n, r in enumerate(one_by_one, 1):
        try:
            item = lookup._browse("GET", "/item/get_item_by_legacy_id?legacy_item_id=" + r["listing_id"])
            if (item.get("image") or {}).get("imageUrl"):
                found[r["listing_id"]] = item["image"]["imageUrl"]
        except RuntimeError as e:
            if "(404)" in str(e):
                found[r["listing_id"]] = ""  # gone from eBay (sold long ago): remember, so it isn't asked again
            continue  # anything else (eBay busy): try again next time
        if n % 100 == 0:
            log("  looked up %d of %d" % (n, len(one_by_one)))
    done = 0
    with conn:
        for r in missing:
            if r["listing_id"] in found:  # "" means eBay has no picture any more
                conn.execute("UPDATE items SET image_url = ? WHERE sku = ?", (sized(found[r["listing_id"]], 500), r["sku"]))
                done += bool(found[r["listing_id"]])
        if done:
            db.log_event(conn, "items", "pictures", "pictures_found", actor, user, data={"found": done, "missing": len(missing) - done})
    return done
