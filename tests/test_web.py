"""End-to-end test of the web app against a throwaway copy of the real database.

    .venv/bin/python tests/test_web.py

Copies data/ebay.db and batches/batch1 into a temp folder, signs in two test users and
goes through drafts, items, totes, relists, the pick list, sales and activity. eBay and
Claude are never called: publish and comps are replaced with fakes. Some checks assume
today's data (batch1's drafts, MV-01074 relisted as MV-00852, an item waiting to ship);
update them when the data moves on.
"""

import datetime
import io
import json
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = tempfile.mkdtemp(prefix="ebay-webtest-")
shutil.copy(os.path.join(ROOT, "data", "ebay.db"), os.path.join(S, "ebay.db"))
shutil.copytree(os.path.join(ROOT, "batches", "batch1"), os.path.join(S, "batches", "batch1"))

from ebay import api, comps, db, drafter, drafts, images, listings, lookup, orders, sales, similar, trading  # noqa: E402
from web import create_app, draft_state as drafts_state  # noqa: E402
from werkzeug.datastructures import MultiDict  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402
conn = db.connect(S + "/ebay.db")
drafts.import_json(conn, os.path.join(S, "batches", "batch1", "drafts.json"), "test")  # MV-00005 may be gone for real
from PIL import Image  # noqa: E402  (and so may its photos: grey stand-ins in the temp copy)
for _item in json.load(open(os.path.join(S, "batches", "batch1", "drafts.json")))["items"]:
    for _p in _item.get("photos", []):
        if not os.path.exists(os.path.join(S, "batches", "batch1", "photos", _p)):
            Image.new("RGB", (40, 30), "grey").save(os.path.join(S, "batches", "batch1", "photos", _p), "JPEG")
conn.commit(); db.set_password(conn, "matt", "testpass123"); db.add_user(conn, "sam", "lister"); db.set_password(conn, "sam", "testpass456"); conn.close()

calls = []
REAL_PUBLISH = listings.publish  # tried for real (with eBay faked) near the end
def fake_publish(conn, batch, skus, user=None, actor="cli", log=print):
    calls.append((skus, user, actor)); log("%s: published as listing 999 (fake)" % sorted(skus))
listings.publish = fake_publish
# eBay's Trading API is faked everywhere: nothing live, nothing ended (the ended check then changes nothing).
trading.active_listings = lambda: [{"listing_id": "1", "sku": "x", "quantity": 1, "title": "x"}]
trading.unsold_listings = lambda days=60: []
comps.refresh_active = lambda conn, batch, skus, log=print, user=None, actor="cli": calls.append(("comps", skus, user))
# eBay's Browse API is faked everywhere too: pictures for every listing, and two search results (one of them ours).
browse_calls = []
def fake_browse(method, path, body=None):
    browse_calls.append(path)
    if path.startswith("/item/get_item_by_legacy_id"):
        return {"image": {"imageUrl": "https://i.ebayimg.com/images/g/PIC%s/s-l1600.jpg" % path.rsplit("=", 1)[1]}}
    return {"itemSummaries": [
        {"itemId": "v1|5|0", "legacyItemId": "5", "title": "Blue Glass Jar, Vintage", "price": {"value": "20.00"},
         "shippingOptions": [{"shippingCost": {"value": "5.00"}}], "itemWebUrl": "https://www.ebay.com/itm/5",
         "condition": "Used", "image": {"imageUrl": "https://i.ebayimg.com/images/g/BBB/s-l1600.jpg"}},
        {"itemId": "v1|6|0", "legacyItemId": OUR_LISTING, "title": "Our own jar", "price": {"value": "1.00"}}]}
lookup._browse = fake_browse
OUR_LISTING = "our-listing-id"  # set to a real one of ours below
app = create_app(db_path=S + "/ebay.db", batches_dir=S + "/batches", inbox_dir=S + "/inbox")

def csrf(html): return re.search(r'name="csrf" value="([^"]+)"', html).group(1)
def check(resp, code=200, has=()):
    assert resp.status_code == code, (resp.status_code, resp.data[:500])
    if resp.mimetype != "text/html": return None
    body = resp.get_data(as_text=True)
    for h in has: assert h in body, (h, body[:3000])
    return body
def sign_in(name, pw):
    c = app.test_client()
    tok = csrf(check(c.get("/login")))
    r = c.post("/login", data={"csrf": tok, "name": name, "password": pw}); assert r.status_code == 302, r.status_code
    return c, csrf(c.get("/").get_data(as_text=True))
def fresh(): return db.connect(S + "/ebay.db")

# --- sign-in ---
START = fresh().execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]  # only count events from this run
c = app.test_client()
r = c.get("/"); assert r.status_code == 302 and "/login" in r.location
tok = csrf(check(c.get("/login")))
check(c.post("/login", data={"csrf": tok, "name": "matt", "password": "wrong"}), has=["Wrong name or password"])
assert c.post("/login", data={"csrf": "bad", "name": "matt", "password": "testpass123"}).status_code == 400
r = c.post("/login?next=//evil.com", data={"csrf": tok, "name": "Matt", "password": "testpass123"}); assert r.location == "/", r.location
c, tok = sign_in("matt", "testpass123")
sam, stok = sign_in("sam", "testpass456")
ev = [r["action"] for r in fresh().execute("select action from events where entity='user' and id > ? order by id", (START,))]
assert ev.count("signed_in") == 3 and "sign_in_failed" in ev, ev

# --- drafts from the database ---
check(c.get("/"), has=["Hi matt", "To ship", "batch1"])
check(c.get("/drafts"), has=["batch1"])
check(c.get("/drafts/batch1"), has=["MV-00005", "ready", "published"])
check(c.get("/drafts/batch1/MV-00005"), has=["Claude's questions", "eapot", "Estimate $12.80", 'name="version"'])
check(c.get("/drafts/batch1/MV-00001"), has=["Published as listing", "disabled"])
assert c.get("/drafts/nope").status_code == 404 and c.get("/drafts/batch1/MV-99999").status_code == 404
assert c.get("/photos/batch1/MV-00005-1.jpg").mimetype == "image/jpeg"
assert c.get("/photos/batch1/../drafts.json").status_code == 404

_, item = drafts.get(fresh(), "MV-00005")
form = {"csrf": tok, "version": str(item["_version"]), "title": item["title"], "price": "14.5", "condition": item["condition"],
        "condition_description": item["condition_description"], "category_id": item["category_id"],
        "description": item["description"], "aspects": "\n".join("%s: %s" % (k, " | ".join(v)) for k, v in item["aspects"].items()),
        "needs_check": "", "comp_query": item.get("comp_query", ""), "skip": "",
        **{k: str(v) for k, v in item["package"].items()}}
check(c.post("/drafts/batch1/MV-00005", data={**form, "price": "abc"}), has=["Price must be a number"])
assert drafts.get(fresh(), "MV-00005")[1]["price"] == item["price"], "bad price must not save"
# an open question no longer blocks publishing: it's advice
check(c.post("/drafts/batch1/MV-00005", data={**form, "needs_check": "Is the lid there?", "then": "publish"}, follow_redirects=True),
      has=["published as listing 999", "Claude's questions", "Is the lid there?", "Skip all"])
assert calls == [({"MV-00005"}, 1, "web")], calls
calls.clear()
# but a required item specific eBay would refuse the listing without does block it
with fresh() as conn:
    _, d = drafts.get(conn, "MV-00005"); d["required_aspects"] = ["Brand", "Item Height"]; drafts.save(conn, d, "test")
check(c.post("/drafts/batch1/MV-00005", data={**form, "version": str(d["_version"]), "then": "publish"}, follow_redirects=True),
      has=["not published: eBay requires these item specifics: Item Height"])
assert not calls
with fresh() as conn:
    _, d = drafts.get(conn, "MV-00005"); d.pop("required_aspects"); drafts.save(conn, d, "test")
# sam saved in between -> matt's stale save is refused
v = drafts.get(fresh(), "MV-00005")[1]["_version"]
check(sam.post("/drafts/batch1/MV-00005", data={**form, "csrf": stok, "version": str(v), "needs_check": "Sam's question"}, follow_redirects=True), has=["Saved."])
check(c.post("/drafts/batch1/MV-00005", data={**form, "version": str(v), "then": "publish"}), has=["sam saved this draft", "Save again"])
assert drafts.get(fresh(), "MV-00005")[1]["needs_check"] == ["Sam's question"] and not calls
# answering the open questions: Claude (faked) rewrites the draft to match
resolved = []
def fake_resolve(claude, model, item, answers, effort="low", settled=()):
    resolved.append((model, answers))
    return {"title": "Acme Classic Teapot Sealed New in Box Ceramic White 6 Cup Kitchen Tea Pot Brewing Set",
            "condition": "NEW", "condition_description": "Factory sealed.", "description": item.get("description", ""),
            "aspects": {**item.get("aspects", {}), "Sealed": ["Yes"]}, "still_open": ["Which year?"], "summary": "Set to new, sealed."}, {
            "model": model, "cost_usd": 0.03}
drafter.resolve, drafter.client = fake_resolve, lambda: "fake claude"
page = check(c.get("/drafts/batch1/MV-00005"), has=["Apply answers", 'name="a_0"', "Sam&#39;s question"])
v = drafts.get(fresh(), "MV-00005")[1]["_version"]
ans = {"csrf": tok, "version": str(v), "count": "1", "q_0": "Sam's question"}
check(c.post("/drafts/batch1/MV-00005/answers", data={**ans, "a_0": "  "}, follow_redirects=True), has=["Type an answer"])
check(c.post("/drafts/batch1/MV-00005/answers", data={**ans, "q_0": "Old question", "a_0": "yes"}, follow_redirects=True),
      has=["questions changed"])
assert not resolved, "nothing goes to Claude without a real answer"
check(c.post("/drafts/batch1/MV-00005/answers", data={**ans, "a_0": "yes,  it is sealed"}, follow_redirects=True),
      has=["Answers applied. Set to new, sealed.", "Title was cut to 80", "Answered questions (1)", "Which year?"])
d = drafts.get(fresh(), "MV-00005")[1]
assert resolved == [("claude-opus-5-5", [("Sam's question", "yes, it is sealed")])], resolved
assert d["condition"] == "NEW" and d["aspects"]["Sealed"] == ["Yes"] and d["needs_check"] == ["Which year?"], d
assert len(d["title"]) <= 80 and not d["title"].endswith(" ") and d["title_trimmed_from"].endswith("Brewing Set"), d["title"]
assert d["answers"][0]["answer"] == "yes, it is sealed" and d["answers"][0]["user"] == 1 and d["resolved_by"][0]["cost_usd"] == 0.03
assert fresh().execute("select user_id from events where entity_id='MV-00005' and action='edited' order by id desc").fetchone()[0] == 1
check(c.post("/drafts/batch1/MV-00005/answers", data={**ans, "q_0": "Which year?", "a_0": "1999"}, follow_redirects=True),
      has=["Someone saved this draft while you were answering"])
assert len(resolved) == 2, "the stale version is only noticed when saving"
# skipping is free (no Claude) and remembered: Claude never asks it again, even reworded
v = drafts.get(fresh(), "MV-00005")[1]["_version"]
check(c.post("/drafts/batch1/MV-00005/skip", data={"csrf": tok, "version": str(v), "skip": "Which year?"}, follow_redirects=True),
      has=["Skipped 1 question."])
d = drafts.get(fresh(), "MV-00005")[1]
assert d["needs_check"] == [] and d["skipped_questions"][0]["question"] == "Which year?" and len(resolved) == 2
with fresh() as conn:
    _, d = drafts.get(conn, "MV-00005"); d["needs_check"] = ["Is it chipped?", "eBay requires: Item Height"]; drafts.save(conn, d, "test")
def fake_resolve2(claude, model, item, answers, effort="low", settled=()):
    resolved.append(("settled", list(settled)))
    return {"title": item["title"], "condition": item["condition"], "condition_description": "No chips.",
            "description": item.get("description", ""), "aspects": item.get("aspects", {}), "summary": "Noted no chips.",
            "still_open": ["What year is it from?", "How much does it weigh?", "Is the box included?"]}, {"model": model, "cost_usd": 0.03}
drafter.resolve = fake_resolve2
v = drafts.get(fresh(), "MV-00005")[1]["_version"]
check(c.post("/drafts/batch1/MV-00005/answers", data={"csrf": tok, "version": str(v), "count": "1", "q_0": "Is it chipped?", "a_0": "no"},
             follow_redirects=True), has=["Noted no chips."])
d = drafts.get(fresh(), "MV-00005")[1]
assert resolved[-1] == ("settled", ["Sam's question", "Which year?"]), resolved[-1]
assert d["needs_check"] == ["eBay requires: Item Height", "Is the box included?"], d["needs_check"]
v = d["_version"]
check(c.post("/drafts/batch1/MV-00005/skip", data={"csrf": tok, "version": str(v), "skip_all": "1"}, follow_redirects=True),
      has=["Skipped 2 questions.", "eBay requires these item specifics: Item Height"])
d = drafts.get(fresh(), "MV-00005")[1]
assert d["needs_check"] == [] and d["required_aspects"] == ["Item Height"], "an old eBay-requires question becomes a required specific"
check(c.post("/drafts/batch1/MV-00005/skip", data={"csrf": tok, "version": str(d["_version"]), "skip": "Gone"}, follow_redirects=True),
      has=["aren&#39;t open any more"])
drafter.resolve = fake_resolve
with fresh() as conn:  # put the draft back for the checks below
    _, d = drafts.get(conn, "MV-00005")
    for k in ("skipped_questions", "required_aspects"):
        d.pop(k, None)
    for k in ("answers", "resolved_by", "title_trimmed_from"):
        d.pop(k, None)
    d.update(title=item["title"], condition=item["condition"], needs_check=["Sam's question"], aspects=item["aspects"])
    drafts.save(conn, d, "test")
v = drafts.get(fresh(), "MV-00005")[1]["_version"]
r = c.post("/drafts/batch1/MV-00005", data={**form, "version": str(v), "then": "publish"}, follow_redirects=True)
check(r, has=["Saved.", "published as listing 999"])
d = drafts.get(fresh(), "MV-00005")[1]
assert d["price"] == 14.5 and d["needs_check"] == [] and d["aspects"] == item["aspects"] and d["description"] == item["description"]
assert fresh().execute("select price, status from items where sku='MV-00005'").fetchone()[0] == 14.5
assert calls[-1] == ({"MV-00005"}, 1, "web"), calls
READY_DRAFT = dict(drafts.get(fresh(), "MV-00005")[1])  # a ready draft, copied for the real-publish checks at the end
check(c.post("/drafts/batch1/MV-00001", data={**form, "then": "save"}, follow_redirects=True), has=["Already published"])
check(c.post("/drafts/batch1/publish", data={"csrf": tok}, follow_redirects=True), has=["published as listing 999"])
check(c.post("/drafts/batch1/MV-00005/comps", data={"csrf": tok}, follow_redirects=True), has=["Price estimate updated"])
assert calls[-1] == ("comps", {"MV-00005"}, 1)
edits = fresh().execute("select u.name, e.data from events e join users u on u.id=e.user_id where e.entity_id='MV-00005' and e.action='edited' and e.id > ? order by e.id", (START,)).fetchall()
names = [e[0] for e in edits]  # every edit (saves, answers, skips) records who made it
assert names.count("sam") == 1 and set(names) == {"matt", "sam"} and len(names) >= 6, [tuple(e) for e in edits]

# --- drafting with eBay matches (Claude and eBay faked) ---
from types import SimpleNamespace as NS  # noqa: E402
from ebay import lookup  # noqa: E402
m = [{"category_id": "261688"}] * 3 + [{"category_id": "9"}] * 2
assert lookup.pick_category(m) == "261688" and lookup.pick_category(m[2:]) is None, "a category needs 3 of the top 5"
assert lookup._summary({"itemId": "v1|1|0", "title": "Jar", "price": {"value": "25.00"}, "leafCategoryIds": ["261688"],
                        "categories": [{"categoryId": "261688", "categoryName": "Canisters & Jars"}]})["price"] == 25.0
sent = {}
class FakeStream:
    def __init__(self, **kw): sent.update(kw)
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get_final_message(self):
        out = {"whiteboard_notes": "", "title": "Fun-Damental Too Talking Alligator Cookie Jar 1999 Vintage Cajun Gator",
               "condition": "USED_GOOD", "condition_description": "Light wear.", "description": "A jar.\nCONDITION: Light wear.",
               "aspects": [{"name": "Brand", "values": ["Fun-Damental Too"]}, {"name": "Item Height", "values": ["10 in"]}],
               "category_query": "cookie jar", "category_guess": "Canisters & Jars", "comp_query": "talking alligator cookie jar",
               "price_guess": 29.99, "price_note": "7 close matches asking $25-50", "package": {"weight_oz": 40, "length_in": 12, "width_in": 10, "height_in": 14},
               "item_size": {"height_in": 10, "length_in": 6.5, "width_in": 5}, "needs_check": ["How much does it weigh?", "Does the voice box work?"],
               "policy_flag": sent.get("flag", "")}
        return NS(stop_reason="end_turn", usage=NS(input_tokens=1000, output_tokens=500), content=[NS(type="text", text=json.dumps(out))])
fake_claude = NS(messages=NS(stream=lambda **kw: FakeStream(**kw)))
real_category, real_required = drafter._category, drafter._required_aspects
drafter._category = lambda q: (("999", "Wrong > Word Search"), [])
drafter._required_aspects = lambda cid: ["Item Height", "Item Length", "Item Width"] if cid == "261688" else ["Brand"]
fake_find = lambda photo: ([{"title": "Fun•Damental Too Alligator Talking Cookie Jar", "price": 49.99, "condition": "Used", "category_id": "261688",
                             "category": "Canisters & Jars", "url": "https://www.ebay.com/itm/1", "image": None,
                             "details": {"aspects": {"Brand": "Fun•Damental Too, Ltd."}}}] * 3, "261688", "Collectibles > Canisters & Jars")
one_photo = os.path.join(S, "batches", "batch1", "photos", "MV-00005-1.jpg")
new, run = drafter.draft(fake_claude, "claude-opus-5-5", None, [one_photo], note="Untested", find=fake_find)
assert new["category_id"] == "261688" and new["category"] == "Collectibles > Canisters & Jars", "the matches pick the category"
assert new["category_alternatives"][0]["id"] == "999", "the word search becomes the runner-up"
assert new["required_aspects"] == ["Item Height", "Item Length", "Item Width"]
assert new["aspects"]["Item Height"] == ["10 in"] and new["aspects"]["Item Length"] == ["6.5 in"] and new["estimated_aspects"] == ["Item Length", "Item Width"]
assert new["needs_check"] == ["Does the voice box work?"], "never a weight question"
assert new["price_note"] == "7 close matches asking $25-50" and len(new["ebay_matches"]) == 3 and "details" not in new["ebay_matches"][0]
texts = [b["text"] for b in sent["messages"][0]["content"] if b["type"] == "text"]
assert any("Matches on eBay" in t and "Brand: Fun•Damental Too" in t for t in texts) and any("fill every one" in t for t in texts)
def broken_find(photo):
    raise RuntimeError("eBay search failed (500)")
new, run = drafter.draft(fake_claude, "claude-opus-5-5", None, [one_photo], find=broken_find)
assert new["category_id"] == "999" and new["required_aspects"] == ["Brand"] and "lookup_error" in new and "ebay_matches" not in new
assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}, "the fixed instructions are cached"
assert "skip" not in new
sent["flag"] = "Looks like imitation trading cards."
new, run = drafter.draft(fake_claude, "claude-opus-5-5", None, [one_photo], find=None)
assert new["skip"] == "Claude flagged it: Looks like imitation trading cards." and drafts_state(new) == "skipped"
sent.pop("flag")
assert round(drafter.cost("claude-opus-5-5", NS(input_tokens=1000, output_tokens=1000, cache_creation_input_tokens=0,
                                                 cache_read_input_tokens=10000)), 4) == 0.028, "a cache read is a tenth of input"
ex = os.path.join(S, "examples.json")
json.dump({"examples": [{"title": "Rae Dunn Mug Set of 4", "condition": "Used", "description": "Four mugs. CONDITION: chip.",
                         "item_specifics": {"Brand": "Rae Dunn"}, "lesson": "Don't invent pristine condition."}]}, open(ex, "w"))
block = drafter.style_examples(ex)
assert "Rae Dunn Mug Set of 4" in block and "Brand: Rae Dunn" in block and "Don't invent pristine" in block
assert drafter.style_examples(os.path.join(S, "missing.json")) == "", "drafting works without the file"
drafter._category, drafter._required_aspects = real_category, real_required
with fresh() as conn:
    _, d = drafts.get(conn, "MV-00005"); d["ebay_matches"] = [{"title": "Look-alike Teapot <b>", "price": 20.0, "url": "https://www.ebay.com/itm/2"}]
    drafts.save(conn, d, "test")
check(c.get("/drafts/batch1/MV-00005"), has=["Found on eBay from the first photo (1)", "Look-alike Teapot &lt;b&gt;", "$20.00"])
with fresh() as conn:
    _, d = drafts.get(conn, "MV-00005"); d.pop("ebay_matches"); drafts.save(conn, d, "test")

# --- items, missing, relists ---
to_ship = orders.pick_list(fresh())
assert to_ship, "these checks need at least one sold, unshipped item"
SHIP, SHIP_STATUS = to_ship[0]["sku"], to_ship[0]["status"]
check(c.get("/items?q=teapot"), has=["MV-00005"])
check(c.get("/items?status=CANCELLED"), has=["MV-01385"])
check(c.get("/items/MV-01074"), has=["Relisted as", "MV-00852"])
check(c.get("/items/MV-00852"), has=["Relist of", "MV-01074"])
check(c.get("/items/MV-01385"), has=['name="relisted_as"'])
check(c.post("/items/MV-01385", data={"csrf": tok, "relisted_as": "MV-99999", "status": "CANCELLED"}, follow_redirects=True), has=["Unknown SKU MV-99999"])
check(c.get("/relists"), has=["Not relisted yet", "MV-01385"])
check(c.post("/items/%s" % SHIP, data={"csrf": tok, "tote": "e3", "status": SHIP_STATUS, "note": ""}, follow_redirects=True), has=["Moved to E3"])
check(c.post("/items/%s/missing" % SHIP, data={"csrf": tok, "missing": "1"}, follow_redirects=True), has=["missing since", "Found it"])
check(c.get("/picklist"), has=[SHIP, "missing"])
check(c.get("/items?status=MISSING"), has=[SHIP])
check(sam.post("/items/%s/missing" % SHIP, data={"csrf": stok, "missing": "0", "back": "/totes/E3"}), code=302)
assert fresh().execute("select missing_since from items where sku = ?", (SHIP,)).fetchone()[0] is None
check(c.get("/items/%s" % SHIP), has=["matt", "sam", "missing", "found", "moved"])

# --- totes ---
conn = fresh()
def onhand(code): return db.on_hand(fresh(), code)
FREE = db.suggest_tote(conn)
check(c.get("/totes"), has=["Next free tote ID: <strong>%s</strong>" % FREE, "Combine totes", "Checked"])
check(c.get("/totes/consolidate?codes=G3", follow_redirects=True), has=["at least two totes"])
check(c.get("/totes/consolidate?codes=G3+zz", follow_redirects=True), has=["isn&#39;t a tote code"])
g3, c1 = onhand("G3"), onhand("C1")
check(c.get("/totes/consolidate?codes=g3 c1"), has=["Combine G3 + C1", "labelled <strong>%s</strong>" % FREE])
check(c.post("/totes/consolidate", data={"csrf": tok, "codes": "G3 C1", "into": "custom", "custom": "B2"}, follow_redirects=True), has=["B2 already has items"])
check(sam.post("/totes/consolidate", data={"csrf": stok, "codes": "G3 C1", "into": FREE}, follow_redirects=True), has=["Moved %d items into %s" % (len(g3) + len(c1), FREE)])
assert sorted(onhand(FREE)) == sorted(g3 + c1) and not onhand("G3") and not onhand("C1")
t = onhand(FREE)
check(c.get("/totes/" + FREE), has=["Move to", "to_" + t[0], "Never checked", ">Missing<"])
check(c.post("/totes/" + FREE, data={"csrf": tok, "to_" + t[0]: "t9", "to_" + t[1]: "t9", "to_" + t[2]: "u7"}, follow_redirects=True), has=["Moved 3 items: 2 to T9, 1 to U7"])
check(c.post("/totes/" + FREE, data={"csrf": tok, "to_" + t[3]: "bad code"}, follow_redirects=True), has=["isn&#39;t a tote code"])
check(c.post("/totes/" + FREE, data={"csrf": tok, "to_" + SHIP: "T9"}, follow_redirects=True), has=["Not in %s: %s" % (FREE, SHIP)])
check(c.post("/items/%s/missing" % t[3], data={"csrf": tok, "missing": "1", "back": "/totes/" + FREE}, follow_redirects=True), has=["Found"])
check(c.post("/totes/%s/checked" % FREE, data={"csrf": tok}, follow_redirects=True), has=["Last checked", "by matt"])
loc = fresh().execute("select e.action, u.name, e.data from events e join users u on u.id=e.user_id where entity='location' and entity_id in ('G3', 'C1', ?) and e.id > ? order by e.id", (FREE, START)).fetchall()
assert [(r[0], r[1]) for r in loc] == [("merged", "sam"), ("merged", "sam"), ("split", "matt"), ("checked", "matt")], [tuple(r) for r in loc]
assert json.loads(loc[-1][2]) == {"on_hand": len(t) - 3, "missing": 1}, loc[-1][2]
check(c.get("/totes"), has=[FREE])

# --- sorting ---
def prices(html): return [float(x.replace(",", "")) for x in re.findall(r'<td class="num">\$([\d,]+\.\d\d)</td>', html)]
def skus(html): return re.findall(r'href="/items/(MV-\d+)"', html)
p = prices(check(c.get("/items?status=LISTED&sort=price&dir=desc"), has=["▼"]))
assert len(p) > 10 and p == sorted(p, reverse=True), p[:10]
p = prices(check(c.get("/items?status=LISTED&sort=price&dir=asc"), has=["▲"]))
assert p == sorted(p), p[:10]
k = skus(check(c.get("/items?status=LISTED")))
assert k == sorted(k, reverse=True), "default is newest SKU first"
body = check(c.get("/items?status=LISTED&sort=price"))
assert "sort=price&amp;dir=desc" in body or "dir=desc&amp;sort=price" in body or "dir=desc" in body, "clicking the current column flips it"
assert "status=LISTED" in re.search(r'<a class="sort" href="([^"]+)"', body).group(1), "sort links keep the filters"
check(c.get("/items?sort=nonsense;drop table items&dir=sideways"))  # unknown key falls back, no SQL from the URL
assert fresh().execute("select count(*) from items").fetchone()[0] > 0
t = check(c.get("/totes?sort=on_hand&dir=desc"), has=["Listed value", 'class="total"'])
listed = [int(x) for x in re.findall(r'<a href="/totes/[A-Z0-9]+">[A-Z0-9]+</a>(?:[^<]|<span[^>]*>[^<]*</span>)*</td>\s*<td class="num">(\d+)</td>', t)]
assert len(listed) > 5 and listed == sorted(listed, reverse=True), listed[:10]
tt = check(c.get("/totes/OT?sort=title"))
titles = [x.strip() for x in re.findall(r'<td class="title">([^<]*)<', tt)]
assert len(titles) > 5 and [x.lower() for x in titles] == sorted(x.lower() for x in titles), titles[:5]

# --- item filters ---
def count(html): return int(re.search(r'<h1>Items <span class="muted">(\d+)', html).group(1))
db_ = fresh()
n_listed = db_.execute("select count(*) from items where status = 'LISTED'").fetchone()[0]
assert count(check(c.get("/items?status=LISTED"), has=["Days listed", "Last change", "Clear"])) == n_listed
assert count(check(c.get("/items"))) == db_.execute("select count(*) from items").fetchone()[0]
n = db_.execute("select count(*) from items i join locations l on l.id = i.location_id where l.code = 'OT' and i.status = 'LISTED' and i.price between 10 and 20").fetchone()[0]
html = check(c.get("/items?status=LISTED&tote=ot&min_price=10&max_price=20"))
assert count(html) == n and n > 0, (count(html), n)
assert all(10 <= x <= 20 for x in prices(html))
assert count(check(c.get("/items?tote=?"))) == db_.execute("select count(*) from items where location_id is null").fetchone()[0]
n90 = db_.execute("select count(*) from items i where status = 'LISTED' and julianday('now') - julianday((select max(listed_at) from listings where sku = i.sku)) >= 90").fetchone()[0]
html = check(c.get("/items?status=LISTED&min_days=90&sort=days&dir=asc"))
assert count(html) == n90 and n90 > 0
days = [int(x) for x in re.findall(r'<td class="num opt">(\d+)</td>\s*<td class="nowrap small opt">', html)]
assert days and min(days) >= 90 and days == sorted(days), days[:5]
assert count(check(c.get("/items?status=LISTED&min_price=abc"))) == n_listed, "a bad number is ignored, not an error"

# --- bulk actions ---
check(c.get("/items?tote=UN"), has=["Tick all", "Move to tote", "Set status"])
un = db.on_hand(fresh(), "UN")[:3]
assert len(un) == 3
def bulk(data, client=None, token=None):
    client, token = client or c, token or tok
    pairs = [("csrf", token), ("back", "/items?tote=UN")] + [("sku", x) for x in data.pop("skus", [])] + list(data.items())
    return check(client.post("/items/bulk", data=MultiDict(pairs), follow_redirects=True))
assert "Moved 2 items to W9" in bulk({"skus": un[:2], "action": "move", "tote": "w9"})
assert db.on_hand(fresh(), "W9") == sorted(un[:2])
assert "Unknown SKU: MV-99999. Nothing was changed." in bulk({"skus": [un[2], "MV-99999"], "action": "move", "tote": "W9"})
assert un[2] in db.on_hand(fresh(), "UN"), "all or nothing"
assert "Nothing was changed" in bulk({"skus": [un[2]], "action": "move", "tote": "not a tote"})
assert "Tick at least one item" in bulk({"action": "move", "tote": "W9"})
assert "Pick a status" in bulk({"skus": un, "action": "status", "status": ""})
assert "Marked 3 items missing" in bulk({"skus": un, "action": "missing"}, sam, stok)
assert fresh().execute("select count(*) from items where sku in (?, ?, ?) and missing_since is not null", un).fetchone()[0] == 3
assert "Marked 3 items found" in bulk({"skus": un, "action": "found"})
before = {r[0]: r[1] for r in fresh().execute("select sku, status from items where sku in (?, ?, ?)", un)}
assert "Set 3 items to ENDED" in bulk({"skus": un, "action": "status", "status": "ENDED", "note": "test bulk"})
ev = fresh().execute("select u.name, e.data from events e join users u on u.id = e.user_id where e.entity_id = ? and e.action = 'status' and e.id > ? order by e.id desc", (un[0], START)).fetchone()
assert ev[0] == "matt" and json.loads(ev[1]) == {"note": "test bulk", "manual": True, "bulk": 3}, tuple(ev)
missing_ev = fresh().execute("select u.name from events e join users u on u.id = e.user_id where e.entity_id = ? and e.action = 'missing' and e.id > ?", (un[0], START)).fetchone()
assert missing_ev[0] == "sam"
# the tote page has the same bar, posting the same form
on_w9 = db.on_hand(fresh(), "W9")
html = check(c.get("/totes/W9"), has=["Tick all", "Move to tote"])
assert 'name="sku" value="%s"' % on_w9[0] in html
r = c.post("/items/bulk", data=MultiDict([("csrf", tok), ("back", "/totes/W9"), ("sku", on_w9[0]), ("action", "move"), ("tote", "W8")]))
assert r.status_code == 302 and r.location.endswith("/totes/W9")
assert db.on_hand(fresh(), "W8") == [on_w9[0]]

# --- needs attention ---
home = check(c.get("/"), has=["Needs attention", "in UN, waiting for a tote", "listed 90+ days"])
links = re.findall(r'<li><a href="([^"]+)"><strong>(\d+)</strong> ([^<]+)</a></li>', home)
assert len(links) >= 4, links
for link, n, what in links:
    page = check(c.get(link.replace("&amp;", "&")))
    if "/items" in link:
        assert count(page) == int(n), (what, count(page), n)
    elif "/totes" in link:
        assert len(re.findall(r'<td><a href="/totes/', page)) == int(n), what
    elif "/relists" in link:
        assert re.search(r"Not relisted yet \((\d+)\)", page)
html = check(c.get("/totes?unchecked=1"), has=["nobody has checked yet"])
assert "/totes/OT" not in html and "/totes/UN" not in html, "places aren't totes"
assert ("/totes/%s\"" % FREE) not in html, "the tote checked earlier in this run isn't listed"
assert count(check(c.get("/items?status=ON_HAND"))) == fresh().execute("select count(*) from items where status not in ('SENT_TO_POST_OFFICE', 'DELIVERED')").fetchone()[0]

# --- tote labels ---
html = check(c.get("/labels?codes=w9 ot"), has=['<div class="label-code">W9</div>', '<div class="label-code">OT</div>', 'class="qr"', "Print"])
import web as web_module  # noqa: E402
assert html.count('<svg') == 2
assert str(web_module._qr_svg("http://localhost/totes/W9")) in html, "the QR code opens the tote's page"
assert "isn&#39;t a tote code" in check(c.get("/labels?codes=zz9", follow_redirects=True))
in_use = len(db.totes_in_use(fresh()))
assert check(c.get("/labels")).count('class="label-code"') == in_use
check(c.get("/totes/W9"), has=["Print label"])
assert "4in 6in" not in open(os.path.join(ROOT, "web", "static", "style.css")).read(), "label page size must not leak into other printouts"

# --- editing our records, price suggestions ---
listed = fresh().execute("select sku, price from items where status = 'LISTED' and price is not null order by sku limit 1").fetchone()
L, old_price = listed[0], listed[1]
check(c.get("/items/" + L), has=["Our records", "Price on eBay", "follow the eBay listing"])
check(c.post("/items/%s/edit" % L, data={"csrf": tok, "notes": "box dented", "cost": "$3.50", "cost_note": "lot of 10"}, follow_redirects=True),
      has=["Saved: cost, cost_note, notes", "$3.50", "lot of 10", "notes: empty → box dented", "cost: empty → 3.50"])
check(c.post("/items/%s/edit" % L, data={"csrf": tok, "notes": "box dented", "cost": "abc"}, follow_redirects=True), has=["Cost must be a number"])
check(c.post("/items/%s/edit" % L, data={"csrf": tok, "notes": "box dented", "cost": "3.5", "cost_note": "lot of 10", "price": "1.00"}, follow_redirects=True),
      has=["its title and price follow eBay"])
assert fresh().execute("select price from items where sku = ?", (L,)).fetchone()[0] == old_price
check(c.post("/items/%s/edit" % L, data={"csrf": tok, "notes": "", "cost": "", "cost_note": "lot of 10"}, follow_redirects=True), has=["unknown"])
assert fresh().execute("select cost from items where sku = ?", (L,)).fetchone()[0] is None, "empty cost means unknown"
C = "MV-01385"  # cancelled, not relisted: its title and price are ours
check(c.get("/items/" + C), has=['name="title"', 'name="price"'])
check(c.post("/items/%s/edit" % C, data={"csrf": tok, "title": "NVIDIA SHIELD K1 tablet (2 units?)", "price": "45", "notes": "", "cost": "", "cost_note": ""}, follow_redirects=True),
      has=["Saved: price, title"])
check(c.post("/items/%s/edit" % C, data={"csrf": tok, "title": "x" * 81, "price": "45"}, follow_redirects=True), has=["1 to 80 characters"])
# suggestions
check(c.post("/items/%s/suggest" % L, data={"csrf": tok, "price": "0"}, follow_redirects=True), has=["more than $0"])
check(sam.post("/items/%s/suggest" % L, data={"csrf": stok, "price": "$7.99", "note": "120 days"}, follow_redirects=True),
      has=["Price suggestion recorded", "Suggested price", "$7.99", "Applied $7.99 on eBay"])
html = check(c.get("/items?status=SUGGESTED"))
assert count(html) == 1 and L in html and "→ $7.99" in html
assert "price suggestions to change on eBay" in check(c.get("/"))
check(c.post("/items/%s/applied" % L, data={"csrf": tok, "price": "7.99"}, follow_redirects=True), has=["Recorded the new eBay price of $7.99"])
assert fresh().execute("select price from items where sku = ?", (L,)).fetchone()[0] == 7.99
assert count(check(c.get("/items?status=SUGGESTED"))) == 0, "applying clears the suggestion"
who = [tuple(r) for r in fresh().execute("select e.action, u.name from events e join users u on u.id = e.user_id where e.entity_id = ? and e.id > ? order by e.id", (L, START))]
assert ("price_suggested", "sam") in who and ("price_applied", "matt") in who and ("edited", "matt") in who, who

# --- bulk price drop suggestions ---
stale = [r[0] for r in fresh().execute("select i.sku from items i where i.status = 'LISTED' and i.price >= 10 and i.sku <> ? order by i.sku limit 3", (L,))]
assert "Suggested a 20% lower price for 3 items" in bulk({"skus": stale, "action": "drop", "percent": "20"})
for sku in stale:
    price = fresh().execute("select price from items where sku = ?", (sku,)).fetchone()[0]
    sug = fresh().execute("select json_extract(data, '$.price') from events where entity_id = ? and action = 'price_suggested' order by id desc", (sku,)).fetchone()[0]
    assert sug == db.price_drop(price, 20) and str(sug).endswith(".99") and sug <= price * 0.8, (sku, price, sug)
assert "between 1 and 89" in bulk({"skus": stale, "action": "drop", "percent": "95"})
assert "Only listed items" in bulk({"skus": [C], "action": "drop", "percent": "10"})
assert count(check(c.get("/items?status=SUGGESTED"))) == 3

# --- paging and CSV ---
import csv as csv_module, io as io_module  # noqa: E402
p1 = check(c.get("/items?status=LISTED&sort=price&dir=desc"), has=["Next →", "Download CSV"])
p2 = check(c.get("/items?status=LISTED&sort=price&dir=desc&page=2"), has=["← Previous", "201–"])
assert set(skus(p1)).isdisjoint(skus(p2)) and prices(p1)[-1] >= prices(p2)[0], "page 2 continues page 1"
assert "status=LISTED" in re.search(r'href="([^"]*page=2[^"]*)"', p1).group(1).replace("&amp;", "&")
assert "page 1 of" in check(c.get("/items?status=LISTED&page=-4")) and "Next" not in check(c.get("/items?status=LISTED&page=999")).split("Download CSV")[0][-200:]
r = c.get("/items.csv?status=LISTED&tote=OT")
assert r.status_code == 200 and r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
rows = list(csv_module.DictReader(io_module.StringIO(r.get_data(as_text=True))))
assert len(rows) == count(check(c.get("/items?status=LISTED&tote=OT"))) and all(x["tote"] == "OT" and x["status"] == "LISTED" for x in rows)

# --- quick find ---
assert c.get("/find?q=1385").location.endswith("/items/MV-01385")
assert c.get("/find?q=mv-1385").location.endswith("/items/MV-01385")
assert c.get("/find?q=MV-01385").location.endswith("/items/MV-01385")
assert c.get("/find?q=ot").location.endswith("/totes/OT")
assert c.get("/find?q=e2").location.endswith("/totes/E2")
assert "/items?q=Z99" in c.get("/find?q=Z99").location, "a tote code with nothing in it falls back to search"
check(c.get("/"), has=['action="/find"'])

# --- sign-in lockout ---
x = app.test_client()
xt = csrf(check(x.get("/login")))
for _ in range(10):
    check(x.post("/login", data={"csrf": xt, "name": "sam", "password": "nope"}), has=["Wrong name or password"])
check(x.post("/login", data={"csrf": xt, "name": "sam", "password": "testpass456"}), code=429, has=["Too many wrong passwords"])
check(x.post("/login", data={"csrf": xt, "name": "matt", "password": "testpass123"}), code=302)  # other names aren't affected

# --- photos on the item page ---
html = check(c.get("/items/MV-00001"), has=['class="photos small-photos"', "/photos/batch1/MV-00001-1.jpg"])
no_draft = fresh().execute("select sku from items where sku not in (select sku from drafts) limit 1").fetchone()[0]
assert 'small-photos' not in check(c.get("/items/" + no_draft)), "items without a draft have no photo strip"

# --- tote history ---
html = check(c.get("/totes/" + FREE), has=["Recent changes", "split", "checked", "merged"])
assert "to: T9" in html or "T9" in html
html = check(c.get("/totes/W9"), has=["Recent changes", "moved", "to: W9", "to: W8"])

# --- quick move ---
check(c.get("/move"), has=["Quick move", 'name="tote"'])
un_item = db.on_hand(fresh(), "UN")[0]
num = str(int(un_item[3:]))
check(c.post("/move", data={"csrf": tok, "tote": "q3", "sku": num}, follow_redirects=True),
      has=["%s → Q3 (was UN)" % un_item, "You moved into Q3", 'value="Q3"'])
assert un_item in db.on_hand(fresh(), "Q3")
check(c.post("/move", data={"csrf": tok, "tote": "Q3", "sku": un_item.lower()}, follow_redirects=True), has=["already in Q3"])
check(c.post("/move", data={"csrf": tok, "tote": "Q3", "sku": "99999"}, follow_redirects=True), has=["No item MV-99999"])
check(c.post("/move", data={"csrf": tok, "tote": "nope", "sku": num}, follow_redirects=True), has=["isn&#39;t a tote code"])
assert c.get("/find?q=mv920").location.endswith("/items/MV-00920")

# --- photo upload ---
from io import BytesIO  # noqa: E402
check(c.get("/drafts/upload"), has=["Upload a tote", 'type="file"'])
photo = open(os.path.join(S, "batches", "batch1", "photos", "MV-00005-1.jpg"), "rb").read()
r = c.post("/drafts/upload", data={"csrf": tok, "tote": "t5", "photos": [(BytesIO(photo), "IMG_1.JPG"), (BytesIO(photo), "../../evil name.jpg")]},
           content_type="multipart/form-data", follow_redirects=True)
check(r, has=["Uploaded 2 files as batch t5-", "Waiting to be drafted"])
up = [d for d in os.listdir(os.path.join(S, "inbox")) if d.startswith("t5-")]
assert len(up) == 1 and sorted(os.listdir(os.path.join(S, "inbox", up[0]))) == ["001-IMG_1.JPG", "002-evil_name.jpg"]
b = fresh().execute("select b.source, u.name from batches b join users u on u.id = b.photographer_id where b.name = ?", (up[0],)).fetchone()
assert tuple(b) == ("upload", "matt")
check(c.post("/drafts/upload", data={"csrf": tok, "tote": "T5", "photos": [(BytesIO(b"x"), "notes.txt")]}, content_type="multipart/form-data", follow_redirects=True),
      has=["not notes.txt"])
check(c.post("/drafts/upload", data={"csrf": tok, "tote": "bad tote", "photos": [(BytesIO(photo), "a.jpg")]}, content_type="multipart/form-data", follow_redirects=True),
      has=["isn&#39;t a tote code"])
assert len([d for d in os.listdir(os.path.join(S, "inbox")) if d.startswith("t5-")]) == 1

# --- counting a tote ---
T = next(r[0] for r in fresh().execute("select l.code from locations l join items i on i.location_id = l.id"
                                       " where l.kind = 'tote' and i.status not in (?, ?) and i.missing_since is null"
                                       " group by l.code having count(*) >= 3 order by l.code", db.GONE))
check(c.get("/totes/%s/count" % T), has=["Count " + T, 'name="here"', "Save count"])
in_t = db.on_hand(fresh(), T)
outside = next(r[0] for r in fresh().execute("select i.sku from items i join locations l on l.id = i.location_id"
                                            " where l.code <> ?"
                                            " and i.status = 'LISTED' limit 1", (T,)))
check(c.post("/totes/%s/count" % T, data=MultiDict([("csrf", tok), ("extra", "MV-99999")]), follow_redirects=True), has=["Unknown SKU: MV-99999"])
assert db.on_hand(fresh(), T) == in_t, "a bad SKU changes nothing"
check(c.post("/totes/%s/count" % T, data=MultiDict([("csrf", tok), ("extra", outside.lower())] + [("here", x) for x in in_t[1:]]),
             follow_redirects=True), has=[T + " counted: %d here, 1 missing, 1 moved in." % (len(in_t) - 1)])
assert fresh().execute("select missing_since from items where sku=?", (in_t[0],)).fetchone()[0], "unticked is missing"
assert outside in db.on_hand(fresh(), T)
assert fresh().execute("select checked_at from locations where code=?", (T,)).fetchone()[0]
check(c.post("/totes/%s/count" % T, data=MultiDict([("csrf", tok)] + [("here", x) for x in db.on_hand(fresh(), T)]),
             follow_redirects=True), has=["1 found again"])
assert not fresh().execute("select missing_since from items where sku=?", (in_t[0],)).fetchone()[0]
check(c.get("/totes/" + T), has=["Count items", "Last checked"])

# --- undo a move from the item page ---
U, U_TOTE = next(tuple(r) for r in fresh().execute("select i.sku, l.code from items i join locations l on l.id = i.location_id"
                                                  " where i.status = 'LISTED' and l.kind = 'tote' order by i.sku desc limit 1"))
check(c.post("/items/" + U, data={"csrf": tok, "tote": "Z8", "status": "LISTED"}, follow_redirects=True), has=["Moved to Z8", "Move back to " + U_TOTE])
check(c.post("/items/" + U, data={"csrf": tok, "tote": U_TOTE}, follow_redirects=True), has=["Moved to " + U_TOTE, "Move back to Z8"])
assert fresh().execute("select l.code from items i join locations l on l.id = i.location_id where sku=?", (U,)).fetchone()[0] == U_TOTE
with fresh() as conn:
    db.move(conn, U, "Z7", "cli", None)
    db.move(conn, U, U_TOTE, "cli", None)
    conn.execute("UPDATE items SET location_id = (SELECT id FROM locations WHERE code = 'Z8') WHERE sku = ?", (U,))
assert "Move back" not in c.get("/items/" + U).get_data(as_text=True), "no undo once the item is somewhere else"
with fresh() as conn:
    conn.execute("UPDATE items SET location_id = (SELECT id FROM locations WHERE code = ?) WHERE sku = ?", (U_TOTE, U))

# --- items page shows what the matching items are worth ---
worth = fresh().execute("select sum(price * max(quantity, 1)) from items where status = 'LISTED'").fetchone()[0]
check(c.get("/items?status=LISTED"), has=["Not yet shipped: $%s at current prices" % "{:,.2f}".format(worth)])
assert "Not yet shipped" not in c.get("/items?status=SENT_TO_POST_OFFICE").get_data(as_text=True)

# --- home page: today's work ---
moved_today = fresh().execute("select count(*) from events where action = 'moved' and at >= date('now', 'localtime')").fetchone()[0]
assert moved_today, "earlier checks moved items today"
check(c.get("/"), has=["Today", "<strong>%d</strong> moved" % moved_today, "Who did what"])

# --- totes page: never-checked totes link to their count ---
never = fresh().execute("select l.code from locations l join items i on i.location_id = l.id where l.kind = 'tote'"
                        " and l.checked_at is null and i.status not in (?, ?) limit 1", db.GONE).fetchone()[0]
check(c.get("/totes?unchecked=1"), has=['href="/totes/%s/count"' % never])

# --- tote page prints as a contents sheet ---
page = c.get("/totes/" + T).get_data(as_text=True)
assert "Print contents" in page and '<div class="grid noprint">' in page and '<details class="noprint">' in page

assert c.get("/totes/not-a-tote/count").status_code == 404

# --- activity: weekly counts ---
weeks = sales.by_week(fresh())
assert len(weeks) == 8 and weeks[0][0].weekday() == 0 and weeks[0][1][1] >= moved_today
check(c.get("/activity"), has=["By week", "(this week)", "Labels printed", "Shipped"])

# --- SKU stickers ---
check(c.get("/stickers?sku=MV-00005&skus=920+mv-99999"), has=["SKU stickers", "MV-00005", "MV-00920", '<svg', "Unknown SKU: MV-99999"])
assert c.get("/stickers?sku=MV-00005").get_data(as_text=True).count('class="sticker"') == 1
check(c.get("/items"), has=['data-stickers="/stickers"'])
check(c.get("/items/MV-00005"), has=["Print a SKU sticker"])

# --- packing station ---
pack_sku = orders.pick_list(fresh())[0]["sku"]
check(c.get("/pack"), has=["Pack", "Not packed yet", pack_sku])
check(c.post("/pack", data={"csrf": tok, "step": "PACKAGED", "sku": "http://mac.local:5050/items/" + pack_sku}, follow_redirects=True),
      has=[pack_sku + " packed"])
assert fresh().execute("select status from items where sku=?", (pack_sku,)).fetchone()[0] == "PACKAGED"
check(c.post("/pack", data={"csrf": tok, "step": "PACKAGED", "sku": pack_sku}, follow_redirects=True), has=["already packed"])
check(c.post("/pack", data={"csrf": tok, "step": "PACKAGED", "sku": "MV-00005"}, follow_redirects=True), has=["MV-00005 isn&#39;t waiting to ship (it&#39;s pending)"])
check(c.post("/pack", data={"csrf": tok, "step": "PACKAGED", "sku": "99999"}, follow_redirects=True), has=["no such item"])
assert c.post("/pack", data={"csrf": tok, "step": "DELIVERED", "sku": pack_sku}).status_code == 400
check(c.get("/picklist"), has=["Pack by SKU"])
pack2 = next(r["sku"] for r in orders.pick_list(fresh()) if r["status"] != "PACKAGED")
r = c.post("/pack", data={"csrf": tok, "step": "PACKAGED", "box": "Poly mailer 10x13", "sku": pack2})
assert "box=Poly" in r.headers["Location"], "the box stays filled in"
check(c.get(r.headers["Location"]), has=[pack2 + " packed in Poly mailer 10x13", '<option value="Poly mailer 10x13">'])
assert json.loads(fresh().execute("select data from events where entity_id=? and to_status='PACKAGED' order by id desc", (pack2,)).fetchone()[0]) == {"package": "Poly mailer 10x13"}

# --- item page: step through the tote ---
in_tote = db.on_hand(fresh(), T)
page = c.get("/items/" + in_tote[1]).get_data(as_text=True)
assert "2 of %d in %s" % (len(in_tote), T) in page and '"/items/%s" rel="prev"' % in_tote[0] in page, page[:200]
if len(in_tote) > 2:
    assert '"/items/%s" rel="next"' % in_tote[2] in page
assert 'rel="prev"' not in c.get("/items/" + in_tote[0]).get_data(as_text=True)

# --- find box: one match opens the item ---
one = next(t for (t,) in fresh().execute("select title from items where length(title) > 20 order by sku limit 50")
           if fresh().execute("select count(*) from items where sku like ? or title like ?", ["%" + t + "%"] * 2).fetchone()[0] == 1)
r = c.get("/find?q=" + one)
assert r.status_code == 302 and "/items/MV-" in r.headers["Location"], r.headers.get("Location")
assert "/items?q=" in c.get("/find?q=Disney").headers["Location"], "several matches show the list"

# --- error pages ---
r = c.get("/items/MV-99999")
assert r.status_code == 404 and "Not found" in r.get_data(as_text=True) and "Home</a>" in r.get_data(as_text=True)
r = sam.post("/users", data={"csrf": stok, "action": "add", "name": "zed", "role": "admin", "password": "x" * 10})
assert r.status_code == 403 and "Only admins can do that." in r.get_data(as_text=True)
r = c.post("/items/MV-00005", data={"csrf": "wrong"})
assert r.status_code == 400 and "Form expired" in r.get_data(as_text=True)
boom_app = create_app(db_path=S + "/ebay.db", batches_dir=S + "/batches", inbox_dir=S + "/inbox")
boom_app.config["PROPAGATE_EXCEPTIONS"] = False
@boom_app.route("/boom")
def boom():
    raise RuntimeError("test: this traceback is expected")
r = boom_app.test_client().get("/boom")
assert r.status_code == 500 and "Something went wrong" in r.get_data(as_text=True), r.get_data(as_text=True)[:300]

# --- home page: order sync button ---
check(c.get("/"), has=["Get new orders from eBay", 'name="back" value="/"', "Last checked"])
# A new sale of a listed item: quantity goes down, and at 0 the item is bought and on the pick list.
single, multi = [r[0] for r in fresh().execute(
    "select i.sku from items i join listings l on l.sku = i.sku where i.status = 'LISTED' and i.quantity = 1"
    " and not exists (select 1 from order_lines ol where ol.sku = i.sku) order by i.sku limit 2")]
listing_of = lambda sku: fresh().execute("select listing_id from listings where sku = ?", (sku,)).fetchone()[0]
with fresh() as conn:
    conn.execute("UPDATE items SET quantity = 3 WHERE sku = ?", (multi,))
def fake_order(n, sku, qty=1):
    return {"orderId": "TEST-%d" % n, "creationDate": "2026-11-11T08:00:00.000Z", "orderFulfillmentStatus": "NOT_STARTED",
            "pricingSummary": {"deliveryCost": {"value": "5.00"}, "total": {"value": "25.00"}},
            "lineItems": [{"lineItemId": "TESTLINE-%d" % n, "legacyItemId": listing_of(sku), "title": "t", "quantity": qty,
                           "lineItemCost": {"value": "20.00"}, "lineItemFulfillmentInstructions": {"shipByDate": "2026-11-14T07:59:59.000Z"}}]}
orders._fetch_orders = lambda days: iter([fake_order(1, single), fake_order(2, multi)])
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["2 orders checked, 2 new sales.", single + ": LISTED → BOUGHT"])
assert tuple(fresh().execute("select status, quantity from items where sku=?", (single,)).fetchone()) == ("BOUGHT", 0)
assert tuple(fresh().execute("select status, quantity from items where sku=?", (multi,)).fetchone()) == ("LISTED", 2)
check(c.get("/picklist"), has=[single])
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["2 orders checked, 0 new sales."])
assert fresh().execute("select quantity from items where sku=?", (multi,)).fetchone()[0] == 2, "a repeat sync doesn't count a sale twice"
orders._fetch_orders = lambda days: iter(())  # eBay faked: no orders, no network call
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["0 orders checked, 0 new sales."])
synced = fresh().execute("select at, user_id, data from events where action = 'synced' order by id desc").fetchone()
assert synced and synced[1] == 1 and json.loads(synced[2])["orders"] == 0, synced
check(c.get("/"), has=["Last checked " + synced[0].replace("T", " ")[:16]])

# --- order sync also ends items whose listing ended unsold on eBay (eBay faked) ---
reply = ET.fromstring("""<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack><UnsoldList>
  <ItemArray><Item><ItemID>333</ItemID><SKU>MV-3</SKU><Title>C</Title></Item></ItemArray>
  <PaginationResult><TotalNumberOfPages>2</TotalNumberOfPages></PaginationResult></UnsoldList></GetMyeBaySellingResponse>""")
assert trading.parse_unsold(reply) == ([{"listing_id": "333", "sku": "MV-3", "title": "C"}], 2)
assert trading.parse_unsold(ET.fromstring("<r/>")) == ([], 0)
ended_rows = fresh().execute("select i.sku, (select listing_id from listings where sku = i.sku order by listed_at desc limit 1)"
                             " from items i where i.status = 'LISTED' and exists (select 1 from listings where sku = i.sku)"
                             " order by i.sku limit 3").fetchall()
(end_sku, end_id), (relisted_sku, relisted_id), (missing_sku, missing_id) = ended_rows
trading.unsold_listings = lambda days=60: [{"listing_id": end_id, "sku": end_sku, "title": "a"},
                                           {"listing_id": relisted_id, "sku": relisted_sku, "title": "b"}]
trading.active_listings = lambda: [{"listing_id": "777000", "sku": relisted_sku, "quantity": 1, "title": "b again"}]
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=[end_sku + ": LISTED → ENDED (ended on eBay)"])
status_of = lambda sku: fresh().execute("select status from items where sku=?", (sku,)).fetchone()[0]
assert status_of(end_sku) == "ENDED", "ended unsold on eBay"
assert status_of(relisted_sku) == "LISTED", "relisted on eBay under the same SKU: still live"
assert status_of(missing_sku) == "LISTED", "only missing from the live list: left for a person"
ev = fresh().execute("select actor, user_id, data from events where entity_id = ? and action = 'status' order by id desc", (end_sku,)).fetchone()
assert ev[0] == "sync" and ev[1] == 1 and json.loads(ev[2])["why"] == "ended on eBay", ev
trading.active_listings = lambda: []
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True),
      has=["0 orders checked", "Couldn&#39;t check for ended listings"])
with fresh() as conn:  # put it back for the checks below
    db.set_status(conn, end_sku, "LISTED", "test")
trading.active_listings = lambda: [{"listing_id": "1", "sku": "x", "quantity": 1, "title": "x"}]
trading.unsold_listings = lambda days=60: []

# --- eBay "shipped" means a label was bought; USPS tracking says when it really left and arrived ---
from ebay import tracking  # noqa: E402
lbl_sku = fresh().execute("select sku from items where status = 'LISTED' and quantity = 1 and sku in (select sku from listings)"
                          " order by sku desc limit 1").fetchone()[0]
def shipped_order(n, sku):
    o = fake_order(n, sku); o["orderFulfillmentStatus"] = "FULFILLED"; return o
orders._fetch_orders = lambda days: iter([shipped_order(50, lbl_sku)])
fetched = []
orders._fetch_fulfillments = lambda oid: fetched.append(oid) or [
    {"shipmentTrackingNumber": "9400 1000 0000 0000 0000 01", "shippingCarrierCode": "USPS", "shippedDate": "2026-11-21T10:00:00.000Z"}]
tracking.configured = lambda: False
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=[lbl_sku + ": LISTED → LABEL_PRINTED"])
assert status_of(lbl_sku) == "LABEL_PRINTED", "a bought label isn't a package at the post office"
sh = fresh().execute("select tracking_number, carrier, label_at from shipments where order_id = 'TEST-50'").fetchone()
assert tuple(sh) == ("9400100000000000000001", "USPS", "2026-11-21T10:00:00"), tuple(sh)
check(c.get("/picklist"), has=[lbl_sku, "label: not scanned yet"])
c.post("/sync", data={"csrf": tok, "back": "/"})
assert fetched == ["TEST-50"], "the tracking number is read once per order"
label_only = {"statusCategory": "Pre-Shipment", "status": "Shipping Label Created, USPS Awaiting Item",
              "trackingEvents": [{"eventType": "Shipping Label Created, USPS Awaiting Item", "eventTimestamp": "2026-11-21T10:00:00"}]}
accepted = {"statusCategory": "Accepted", "status": "USPS in possession of item", "trackingEvents": label_only["trackingEvents"] + [
    {"eventType": "USPS in possession of item", "eventTimestamp": "2026-11-21T15:30:00Z"}]}
delivered = {"statusCategory": "Delivered", "status": "Delivered, In/At Mailbox", "trackingEvents": accepted["trackingEvents"] + [
    {"eventType": "Delivered, In/At Mailbox", "eventTimestamp": "2026-11-23T12:00:00"}]}
assert tracking.read(label_only)["scanned_at"] is None and tracking.read(label_only)["delivered_at"] is None
assert tracking.read(accepted)["scanned_at"] == "2026-11-21T15:30:00" and tracking.read(accepted)["delivered_at"] is None
assert tracking.read(delivered)["delivered_at"] == "2026-11-23T12:00:00"
with fresh() as conn:  # only the test shipment: the real copy's own would be tracked (and counted) too
    conn.execute("delete from shipments where order_id != 'TEST-50'")
tracking.configured = lambda: True
tracking._fetch = lambda n: label_only
c.post("/sync", data={"csrf": tok, "back": "/"})
assert status_of(lbl_sku) == "LABEL_PRINTED" and fresh().execute("select status from shipments where order_id = 'TEST-50'").fetchone()[0] \
    == "Shipping Label Created, USPS Awaiting Item"
assert not tracking.due(fresh()), "a shipment checked just now waits its turn"
with fresh() as conn:
    conn.execute("update shipments set checked_at = '2026-01-01T00:00:00'")
tracking._fetch = lambda n: accepted
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["USPS tracking: 1 dropped off, 0 delivered."])
assert status_of(lbl_sku) == "SENT_TO_POST_OFFICE"
ev = fresh().execute("select actor, data from events where entity_id = ? and action = 'status' order by id desc", (lbl_sku,)).fetchone()
assert ev[0] == "sync" and json.loads(ev[1])["carrier_status"] == "USPS in possession of item"
check(c.get("/items/" + lbl_sku), has=["USPS 9400100000000000000001: USPS in possession of item"])
with fresh() as conn:
    conn.execute("update shipments set checked_at = '2026-01-01T00:00:00'")
tracking._fetch = lambda n: delivered
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["USPS tracking: 0 dropped off, 1 delivered."])
assert status_of(lbl_sku) == "DELIVERED" and not tracking.due(fresh()), "delivered is the end"
def usps_down(n):
    raise RuntimeError("USPS answered 401: bad keys")
with fresh() as conn:
    conn.execute("update shipments set delivered_at = null, checked_at = null")
    db.set_status(conn, lbl_sku, "LABEL_PRINTED", "test")
tracking._fetch = usps_down
check(c.post("/sync", data={"csrf": tok, "back": "/"}, follow_redirects=True), has=["Couldn&#39;t check USPS tracking", "bad keys"])
assert status_of(lbl_sku) == "LABEL_PRINTED"
tracking.configured = lambda: False
orders._fetch_orders = lambda days: iter(())

# --- the seller's drafting notes go into every drafting prompt ---
notes_dir = S + "/notes"; os.makedirs(notes_dir)
assert drafter.seller_notes(notes_dir) == "", "no files, no notes"
open(notes_dir + "/ASSUMPTIONS.md", "w").write("- Working\n")
n = drafter.seller_notes(notes_dir)
assert "standing assumptions (ASSUMPTIONS.md):\n- Working" in n and "CHECKLIST" not in n, n
open(notes_dir + "/CHECKLIST.md", "w").write("- Say: see photos\n")
assert "checklist (CHECKLIST.md):\n- Say: see photos" in drafter.seller_notes(notes_dir)

# what the real drafter sends (Claude stubbed: it stops before any request)
class Sent(Exception): pass
class StubClaude:
    def __init__(self): self.messages, self.sent = self, []
    def stream(self, **kw): self.sent.append(kw); raise Sent()
stub = StubClaude()
try:
    drafter.draft(stub, "claude-opus-5-5", None, [], note="Chip on lid", tote_note="All teapots")
except Sent:
    pass
texts = [b["text"] for b in stub.sent[0]["messages"][0]["content"] if b["type"] == "text"]
assert texts[0].startswith("The tote note") and texts[0].endswith("All teapots") and "Chip on lid" in texts[1], texts
assert "tote note" in stub.sent[0]["system"][0]["text"] and "ASSUMPTIONS.md" in stub.sent[0]["system"][0]["text"]

# --- listing check (eBay faked) ---
reply = ET.fromstring("""<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack><ActiveList>
  <ItemArray><Item><ItemID>111</ItemID><SKU>MV-1</SKU><Title>A</Title><QuantityAvailable>2</QuantityAvailable>
  <PictureDetails><GalleryURL>https://i.ebayimg.com/images/g/A/s-l140.jpg</GalleryURL></PictureDetails></Item>
  <Item><ItemID>222</ItemID><Title>B</Title><Quantity>3</Quantity><SellingStatus><QuantitySold>1</QuantitySold></SellingStatus></Item></ItemArray>
  <PaginationResult><TotalNumberOfPages>5</TotalNumberOfPages></PaginationResult></ActiveList></GetMyeBaySellingResponse>""")
found, pages = trading.parse_active(reply)
assert pages == 5 and found == [{"listing_id": "111", "sku": "MV-1", "quantity": 2, "title": "A",
                                 "image": "https://i.ebayimg.com/images/g/A/s-l140.jpg"},
                                {"listing_id": "222", "sku": None, "quantity": 2, "title": "B", "image": None}], found
try:
    trading._call("EndItem", "")
    raise AssertionError("only read calls may go to the Trading API")
except api.ReadOnly:
    pass
listed_rows = fresh().execute("select i.sku, i.quantity, (select listing_id from listings where sku = i.sku order by listed_at desc limit 1)"
                              " from items i where i.status = 'LISTED' order by i.sku").fetchall()
gone_sku, gone_listing = listed_rows[0][0], listed_rows[0][2]
qty_sku = listed_rows[1][0]
fake_live = [{"listing_id": r[2], "sku": r[0], "quantity": r[1] + (5 if r[0] == qty_sku else 0), "title": "x"}
             for r in listed_rows[1:] if r[2]] + [{"listing_id": "999000111", "sku": "SH-1", "quantity": 1, "title": "Seller Hub thing"}]
trading.active_listings = lambda: fake_live
check(c.get("/checks"), has=["Check listings on eBay", "Last checked never"])
page = check(c.post("/listings/check", data={"csrf": tok}))
for h in ["Listed here, not live on eBay", gone_sku, "Mark ticked items Ended", "Quantity left differs", qty_sku,
          "Live on eBay, not in our records", "Seller Hub thing", "Nothing has changed yet"]:
    assert h in page, h
assert fresh().execute("select status from items where sku=?", (gone_sku,)).fetchone()[0] == "LISTED", "the check alone changes nothing"
assert 'name="qty_%s"' % qty_sku in page and "Use eBay's numbers" in page
was_qty = fresh().execute("select quantity from items where sku=?", (qty_sku,)).fetchone()[0]
check(c.post("/listings/quantities", data=MultiDict([("csrf", tok), ("sku", qty_sku), ("qty_" + qty_sku, str(was_qty + 5))]),
             follow_redirects=True), has=["Updated units left on 1 item."])
assert fresh().execute("select quantity from items where sku=?", (qty_sku,)).fetchone()[0] == was_qty + 5
check(c.get("/items/" + qty_sku), has=["quantity: %d → %d" % (was_qty, was_qty + 5)])
check(c.post("/listings/quantities", data=MultiDict([("csrf", tok), ("sku", qty_sku), ("qty_" + qty_sku, "-1")]),
             follow_redirects=True), has=["Bad quantity; nothing was changed."])
check(c.post("/listings/quantities", data=MultiDict([("csrf", tok), ("sku", "MV-01385"), ("qty_MV-01385", "2")]),
             follow_redirects=True), has=["MV-01385 isn&#39;t listed; nothing was changed."])
check(c.post("/items/bulk", data=MultiDict([("csrf", tok), ("back", "/checks"), ("action", "status"), ("status", "ENDED"),
                                            ("note", "not live on eBay (listing check)"), ("sku", gone_sku)]), follow_redirects=True))
assert fresh().execute("select status from items where sku=?", (gone_sku,)).fetchone()[0] == "ENDED"
assert "Last checked never" not in c.get("/checks").get_data(as_text=True)
trading.active_listings = lambda: []
check(c.post("/listings/check", data={"csrf": tok}, follow_redirects=True), has=["eBay returned no live listings at all"])
def broken():
    raise api.EbayError(401, "token lacks access")
trading.active_listings = broken
check(c.post("/listings/check", data={"csrf": tok}, follow_redirects=True), has=["Couldn&#39;t get listings from eBay"])

# --- item page: units still listed ---
listed_one = fresh().execute("select sku from items where status = 'LISTED' and quantity = 1 limit 1").fetchone()[0]
check(c.get("/items/" + listed_one), has=["Still listed</td><td>1 unit\n"])

# --- the 4x6 tote label style never leaks into other pages (it once drew the Sales captions as labels) ---
css = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "static", "style.css")).read()
assert not re.search(r"^\s*\.label\s*\{", css, re.M), "the 4x6 label style must be scoped to .tote-label"
check(c.get("/labels?codes=A2"), has=['class="tote-label"'])
check(c.get("/sales"), has=['<span class="label">Item sales'])

# --- JSON API (docs/API.md) ---
api_c = app.test_client()
r = api_c.get("/api/v1/me")
assert r.status_code == 401 and r.get_json() == {"error": {"code": "unauthorized", "message": "Sign in again."}}
r = api_c.post("/api/v1/auth/token", json={"name": "matt", "password": "nope", "device": "test phone"})
assert r.status_code == 401 and r.get_json()["error"]["message"] == "Wrong name or password."
r = api_c.post("/api/v1/auth/token", json={"name": "Matt", "password": "testpass123", "device": "test phone"})
assert r.status_code == 201, r.get_data(as_text=True)
api_tok = r.get_json()["token"]
H = {"Authorization": "Bearer " + api_tok}
assert api_c.get("/api/v1/me", headers=H).get_json() == {"user": {"id": 1, "name": "matt", "role": "admin"}}
assert fresh().execute("select count(*) from api_tokens where token_hash = ?", (api_tok,)).fetchone()[0] == 0, "only a hash is stored"
assert fresh().execute("select data from events where action = 'signed_in' and actor = 'api' order by id desc").fetchone()[0].count("test phone")
r = api_c.get("/api/v1/items?status=LISTED&limit=5", headers=H).get_json()
assert len(r["items"]) == 5 and r["total"] > 5 and all(i["status"] == "LISTED" for i in r["items"]) and r["filters"] == {"status": "LISTED"}
r = api_c.get("/api/v1/items/5", headers=H).get_json()
assert r["item"]["sku"] == "MV-00005" and isinstance(r["history"], list) and "listings" in r and "sales" in r
r = api_c.get("/api/v1/items/MV-99999", headers=H)
assert r.status_code == 404 and r.get_json()["error"] == {"code": "not_found", "message": "No item MV-99999."}
r = api_c.get("/api/v1/totes?sort=on_hand&dir=desc", headers=H).get_json()
assert r["totes"] and r["next_free"] and r["totes"][0]["on_hand"] >= r["totes"][-1]["on_hand"]
r = api_c.get("/api/v1/totes/" + T.lower(), headers=H).get_json()
assert r["tote"]["code"] == T and [i["sku"] for i in r["items"]] == db.on_hand(fresh(), T)
assert api_c.get("/api/v1/nothing-here", headers=H).get_json()["error"]["code"] == "not_found"
assert api_c.post("/api/v1/me", headers=H).status_code == 405, "no CSRF needed, but wrong methods are still refused"
# Sign out revokes the token; a new password does too.
assert api_c.delete("/api/v1/auth/token", headers=H).status_code == 204
assert api_c.get("/api/v1/me", headers=H).status_code == 401
check(c.post("/users", data={"csrf": tok, "action": "add", "name": "apiuser", "role": "lister", "password": "apipass123"}, follow_redirects=True),
      has=["Added apiuser"])
au_tok = api_c.post("/api/v1/auth/token", json={"name": "apiuser", "password": "apipass123"}).get_json()["token"]
assert api_c.get("/api/v1/me", headers={"Authorization": "Bearer " + au_tok}).get_json()["user"]["role"] == "lister"
check(c.post("/users", data={"csrf": tok, "action": "password", "name": "apiuser", "password": "apipass999"}, follow_redirects=True))
assert api_c.get("/api/v1/me", headers={"Authorization": "Bearer " + au_tok}).status_code == 401, "a new password ends app sign-ins"
H = {"Authorization": "Bearer " + api_c.post("/api/v1/auth/token", json={"name": "matt", "password": "testpass123"}).get_json()["token"]}

# --- API: changing items (same code as the website's forms) ---
cdb = db.connect(S + "/ebay.db")
listed = [r[0] for r in cdb.execute("SELECT sku FROM items WHERE status = 'LISTED' AND price > 5 AND missing_since IS NULL ORDER BY sku LIMIT 3")]
offebay = cdb.execute("SELECT sku FROM items WHERE status IN (%s) ORDER BY sku LIMIT 1" % ",".join("?" * len(db.OFF_EBAY)), db.OFF_EBAY).fetchone()[0]
cdb.close()
I = "/api/v1/items/"
r = api_c.post(I + listed[0] + "/move", headers=H, json={"tote": "q8"}); assert r.status_code == 200, r.data
assert r.get_json()["item"]["tote"] == "Q8" and r.get_json()["done"] == "Moved 1 item to Q8."
assert api_c.post(I + listed[0] + "/move", headers=H, json={"tote": "??"}).get_json()["error"]["code"] == "bad_request"
assert api_c.post(I + "MV-99999/move", headers=H, json={"tote": "Q8"}).status_code == 404
assert api_c.post(I + listed[0] + "/explode", headers=H).status_code == 404
r = api_c.post(I + listed[0] + "/missing", headers=H, json={"missing": True, "note": "not in Q8"}).get_json()
assert r["item"]["missing_since"]
assert not api_c.post(I + listed[0] + "/missing", headers=H, json={"missing": False}).get_json()["item"]["missing_since"]
r = api_c.patch(I + listed[0], headers=H, json={"notes": "scuff on lid", "cost": "$2.50"}).get_json()
assert r["changed"] == ["cost", "notes"] and r["item"]["cost"] == 2.5
assert api_c.patch(I + listed[0], headers=H, json={"price": 1}).status_code == 400, "live items' prices follow eBay"
assert api_c.patch(I + listed[0], headers=H, json={"cost": "abc"}).status_code == 400
r = api_c.patch(I + offebay, headers=H, json={"title": "Corrected title"}).get_json()
assert r["changed"] == ["title"] and r["item"]["title"] == "Corrected title"
assert api_c.post(I + listed[1] + "/price-suggestion", headers=H, json={"price": 4.99}).status_code == 201
assert api_c.post(I + listed[1] + "/price-suggestion", headers=H, json={"price": 0}).status_code == 400
assert api_c.post(I + listed[1] + "/price-applied", headers=H, json={"price": 4.99}).get_json()["item"]["price"] == 4.99
r = api_c.post(I + "bulk", headers=H, json={"skus": [listed[1], listed[2].lower(), "MV-99999"], "action": "move", "tote": "Q8"})
assert r.status_code == 400 and "MV-99999" in r.get_json()["error"]["message"]
cdb = db.connect(S + "/ebay.db")
assert cdb.execute("SELECT l.code FROM items i JOIN locations l ON l.id = i.location_id WHERE sku = ?", (listed[1],)).fetchone()[0] != "Q8", "all or nothing"
r = api_c.post(I + "bulk", headers=H, json={"skus": [listed[1], listed[2]], "action": "drop", "percent": 15}).get_json()
assert r["done"].startswith("Suggested a 15% lower price for 2 items")
r = api_c.post(I + "bulk", headers=H, json={"skus": [listed[1], listed[2]], "action": "move", "tote": "Q8"}).get_json()
assert r["done"] == "Moved 2 items to Q8."
ev = cdb.execute("SELECT actor, user_id FROM events WHERE entity_id = ? AND action = 'moved' ORDER BY id DESC LIMIT 1", (listed[2],)).fetchone()
assert tuple(ev) == ("api", 1), "API changes are recorded with who made them"
cdb.close()
assert api_c.post(I + "bulk", headers=H, json={"skus": "MV-1", "action": "move"}).status_code == 400

# --- API: totes, shipping, eBay reads ---
r = api_c.post("/api/v1/totes/q8/count", headers=H, json={"here": [listed[0], listed[1]], "extra": [offebay], })
assert r.status_code == 200, r.data
r = r.get_json(); assert r["missing"] == [listed[2]] and r["moved_in"] == [offebay] and "Q8 counted" in r["message"]
assert api_c.post("/api/v1/totes/Q8/count", headers=H, json={"here": [], "extra": ["MV-99999"]}).status_code == 400
assert api_c.post("/api/v1/totes/Q8/count", headers=H, json={"here": "x"}).status_code == 400
assert api_c.post("/api/v1/totes/Q8/checked", headers=H).status_code == 204
assert api_c.post("/api/v1/totes/nope!/checked", headers=H).status_code == 404
assert api_c.post("/api/v1/totes/consolidate", headers=H, json={"codes": ["Q8", "Q6"], "into": T}).status_code == 400, \
    "won't pour into a tote that already has things in it"
r = api_c.post("/api/v1/totes/consolidate", headers=H, json={"codes": ["Q8", "Q7"], "into": "Q7"}).get_json()
assert r["into"] == "Q7" and r["moved"] >= 3, r
assert api_c.post("/api/v1/totes/Q7/split", headers=H, json={"plan": {"MV-99999": "Q6"}}).status_code == 400
assert api_c.post("/api/v1/totes/Q7/split", headers=H, json={"plan": {listed[0]: "Q6"}}).get_json()["moved"] == 1
pl = api_c.get("/api/v1/picklist", headers=H).get_json()
assert pl["total"] == len(pl["items"]) and "last_sync" in pl
if pl["items"]:
    ps = pl["items"][0]["sku"]; was = pl["items"][0]["status"]
    r = api_c.post("/api/v1/pack", headers=H, json={"skus": [ps, listed[1]], "step": "PACKAGED", "box": "Box 1"}).get_json()
    assert r["changed"] == ([ps] if was != "PACKAGED" else []) and listed[1] in r["skipped"], r
    assert api_c.post("/api/v1/pack", headers=H, json={"sku": ps, "step": was}).status_code == 200  # put it back
assert api_c.post("/api/v1/pack", headers=H, json={"sku": listed[1], "step": "DELIVERED"}).status_code == 400
r = api_c.post("/api/v1/sync/orders", headers=H).get_json()
assert r["orders"] == 0 and r["tracking"] is None and r["tracking_error"] is None, "eBay faked: no orders; no USPS keys: no tracking"
assert api_c.post("/api/v1/sync/listings", headers=H).get_json()["error"]["code"] == "ebay_error"
trading.active_listings = lambda: fake_live
r = api_c.post("/api/v1/sync/listings", headers=H).get_json()
assert r["live"] == len(fake_live) and isinstance(r["not_live"], list) and isinstance(r["quantity"], list)
trading.active_listings = broken
cdb = db.connect(S + "/ebay.db"); q1 = cdb.execute("SELECT quantity FROM items WHERE sku = ?", (listed[1],)).fetchone()[0] or 0; cdb.close()
r = api_c.post("/api/v1/listings/quantities", headers=H, json={"quantities": {listed[1]: q1 + 1}})
assert r.get_json() == {"changed": 1}, r.data
assert api_c.post("/api/v1/listings/quantities", headers=H, json={"quantities": {listed[1]: -1}}).status_code == 400
assert api_c.post("/api/v1/listings/quantities", headers=H, json={"quantities": {offebay: 1}}).status_code == 400

# --- API: reports and people ---
home = api_c.get("/api/v1/home", headers=H).get_json()
assert home["counts"]["LISTED"] > 0 and "to_ship" in home and isinstance(home["today"], list)
keys = {a["key"]: a for a in home["attention"]}
assert keys["missing"]["list"] == "items" and keys["missing"]["filters"] == {"status": "MISSING"}, keys.get("missing")
assert all(a["count"] > 0 for a in home["attention"])
web_home = c.get("/").get_data(as_text=True)
assert keys["missing"]["what"] in web_home, "the app and the website show the same list"
ch = api_c.get("/api/v1/checks", headers=H).get_json()
assert len(ch["checks"]) >= 8 and all({"what", "why", "items"} <= set(x) for x in ch["checks"]) and ch["last_listing_check"]
sr = api_c.get("/api/v1/sales", headers=H).get_json()
assert {"summary", "months", "bands", "active"} <= set(sr) and sr["months"]
ac = api_c.get("/api/v1/activity?q=" + listed[2].lower() + "&limit=5", headers=H).get_json()
assert ac["events"] and all(e["entity_id"] == listed[2] for e in ac["events"]) and len(ac["events"]) <= 5
assert any(e["action"] == "moved" and e["user"] == "matt" and isinstance(e["data"], dict) for e in ac["events"])
us = api_c.get("/api/v1/users", headers=H).get_json()
assert "matt" in [u["name"] for u in us["users"]] and "password_hash" not in json.dumps(us)
r = api_c.post("/api/v1/users", headers=H, json={"action": "add", "name": "appworker", "role": "shipper", "password": "longenough1"})
assert r.get_json() == {"done": "Added appworker (shipper)."}, r.data
wk = {"Authorization": "Bearer " + api_c.post("/api/v1/auth/token", json={"name": "appworker", "password": "longenough1"}).get_json()["token"]}
assert api_c.post("/api/v1/users", headers=wk, json={"action": "disable", "name": "matt"}).status_code == 403
assert api_c.post("/api/v1/users", headers=H, json={"action": "disable", "name": "matt"}).status_code == 400, "not yourself"
assert api_c.post("/api/v1/users", headers=H, json={"action": "disable", "name": "appworker"}).status_code == 200
assert api_c.get("/api/v1/me", headers=wk).status_code == 401, "a turned-off account's app sign-in stops"
r = api_c.post("/api/v1/users", headers=H, json={"action": "password", "name": "matt", "password": "testpass123"})
assert r.status_code == 200 and api_c.get("/api/v1/me", headers=H).status_code == 200, "changing your own password keeps this device signed in"
assert c.get("/").status_code == 302, "but the website sign-in ends"
c, tok = sign_in("matt", "testpass123")

# --- API: the camera flow (a tote shot item by item) ---
r = api_c.post("/api/v1/batches", headers=H, json={"tote": "Q9"})
assert r.status_code == 201, r.data
cb = r.get_json()["batch"]; cbid = cb["id"]
assert cb["tote"] == "Q9" and cb["source"] == "app" and cb["items"] == [] and cb["finished_at"] is None
assert api_c.post("/api/v1/batches", headers=H, json={"tote": "not a tote"}).status_code == 400
nb = api_c.post("/api/v1/batches", headers=H, json={}).get_json()["batch"]
assert nb["tote"], "no tote given: the next free one"
r = api_c.post("/api/v1/batches/%d/items" % cbid, headers=H); assert r.status_code == 201, r.data
sku1 = r.get_json()["sku"]
sku2 = api_c.post("/api/v1/batches/%d/items" % cbid, headers=H).get_json()["sku"]
assert sku1 != sku2 and sku1.startswith("MV-")
JPG = b"\xff\xd8\xff\xe0fakejpeg"
PH = "/api/v1/batches/%d/items/%s/photos/%s"
r = api_c.put(PH % (cbid, sku1, "aaaaaaaa-1"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG)
assert r.status_code == 201 and r.get_json()["added"], r.data
r = api_c.put(PH % (cbid, sku1, "aaaaaaaa-1"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG)
assert r.status_code == 200 and not r.get_json()["added"], "a retried upload is not a second photo"
from io import BytesIO
r = api_c.put(PH % (cbid, sku2, "bbbbbbbb-1"), headers=H,
              data={"photo": (BytesIO(JPG), "x.jpg", "image/jpeg")}, content_type="multipart/form-data")
assert r.status_code == 201, r.data
assert api_c.put(PH % (cbid, sku2, "short"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG).status_code == 400
assert api_c.put(PH % (cbid, sku2, "cccccccc-1"), headers={**H, "Content-Type": "text/plain"}, data=b"hi").status_code == 400
# swipe back to item 1: another photo, a note, a new order
api_c.put(PH % (cbid, sku1, "aaaaaaaa-2"), headers={**H, "Content-Type": "image/png"}, data=b"\x89PNGfake")
r = api_c.patch("/api/v1/batches/%d/items/%s" % (cbid, sku1), headers=H, json={
    "note": {"tags": ["Untested", "Has original box"], "text": "Not tested; chip on the base. 'quotes' & <tags> are fine"},
    "photos": [sku1 + "-aaaaaaaa-2.png", sku1 + "-aaaaaaaa-1.jpg"]})
assert r.status_code == 200, r.data
it1 = r.get_json()["batch"]["items"][0]
assert it1["sku"] == sku1 and [p["file"] for p in it1["photos"]] == [sku1 + "-aaaaaaaa-2.png", sku1 + "-aaaaaaaa-1.jpg"]
assert it1["note"]["tags"] == ["Untested", "Has original box"] and "<tags>" in it1["note"]["text"]
assert api_c.patch("/api/v1/batches/%d/items/%s" % (cbid, sku1), headers=H, json={"photos": []}).status_code == 400
photo_url = it1["photos"][1]["url"]
assert api_c.get(photo_url, headers=H).data == JPG
assert api_c.get(photo_url).status_code == 401, "photos need a token too"
assert os.path.exists(os.path.join(S, "batches", cb["name"], "photos", sku1 + "-aaaaaaaa-1.jpg")), "photos go in the app's batches folder"
assert api_c.delete(PH % (cbid, sku1, "aaaaaaaa-2"), headers=H).status_code == 204
# an item started by mistake
sku3 = api_c.post("/api/v1/batches/%d/items" % cbid, headers=H).get_json()["sku"]
assert api_c.delete("/api/v1/batches/%d/items/%s" % (cbid, sku3), headers=H).status_code == 204
cdb = db.connect(S + "/ebay.db"); assert cdb.execute("SELECT 1 FROM items WHERE sku = ?", (sku3,)).fetchone() is None, "really deleted"
assert cdb.execute("SELECT user_id FROM events WHERE entity_id = ? AND action = 'scrapped'", (sku3,)).fetchone()[0] == 1
assert int(db.next_sku(cdb)[3:]) > int(sku3[3:]), "its SKU isn't handed out again"
row = cdb.execute("SELECT i.status, l.code FROM items i JOIN locations l ON l.id = i.location_id WHERE sku = ?", (sku1,)).fetchone()
assert tuple(row) == ("PENDING", "Q9"), tuple(row)
assert cdb.execute("SELECT user_id FROM events WHERE entity_id = ? ORDER BY id LIMIT 1", (sku1,)).fetchone()[0] == 1, "who started it"
cdb.close()
r = api_c.post("/api/v1/batches/%d/finish" % cbid, headers=H).get_json()["batch"]
assert r["finished_at"] and [i["sku"] for i in r["items"]] == [sku1, sku2]
assert api_c.post("/api/v1/batches/%d/items" % cbid, headers=H).status_code == 400, "a finished tote takes no new items"
assert api_c.patch("/api/v1/batches/%d/items/%s" % (cbid, sku2), headers=H, json={"note": {"tags": ["Untested"]}}).status_code == 200, \
    "but its items can still be fixed until they're drafted"
open_ids = [b["id"] for b in api_c.get("/api/v1/batches?open=1", headers=H).get_json()["batches"]]
assert nb["id"] in open_ids and cbid not in open_ids
assert api_c.get("/api/v1/batches/999999", headers=H).status_code == 404
assert api_c.post("/api/v1/batches/999999/items", headers=H).status_code == 404
tags = api_c.get("/api/v1/note-tags", headers=H).get_json()
assert tags["recent"][0] == "Untested" and "Tested, works" in tags["standard"]

# --- API: Create drafts (Claude faked; runs inline instead of in a thread) ---
drafted_calls = []
def fake_draft(claude, model, divider, photos, tote=None, effort="medium", note=None, tote_note=None):
    drafted_calls.append((model, [os.path.basename(p) for p in photos], note))
    tote_notes.append(tote_note)
    if "bbbbbbbb" in photos[0] and len(drafted_calls) < 3:
        raise RuntimeError("Claude stopped early (max_tokens)")
    return ({"whiteboard_notes": note, "title": "Drafted " + os.path.basename(photos[0])[:8], "condition": "USED_GOOD",
             "price": 12.5, "needs_check": ["Does it work?"], "photos": ["must not replace the phone's photos"],
             "drafted_by": {"model": model, "cost_usd": 0.1}}, {"model": model, "cost_usd": 0.1})
drafter.draft, drafter.client = fake_draft, lambda: "fake claude"
app.config["JOBS_INLINE"] = True
tote_notes = []
# the tote note: written once for the whole batch, handed to the drafter with every item
TB = "/api/v1/batches/%d" % cbid
assert api_c.patch(TB, headers=H, json={}).status_code == 400
assert api_c.patch(TB, headers=H, json={"note": "just text"}).status_code == 400
assert api_c.patch(TB, headers=H, json={"note": {"tags": [1]}}).status_code == 400
assert api_c.get(TB, headers=H).get_json()["batch"]["note"] == {"tags": [], "text": ""}
r = api_c.patch(TB, headers=H, json={"note": {"tags": ["Sealed"], "text": "All Funko Pops, 2019"}})
assert r.status_code == 200 and r.get_json()["batch"]["note"] == {"tags": ["Sealed"], "text": "All Funko Pops, 2019"}, r.data
assert api_c.patch("/api/v1/batches/999999", headers=H, json={"note": {"text": "x"}}).status_code == 404
ev = fresh().execute("select user_id, data from events where action = 'tote_note' order by id desc").fetchone()
assert ev[0] == 1 and json.loads(ev[1])["note"] == "Sealed\nAll Funko Pops, 2019", ev
assert api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [nb["id"]]}).status_code == 400, "finish the tote first"
assert api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [999999]}).status_code == 404
assert api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [cbid], "model": "gpt"}).status_code == 400
api_c.post("/api/v1/users", headers=H, json={"action": "add", "name": "appshipper", "role": "shipper", "password": "longenough2"})
shp = {"Authorization": "Bearer " + api_c.post("/api/v1/auth/token", json={"name": "appshipper", "password": "longenough2"}).get_json()["token"]}
assert api_c.post("/api/v1/batches/drafts", headers=shp, json={"batches": [cbid]}).status_code == 403, "shippers don't spend Claude money"
r = api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [cbid]})
assert r.status_code == 202, r.data
r = r.get_json(); job = r["job"]
assert r["estimate_usd"] == 0.2 and job["total"] == 2 and job["params"]["model"] == "claude-opus-5-5"
job = api_c.get("/api/v1/jobs/%d" % job["id"], headers=H).get_json()["job"]
assert job["status"] == "done" and job["done"] == 2 and [e["sku"] for e in job["errors"]] == [sku2], job
assert drafted_calls[0] == ("claude-opus-5-5", [sku1 + "-aaaaaaaa-1.jpg"], "Untested; Has original box\nNot tested; chip on the base. 'quotes' & <tags> are fine")
assert tote_notes and set(tote_notes) == {"Sealed\nAll Funko Pops, 2019"}, tote_notes
items_now = {i["sku"]: i for i in api_c.get("/api/v1/batches/%d" % cbid, headers=H).get_json()["batch"]["items"]}
assert items_now[sku1]["drafted"] and items_now[sku1]["draft"]["title"].startswith("Drafted") and not items_now[sku2]["drafted"]
assert [p["file"] for p in items_now[sku1]["photos"]] == [sku1 + "-aaaaaaaa-1.jpg"], "the phone's photos are kept"
assert api_c.patch("/api/v1/batches/%d/items/%s" % (cbid, sku1), headers=H, json={"note": {"text": "x"}}).status_code == 400, \
    "a drafted item is edited on the review page"
cdb = db.connect(S + "/ebay.db")
assert tuple(cdb.execute("SELECT title, price, status FROM items WHERE sku = ?", (sku1,)).fetchone()) == ("Drafted " + sku1, 12.5, "PENDING")
assert cdb.execute("SELECT user_id FROM events WHERE entity_id = ? AND action = 'drafted'", (sku1,)).fetchone()[0] == 1
cdb.close()
r = api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [cbid]}).get_json()
assert r["job"]["total"] == 1 and r["job"]["status"] == "done" and not r["job"]["errors"], "starting again drafts only what's left"
assert api_c.post("/api/v1/batches/drafts", headers=H, json={"batches": [cbid]}).status_code == 400, "nothing left to draft"
assert len(api_c.get("/api/v1/jobs", headers=H).get_json()["jobs"]) >= 2
check(c.get("/drafts"), has=[cb["name"]])
check(c.get("/drafts/" + cb["name"]), has=["Drafted " + sku1])
cdb = db.connect(S + "/ebay.db")
with cdb:
    stale = cdb.execute("INSERT INTO jobs (kind, params, status, total, created_at, heartbeat_at) VALUES"
                        " ('drafts', '{\"skus\": []}', 'running', 5, '2026-01-01T00:00:00', '2026-01-01T00:00:00')").lastrowid
cdb.close()
assert api_c.get("/api/v1/jobs/%d" % stale, headers=H).get_json()["job"]["status"] == "interrupted"

# --- API: reviewing and publishing drafts ---
d = api_c.get("/api/v1/drafts/" + sku1.lower(), headers=H).get_json()
assert d["sku"] == sku1 and d["batch"] == cb["name"] and d["state"] == "needs work" and d["problems"] == ["No category"], d["problems"]
assert d["draft"]["needs_check"] == ["Does it work?"], "questions are shown, but don't make it need work"
assert d["photos"][0]["url"].startswith("/api/v1/photos/")
assert api_c.get("/api/v1/drafts/MV-99999", headers=H).status_code == 404
DP = "/api/v1/drafts/" + sku1
assert api_c.patch(DP, headers=H, json={"title": "No version"}).status_code == 400
assert api_c.patch(DP, headers=H, json={"version": d["version"], "title": "x" * 81}).status_code == 400
assert api_c.patch(DP, headers=H, json={"version": d["version"], "condition": "MINT"}).status_code == 400
assert api_c.patch(DP, headers=H, json={"version": d["version"], "package": {"weight_oz": "heavy"}}).status_code == 400
r = api_c.patch(DP, headers=H, json={"version": d["version"], "title": "Fixed title", "needs_check": [], "category_id": "12345",
                                     "price": "9.99", "aspects": {"Brand": ["Acme", ""], "Empty": []}, "package": {"weight_oz": 20}})
assert r.status_code == 200, r.data
r = r.get_json()
assert r["state"] == "ready" and set(r["changed"]) == {"title", "needs_check", "category_id", "price", "aspects", "package"}, r
assert r["draft"]["aspects"] == {"Brand": ["Acme"]} and r["draft"]["package"]["weight_oz"] == 20 and r["draft"]["price"] == 9.99
r2 = api_c.patch(DP, headers=H, json={"version": d["version"], "title": "Stale edit"})
assert r2.status_code == 409 and r2.get_json()["current"]["draft"]["title"] == "Fixed title", "an old version never overwrites"
cdb = db.connect(S + "/ebay.db"); assert cdb.execute("SELECT title, price FROM items WHERE sku = ?", (sku1,)).fetchone()[0] == "Fixed title"
assert cdb.execute("SELECT actor, user_id FROM events WHERE entity_id = ? AND action = 'edited' ORDER BY id DESC", (sku1,)).fetchone()[0] == "api"
cdb.close()
v = api_c.patch(DP, headers=H, json={"version": r["version"], "needs_check": ["Does it work?"]}).get_json()["version"]
assert api_c.post(DP + "/answers", headers=H, json={"version": v, "answers": "yes"}).status_code == 400
assert api_c.post(DP + "/answers", headers=H, json={"answers": []}).status_code == 400
r = api_c.post(DP + "/answers", headers=H, json={"version": v, "answers": [{"question": "Does it work?", "answer": "Yes, tested"}]})
assert r.status_code == 200, r.data
r = r.get_json()
assert r["summary"] == "Set to new, sealed." and r["draft"]["needs_check"] == ["Which year?"] and "answers" in r["changed"], r
assert api_c.post(DP + "/answers", headers=H, json={"version": v, "answers": [{"question": "Which year?", "answer": "1999"}]}).status_code == 409
v = api_c.patch(DP, headers=H, json={"version": r["version"], "needs_check": ["Q one?", "Q two?"]}).get_json()["version"]
assert api_c.post(DP + "/skip", headers=H, json={"version": v - 1, "all": True}).status_code == 409
assert api_c.post(DP + "/skip", headers=H, json={"version": v, "questions": "Q one?"}).status_code == 400
r = api_c.post(DP + "/skip", headers=shp, json={"version": v, "questions": ["Q one?"]}).get_json()
assert r["draft"]["needs_check"] == ["Q two?"] and r["draft"]["skipped_questions"][0]["question"] == "Q one?", "anyone may skip: it's free"
r = api_c.post(DP + "/skip", headers=H, json={"version": r["version"], "all": True}).get_json()
assert r["draft"]["needs_check"] == [] and len(r["draft"]["skipped_questions"]) == 2
v = api_c.patch(DP, headers=H, json={"version": r["version"], "needs_check": [], "title": "Fixed title", "condition": "USED_GOOD"}).get_json()["version"]
# drafts to review, price estimates, relists and printing, for the app
ds = api_c.get("/api/v1/drafts", headers=H).get_json()["batches"]
mine = next(b for b in ds if b["name"] == cb["name"])
assert mine["tote"] == "Q9" and mine["total"] >= 2 and {"ready", "needs_work", "published", "skipped", "open"} <= set(mine), mine
bi = api_c.get("/api/v1/drafts/batches/" + cb["name"], headers=H).get_json()
row = next(i for i in bi["items"] if i["sku"] == sku1)
assert row["title"] == "Fixed title" and row["state"] in ("ready", "needs work") and row["photo"].startswith("/api/v1/photos/"), row
assert api_c.get("/api/v1/drafts/batches/nope", headers=H).status_code == 404
d = api_c.get(DP, headers=H).get_json()
assert {"value": "NEW", "label": "New"} in d["conditions"]
before = len(calls)
r = api_c.post(DP + "/comps", headers=H)
assert r.status_code == 200 and calls[before:] == [("comps", {sku1}, 1)], (r.data, calls[before:])
rl = api_c.get("/api/v1/relists", headers=H).get_json()
assert isinstance(rl["pairs"], list) and isinstance(rl["unlinked"], list)
html = api_c.get("/api/v1/print/labels?codes=Q9", headers=H)
assert html.status_code == 200 and "Q9" in html.get_data(as_text=True) and "<svg" in html.get_data(as_text=True)
assert 'class="top"' not in html.get_data(as_text=True), "no website menu on a page the app prints"
assert "window.print()" not in html.get_data(as_text=True), "nor the website's own print form"
assert api_c.get("/api/v1/print/labels", headers=H).status_code == 400
assert api_c.get("/api/v1/print/labels?codes=Q9").status_code == 401, "printing needs the app's sign-in"
html = api_c.get("/api/v1/print/stickers?skus=" + sku1, headers=H).get_data(as_text=True)
assert sku1 in html and "<svg" in html
assert api_c.get("/api/v1/print/stickers?skus=MV-99999", headers=H).status_code == 404
assert api_c.post("/api/v1/drafts/publish", headers=shp, json={"skus": [sku1]}).status_code == 403
calls.clear()
r = api_c.post("/api/v1/drafts/publish", headers=H, json={"skus": [sku1, sku2]}).get_json()
assert calls == [({sku1}, 1, "api")] and "published as listing 999 (fake)" in r["messages"][0] and sku2 in r["not_ready"], (calls, r)
real_publish = listings.publish
def read_only_publish(*a, **k):
    raise api.ReadOnly("publishing")
listings.publish = read_only_publish
r = api_c.post("/api/v1/drafts/publish", headers=H, json={"skus": [sku1]})
assert r.status_code == 502 and r.get_json()["error"]["code"] == "read_only"
listings.publish = real_publish

# --- website: an app batch whose items aren't drafted yet ---
ub = api_c.post("/api/v1/batches", headers=H, json={"tote": "Q5"}).get_json()["batch"]
usku = api_c.post("/api/v1/batches/%d/items" % ub["id"], headers=H).get_json()["sku"]
api_c.put(PH % (ub["id"], usku, "dddddddd-1"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG)
api_c.patch("/api/v1/batches/%d/items/%s" % (ub["id"], usku), headers=H, json={"note": {"tags": ["Lot / bundle"], "text": "3 mugs"}})
page = check(c.get("/drafts"), has=[ub["name"]])
page = check(c.get("/drafts/" + ub["name"]), has=[usku, "Not drafted yet"])
page = check(c.get("/drafts/%s/%s" % (ub["name"], usku)), has=[usku])
check(c.get("/items/" + usku), has=[usku])

# --- nav shows where you are ---
for page, label in [("/items", "Items"), ("/items/MV-00005", "Items"), ("/totes", "Totes"), ("/picklist", "Pick list"), ("/checks", "Checks")]:
    current = re.findall(r'aria-current="page">([^<]+)<', c.get(page).get_data(as_text=True))
    assert current == [label], (page, current)

# --- data checks ---
conn = fresh()
saved = [tuple(r) for r in conn.execute("SELECT sku, title, status, price FROM items WHERE sku IN ('MV-00005', 'MV-01385')")]
with conn:
    conn.execute("UPDATE items SET title = ? WHERE sku = 'MV-00005'", ("x" * 85,))
    conn.execute("UPDATE items SET status = 'LISTED', price = NULL WHERE sku = 'MV-01385'")
check(c.get("/checks"), has=["Title over 80 characters", "85 characters", "MV-00005", "Listed with no price", "MV-01385", "No problems:"])
check(c.get("/checks"), has=['name="sku" value="MV-00005"', "Set status", 'name="back" value="/checks?"'])
check(c.get("/"), has=["record problem", "/checks"])
with conn:
    conn.executemany("UPDATE items SET title = ?, status = ?, price = ? WHERE sku = ?", [(t, st, p, sku) for sku, t, st, p in saved])
assert "85 characters" not in c.get("/checks").get_data(as_text=True)

# --- people and roles ---
check(c.get("/users"), has=["People", "Add someone", "sam", "lister"])
check(sam.get("/users"), has=["People"])
assert "Add someone" not in sam.get("/users").get_data(as_text=True), "only admins see the controls"
assert sam.post("/users", data={"csrf": stok, "action": "add", "name": "eve", "role": "admin", "password": "x" * 10}).status_code == 403
check(c.post("/users", data={"csrf": tok, "action": "add", "name": "Kim", "role": "shipper", "password": "short"}, follow_redirects=True), has=["at least 8"])
check(c.post("/users", data={"csrf": tok, "action": "add", "name": "Kim", "role": "shipper", "password": "kimpass123"}, follow_redirects=True), has=["Added kim (shipper)"])
check(c.post("/users", data={"csrf": tok, "action": "add", "name": "kim", "role": "shipper", "password": "kimpass123"}, follow_redirects=True), has=["already a kim"])
kim, ktok = sign_in("kim", "kimpass123")
# shippers can't publish
assert kim.post("/drafts/batch1/publish", data={"csrf": ktok}).status_code == 403
check(c.post("/users", data={"csrf": tok, "action": "disable", "name": "kim"}, follow_redirects=True), has=["turned off"])
assert kim.get("/").status_code == 302, "a turned-off account is signed out"
check(c.post("/users", data={"csrf": tok, "action": "disable", "name": "matt"}, follow_redirects=True), has=["your own account"])
check(c.post("/users", data={"csrf": tok, "action": "role", "name": "matt", "role": "lister"}, follow_redirects=True), has=["your own admin role"])
check(c.post("/users", data={"csrf": tok, "action": "enable", "name": "kim"}, follow_redirects=True), has=["back on"])
kim, ktok = sign_in("kim", "kimpass123")
check(c.post("/users", data={"csrf": tok, "action": "password", "name": "kim", "password": "newkimpass1"}, follow_redirects=True), has=["New password set", "signed out everywhere"])
assert kim.get("/").status_code == 302, "a new password signs the old session out"
sign_in("kim", "newkimpass1")
check(c.post("/users", data={"csrf": tok, "action": "password", "name": "matt", "password": "testpass123"}, follow_redirects=True), has=["New password set for matt"])
assert c.get("/").status_code == 200, "changing your own password keeps you signed in here"
assert [r[0] for r in fresh().execute("select action from events where entity = 'user' and entity_id = 'kim' and action like 'user_%' order by id")] == ["user_add", "user_disable", "user_enable", "user_password"]

# --- shipping, numbers, activity ---
check(c.post("/picklist/status", data={"csrf": tok, "sku": SHIP, "status": "PACKAGED", "days": ""}, follow_redirects=True), has=["packaged"])
assert c.post("/picklist/status", data={"csrf": tok, "sku": SHIP, "status": "DELIVERED"}).status_code == 400
check(c.get("/picklist"), has=['form="pickbulk"', "Dropped off"])
check(c.post("/picklist/status", data={"csrf": tok, "status": "PACKAGED"}, follow_redirects=True), has=["Tick the items first"])
waiting = [r["sku"] for r in orders.pick_list(fresh()) if r["status"] != "LABEL_PRINTED"][:2]
check(c.post("/picklist/status", data=MultiDict([("csrf", tok), ("status", "LABEL_PRINTED")] + [("sku", x) for x in waiting + ["MV-00005"]]), follow_redirects=True),
      has=["%d marked label printed. 1 skipped" % len(waiting)])
assert all(fresh().execute("select status from items where sku=?", (s,)).fetchone()[0] == "LABEL_PRINTED" for s in waiting)
assert fresh().execute("select status from items where sku='MV-00005'").fetchone()[0] != "LABEL_PRINTED"

# --- home page: labelled or packed but not shipped for days ---
stuck = waiting[0]
def stuck_count():  # the real data may already have some (the Mac's copy goes stale), so count, don't assume none
    from web import attention
    return next((n for key, n, _, _ in attention(fresh()) if key == "stuck"), 0)
before = stuck_count()
with fresh() as conn:
    conn.execute("UPDATE events SET at = datetime('now', 'localtime', '-5 days') WHERE entity_id = ? AND action = 'status'"
                 " AND id = (SELECT MAX(id) FROM events WHERE entity_id = ? AND action = 'status')", (stuck, stuck))
assert stuck_count() == before + 1, (before, stuck_count())
check(c.get("/"), has=["labelled or packed 3+ days ago and not shipped yet"])

check(c.get("/sales"), has=["Item sales", "By month", "By sale price", "Listed now"])
check(c.get("/activity"), has=["Last 30 days by person", "matt", "sam", "signed in"])
check(c.get("/activity?who=sam"), has=["merged"])
check(c.get("/activity?q=" + SHIP), has=["missing", "found"])
nouser = fresh().execute("select count(*) from events where user_id is null and actor = 'web' and action <> 'sign_in_failed' and id > ?", (START,)).fetchone()[0]
assert nouser == 0, nouser
# --- scrapping a test tote: never-listed items go with their drafts and photos; published ones stay ---
H = {"Authorization": "Bearer " + api_c.post("/api/v1/auth/token", json={"name": "matt", "password": "testpass123"}).get_json()["token"]}
zb = api_c.post("/api/v1/batches", headers=H, json={"tote": "Z9"}).get_json()["batch"]
z1 = api_c.post("/api/v1/batches/%d/items" % zb["id"], headers=H).get_json()["sku"]
z2 = api_c.post("/api/v1/batches/%d/items" % zb["id"], headers=H).get_json()["sku"]
api_c.put(PH % (zb["id"], z1, "eeeeeeee-1"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG)
z_photo = os.path.join(S, "batches", zb["name"], "photos", drafts.get(fresh(), z1)[1]["photos"][0])
assert os.path.isfile(z_photo)
z_listed = fresh().execute("select sku from items where status = 'LISTED' limit 1").fetchone()[0]
with fresh() as conn:
    db.move(conn, z_listed, "Z9", "test")
    db.batch_id(conn, "z9-upload", "Z9", "upload")  # an uploaded batch waiting in the inbox
os.makedirs(os.path.join(S, "inbox", "z9-upload")); open(os.path.join(S, "inbox", "z9-upload", "001-a.jpg"), "wb").write(JPG)
assert sam.get("/totes/Z9/scrap").status_code == 403, "admins only"
check(c.get("/totes/Z9"), has=["Scrap…"])
check(c.get("/labels?codes=Z9"), has=["window.print()", "Z9"])
check(c.get("/totes/Z9/scrap"), has=["2 items will be deleted", z1, z2, "These stay in Z9", z_listed, "it was published on eBay", "z9-upload"])
plan = api_c.get("/api/v1/totes/Z9/scrap", headers=H).get_json()
assert {r["sku"] for r in plan["items"]} == {z1, z2} and set(plan["batches"]) == {zb["name"], "z9-upload"}, plan
assert [k["sku"] for k in plan["kept"]] == [z_listed], plan
check(c.post("/totes/Z9/scrap", data={"csrf": tok, "confirm": "Z8"}, follow_redirects=True), has=["Type Z9 to confirm"])
assert fresh().execute("select count(*) from items where sku in (?, ?)", (z1, z2)).fetchone()[0] == 2, "a wrong code scraps nothing"
check(c.post("/totes/Z9/scrap", data={"csrf": tok, "confirm": "z9"}, follow_redirects=True),
      has=["Scrapped 2 items and 2 photo batches from Z9.", z_listed + " stayed: it was published on eBay."])
cdb = fresh()
assert cdb.execute("select count(*) from items where sku in (?, ?)", (z1, z2)).fetchone()[0] == 0
assert cdb.execute("select count(*) from drafts where sku in (?, ?)", (z1, z2)).fetchone()[0] == 0
assert cdb.execute("select count(*) from batches where name in (?, 'z9-upload')", (zb["name"],)).fetchone()[0] == 0
assert cdb.execute("select l.code from items i join locations l on l.id = i.location_id where sku = ?", (z_listed,)).fetchone()[0] == "Z9"
ev = cdb.execute("select user_id, data from events where entity = 'location' and entity_id = 'Z9' and action = 'scrapped'").fetchone()
assert ev[0] == 1 and set(json.loads(ev[1])["skus"]) == {z1, z2} and json.loads(ev[1])["kept"] == [z_listed], ev
assert int(db.next_sku(cdb)[3:]) > int(max(z1, z2)[3:]), "scrapped SKUs aren't handed out again"
cdb.close()
assert not os.path.exists(z_photo) and not os.path.exists(os.path.join(S, "batches", zb["name"]))
assert not os.path.exists(os.path.join(S, "inbox", "z9-upload"))
check(c.get("/totes/Z9/scrap"), has=["Nothing in Z9 can be scrapped"])
r = api_c.post("/api/v1/totes/Z9/scrap", headers=H, json={"confirm": "Z9"})
assert r.status_code == 400 and "Nothing in Z9" in r.get_json()["error"]["message"]
assert api_c.post("/api/v1/totes/Z9/scrap", headers=H, json={}).status_code == 400

# --- deleting a batch or one item (a test or a mistake): never-listed items only ---
db8 = api_c.post("/api/v1/batches", headers=H, json={"tote": "Z8"}).get_json()["batch"]
y1 = api_c.post("/api/v1/batches/%d/items" % db8["id"], headers=H).get_json()["sku"]
y2 = api_c.post("/api/v1/batches/%d/items" % db8["id"], headers=H).get_json()["sku"]
api_c.put(PH % (db8["id"], y1, "ffffffff-1"), headers={**H, "Content-Type": "image/jpeg"}, data=JPG)
y1_photo = os.path.join(S, "batches", db8["name"], "photos", drafts.get(fresh(), y1)[1]["photos"][0])
assert os.path.isfile(y1_photo)
assert api_c.delete("/api/v1/drafts/" + y1, headers=shp).status_code == 403, "shippers can't delete"
assert api_c.delete("/api/v1/batches/%d" % db8["id"], headers=shp).status_code == 403
assert api_c.delete("/api/v1/drafts/" + y1, headers=H).status_code == 204
assert fresh().execute("select count(*) from items where sku = ?", (y1,)).fetchone()[0] == 0 and not os.path.exists(y1_photo)
assert fresh().execute("select 1 from batches where id = ?", (db8["id"],)).fetchone(), "deleting an item keeps its batch"
r = api_c.delete("/api/v1/batches/%d" % db8["id"], headers=H).get_json()
assert r == {"deleted": [y2], "kept": [], "batch_deleted": True}, r
assert fresh().execute("select 1 from batches where id = ?", (db8["id"],)).fetchone() is None
assert not os.path.exists(os.path.join(S, "batches", db8["name"]))
assert api_c.delete("/api/v1/batches/%d" % db8["id"], headers=H).status_code == 404
assert api_c.delete("/api/v1/drafts/batches/nope", headers=H).status_code == 404
listed_sku = fresh().execute("select sku from items where status = 'LISTED' limit 1").fetchone()[0]
r = api_c.delete("/api/v1/drafts/" + listed_sku, headers=H)
assert r.status_code == 400 and "can't be deleted" in r.get_json()["error"]["message"], r.data
# the website: a batch with a published draft keeps that one
b1 = drafts.load(fresh(), "batch1")["items"]
published_skus = [i["sku"] for i in b1 if i.get("published", {}).get("production") or
                  fresh().execute("select 1 from listings where sku = ?", (i["sku"],)).fetchone()]
assert published_skus, "batch1 has published drafts"
check(c.get("/drafts/batch1"), has=["Delete batch"])
assert sam.post("/drafts/batch1/delete", data={"csrf": stok}).status_code in (302, 200), "listers may delete"
r = c.post("/drafts/batch1/delete", data={"csrf": tok}, follow_redirects=True)
for sku in published_skus:
    assert fresh().execute("select 1 from items where sku = ?", (sku,)).fetchone(), sku + " was published, so it stays"
assert fresh().execute("select 1 from batches where name = 'batch1'").fetchone(), "a batch with published items stays"

# --- thumbnails and "like this on eBay" (eBay faked) ---
OUR_LISTING = fresh().execute("select listing_id from listings limit 1").fetchone()[0]
pic = lambda sku: fresh().execute("select image_url from items where sku = ?", (sku,)).fetchone()[0]
k = fresh()
k.execute("update items set image_url = NULL"); k.commit()
assert images.sized("https://i.ebayimg.com/images/g/X/s-l1600.jpg", 140) == "https://i.ebayimg.com/images/g/X/s-l140.jpg"
trading.active_listings = lambda: [{"listing_id": OUR_LISTING, "sku": "x", "quantity": 1, "title": "x",
                                    "image": "https://i.ebayimg.com/images/g/LIVE/s-l140.jpg"}]
browse_calls.clear()
k = fresh(); n = images.fill(k, user=1, limit=3, log=lambda *a: None); k.close()
assert n == 4 and len(browse_calls) == 3, (n, browse_calls)  # the live one from the list, 3 one by one (the limit)
our_sku = fresh().execute("select sku from listings where listing_id = ?", (OUR_LISTING,)).fetchone()[0]
assert pic(our_sku) == "https://i.ebayimg.com/images/g/LIVE/s-l500.jpg", pic(our_sku)
assert fresh().execute("select count(*) from events where action = 'pictures_found'").fetchone()[0] >= 1
def gone(method, path, body=None):
    browse_calls.append(path); raise RuntimeError("eBay search failed (404): not found")
lookup._browse, browse_calls[:] = gone, []
k = fresh(); assert images.fill(k, limit=2, log=lambda *a: None) == 0; k.close()
assert fresh().execute("select count(*) from items where image_url = ''").fetchone()[0] == 2, "gone from eBay: remembered"
lookup._browse = fake_browse
trading.active_listings = lambda: [{"listing_id": "1", "sku": "x", "quantity": 1, "title": "x"}]
r = c.get("/items/%s/thumb" % our_sku)
assert r.status_code == 302 and r.headers["Location"].endswith("/LIVE/s-l140.jpg") and "max-age" in r.headers["Cache-Control"]
nopic = fresh().execute("select sku from items i where image_url is null and not exists"
                        " (select 1 from drafts d where d.sku = i.sku) limit 1").fetchone()[0]
assert c.get("/items/%s/thumb" % nopic).status_code == 404
local = next(i for i in drafts.load(fresh(), "batch1")["items"] if i.get("photos")
             and fresh().execute("select 1 from items where sku = ?", (i["sku"],)).fetchone())["sku"]
r = c.get("/items/%s/thumb" % local)
assert r.status_code == 200 and r.mimetype == "image/jpeg", "a draft's own photo, made small"
assert os.listdir(os.path.join(S, "thumbs")), "kept for next time"
body = check(c.get("/items?q=" + our_sku), has=['class="thumb"', "/items/%s/thumb" % our_sku, "by=image", "by=title", 'id="similar"'])
check(c.get("/items/" + our_sku), has=["By photo", "By title", "/LIVE/s-l500.jpg"])
check(c.get("/picklist"))
browse_calls.clear(); similar._cache.clear()
body = check(c.get("/items/%s/similar?by=title" % our_sku), has=["Blue Glass Jar, Vintage", "$25.00", "$20.00 + $5.00",
                                                                  "Sold on eBay", "LH_Sold=1", "For sale now: <strong>1</strong>"])
assert "Our own jar" not in body, "our own listings are left out"
check(c.get("/items/%s/similar?by=title" % our_sku)); assert len(browse_calls) == 1, "reopening uses the kept results"
assert similar.query_words("Vintage Pyrex 'Gooseberry' Cinderella Bowl 444, 4 Qt (Pink/White) USA Made Nice!") == \
    "Vintage Pyrex 'Gooseberry' Cinderella Bowl 444 4 Qt"
similar.images.search_source = lambda conn, sku, d=None: io.BytesIO(open(os.path.join(S, "thumbs", os.listdir(os.path.join(S, "thumbs"))[0]), "rb").read())
body = check(c.get("/items/%s/similar?by=image" % our_sku), has=["by photo", "Closest match", "Blue Glass Jar"])
assert any("search_by_image" in p for p in browse_calls)
similar.images.search_source = lambda conn, sku, d=None: None
similar._cache.clear()
check(c.get("/items/%s/similar?by=image" % our_sku), has=["no photo to search with"])
r = api_c.get("/api/v1/items/%s/similar?by=title" % our_sku, headers=H).get_json()
assert r["rows"][0]["total"] == 25.0 and r["summary"]["count"] == 1 and "LH_Sold=1" in r["web_url"], r
assert api_c.get("/api/v1/items/MV-99999/similar", headers=H).status_code == 404
assert api_c.get("/api/v1/items/%s/thumb" % our_sku, headers=H).status_code == 302
assert api_c.get("/api/v1/items/%s/thumb" % nopic, headers=H).status_code == 404
assert api_c.get("/api/v1/items/%s" % our_sku, headers=H).get_json()["item"]["image_url"].endswith("s-l500.jpg")

# --- pick list: a bought label is never late; an old shipped order doesn't come back when its SKU sells again ---
with fresh() as k:
    k.execute("delete from shipments")
    k.execute("update items set status = 'SENT_TO_POST_OFFICE' where status in ('BOUGHT', 'LABEL_PRINTED', 'PACKAGED')")
    resold, labelled = [r[0] for r in k.execute("select sku from items where status = 'LISTED' order by sku limit 2")]
    for oid, sku, created, ship_by, status in [("OLD-1", resold, "2026-09-09T10:00:00", "2026-09-11", "shipped"),
                                              ("NEW-1", resold, "2026-11-25T10:00:00", "2099-12-04", "unshipped"),
                                              ("LBL-1", labelled, "2026-11-22T10:00:00", "2026-11-24", "shipped")]:
        k.execute("insert into orders (order_id, channel, created_at, ship_by, status) values (?, 'ebay', ?, ?, ?)", (oid, created, ship_by, status))
        k.execute("insert into order_lines (line_item_id, order_id, sku, price, quantity) values (?, ?, ?, 1, 1)", (oid + "-L", oid, sku))
    k.execute("insert into shipments (order_id, tracking_number, carrier, label_at) values ('LBL-1', '9400100000000000000777', 'USPS', '2026-11-24T04:45:00')")
    k.execute("update items set status = 'BOUGHT' where sku = ?", (resold,))
    k.execute("update items set status = 'PACKAGED' where sku = ?", (labelled,))
rows = orders.pick_list(fresh())
assert sorted(r["order_id"] for r in rows) == ["LBL-1", "NEW-1"], [r["order_id"] for r in rows]
assert not any(orders.late(r) for r in rows), "a bought label is on time, whatever the date"
home = api_c.get("/api/v1/home", headers=H).get_json()
assert labelled not in home["overdue"], home["overdue"]
assert "OLD-1" not in check(c.get("/picklist"))
with fresh() as k:
    k.execute("update orders set ship_by = '2026-01-01' where order_id = 'NEW-1'")
assert [r["order_id"] for r in orders.pick_list(fresh()) if orders.late(r)] == ["NEW-1"], "no label and past the date: late"
with fresh() as k:
    k.execute("update shipments set scanned_at = '2026-11-24T15:00:00' where order_id = 'LBL-1'")
assert "LBL-1" not in [r["order_id"] for r in orders.pick_list(fresh())], "scanned by the carrier: gone"

# --- server: backup status, secrets file, HTTPS cookies ---
from web import backup_status  # noqa: E402
assert backup_status(S + "/ebay.db") is None, "no backups on the Mac: nothing shown"
assert "Backups:" not in check(c.get("/checks"))
status_file = os.path.join(S, "backup_status.json")
json.dump({"at": datetime.datetime.now().isoformat(timespec="seconds"), "result": "ok", "what": "backup"}, open(status_file, "w"))
check(c.get("/checks"), has=["Backups:</strong>", "working"])
json.dump({"at": "2026-01-01T00:00:00", "result": "ok", "what": "backup"}, open(status_file, "w"))
check(c.get("/"), has=["No backup for"])
assert "No backup for" in json.dumps(api_c.get("/api/v1/home", headers=H).get_json()), "the app sees it too"
json.dump({"at": datetime.datetime.now().isoformat(timespec="seconds"), "result": "failed", "what": "upload"}, open(status_file, "w"))
check(c.get("/checks"), has=["The last backup failed (upload)."])
os.remove(status_file)
from ebay import keychain  # noqa: E402
keychain.SECRETS_FILE = os.path.join(S, "secrets.json")
assert keychain.get("x") is None
keychain.put("x", "one"); keychain.put("y", "two")
assert keychain.get("x") == "one" and keychain.get("y") == "two"
assert oct(os.stat(keychain.SECRETS_FILE).st_mode & 0o777) == "0o600", "only the app can read it"
keychain.SECRETS_FILE = None
from ebay import config as _config  # noqa: E402
_config.BEHIND_PROXY = True
pc = create_app(db_path=S + "/ebay.db", batches_dir=os.path.join(S, "batches")).test_client()
proxied = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"}
ptok = csrf(check(pc.get("/login", headers=proxied)))
r = pc.post("/login", data={"csrf": ptok, "name": "matt", "password": "testpass123"}, headers=proxied)
assert "Secure" in r.headers.get("Set-Cookie", ""), r.headers.get("Set-Cookie")
assert fresh().execute("select data from events where action = 'signed_in' order by id desc limit 1").fetchone()[0].find("203.0.113.9") >= 0, "the visitor's address, not the proxy's"
_config.BEHIND_PROXY = False

# --- publishing for real (eBay faked): a draft eBay refuses shows why, needs work, and the rest still go ---
from ebay import media  # noqa: E402
listings.publish = REAL_PUBLISH
_saved = (api.call, media.upload_image, listings.policy_ids)
REFUSE = {"bad": None}
sent = []
sent_bodies = {}
def fake_ebay(method, path, body=None, headers=None):
    sent.append((method, path))
    if body is not None:
        sent_bodies[(method, path)] = body
    if method == "GET" and "/offer?sku=" in path:
        return {"offers": []}
    if method == "POST" and path == "/sell/inventory/v1/offer":
        return {"offerId": "off-" + body["sku"]}
    if path.endswith("/publish"):
        if REFUSE["bad"] and path.endswith("off-%s/publish" % REFUSE["bad"]):
            raise api.EbayError(400, json.dumps({"errors": [{"errorId": 25021, "message": "Invalid condition",
                "longMessage": "The condition you picked isn't available in this category"}]}))
        if REFUSE.get("down"):
            raise api.EbayError(503, "<html>Service Unavailable</html>")
        return {"listingId": "L-" + path.split("off-")[1].split("/")[0]}
    return None
api.call, media.upload_image, listings.policy_ids = fake_ebay, lambda path: "https://i.ebayimg.com/x.jpg", lambda: {}
e = api.EbayError(400, '{"errors": [{"message": "A", "longMessage": "Long A."}, {"message": "B"}]}')
assert str(e) == "Long A. B." and e.about_item and e.body.startswith("{"), str(e)
assert str(api.EbayError(500, "oops")) == "eBay answered 500: oops" and not api.EbayError(500, "oops").about_item
assert not api.EbayError(401, "{}").about_item, "sign-in trouble would fail every item"
pb = "pubtest"
with fresh() as conn:
    base = READY_DRAFT
    pskus = ["PT-00001", "PT-00002", "PT-00003"]
    d = {"batch": pb, "tote": "Q7", "items": []}
    for sku in pskus:
        it = {k: v for k, v in base.items() if k not in ("sku", "_version", "published", "publish_error", "skip")}
        it.update(sku=sku, title="Publish test " + sku, needs_check=[])
        d["items"].append(it)
    path = os.path.join(S, "pubtest.json"); json.dump(d, open(path, "w"))
drafts_conn = fresh(); drafts.import_json(drafts_conn, path, "test"); drafts_conn.commit(); drafts_conn.close()
bad, good1, good2 = pskus
assert all(drafts_state(drafts.get(fresh(), s)[1]) == "ready" for s in pskus), [drafts.get(fresh(), s)[1] for s in pskus]
REFUSE["bad"] = bad
body = check(c.post("/drafts/%s/publish" % pb, data={"csrf": tok}, follow_redirects=True),
             has=[bad + " not published: The condition you picked isn&#39;t available in this category.",
                  good1 + ": published as listing L-" + good1, good2 + ": published as listing L-" + good2])
assert "errorId" not in body and "{&#34;errors" not in body and "uploading" not in body, "eBay's reason, not its JSON"
d = drafts.get(fresh(), bad)[1]
assert d["publish_error"]["message"].startswith("The condition you picked") and drafts_state(d) == "needs work"
assert fresh().execute("select 1 from events where entity_id = ? and action = 'publish_failed' and user_id = 1", (bad,)).fetchone()
check(c.get("/drafts/" + pb), has=["needs work", "eBay refused it: The condition you picked"])
check(c.get("/drafts/%s/%s" % (pb, bad)), has=["eBay refused it: The condition you picked"])
assert drafts.get(fresh(), good1)[1]["published"], "the others still went"
# the batch's Publish button leaves it out until it's changed
sent.clear()
check(c.post("/drafts/%s/publish" % pb, data={"csrf": tok}, follow_redirects=True), has=["Nothing is ready to publish."])
assert not sent
# the app sees the same, and gets eBay's reason in `refused`
r = api_c.get("/api/v1/drafts/" + bad, headers=H).get_json()
assert r["state"] == "needs work" and any("eBay refused it" in p for p in r["problems"]), r["problems"]
r = api_c.post("/api/v1/drafts/publish", headers=H, json={"skus": [bad]}).get_json()
assert bad in r["not_ready"] and not sent, r
r = api_c.post("/api/v1/drafts/publish", headers=H, json={"skus": [bad], "retry": True})
assert r.status_code == 200 and r.get_json()["refused"][bad].startswith("The condition you picked"), r.get_json()
assert not any("uploading" in m for m in r.get_json()["messages"])
# editing the draft clears it; then it publishes
v = drafts.get(fresh(), bad)[1]["_version"]
r = api_c.patch("/api/v1/drafts/" + bad, headers=H, json={"version": v, "condition": "LIKE_NEW" if d["condition"] != "LIKE_NEW" else "NEW_OTHER"})
assert r.status_code == 200 and r.get_json()["state"] == "ready", r.get_json()
REFUSE["bad"] = None
check(c.post("/drafts/%s/publish" % pb, data={"csrf": tok}, follow_redirects=True), has=[bad + ": published as listing L-" + bad])
d = drafts.get(fresh(), bad)[1]
assert "publish_error" not in d and d["published"]
# trouble that would fail every draft stops the run and is said plainly, without marking any draft
d4 = {"batch": pb + "b", "tote": "Q7", "items": [dict({k: v for k, v in drafts.get(fresh(), good1)[1].items()
      if k not in ("_version", "published")}, sku="PT-00004")]}
json.dump(d4, open(path, "w")); drafts_conn = fresh(); drafts.import_json(drafts_conn, path, "test"); drafts_conn.commit(); drafts_conn.close()
REFUSE["down"] = True
check(c.post("/drafts/%s/publish" % (pb + "b"), data={"csrf": tok}, follow_redirects=True),
      has=["Publishing stopped: eBay answered 503: &lt;html&gt;Service Unavailable"])
assert "publish_error" not in drafts.get(fresh(), "PT-00004")[1] and drafts_state(drafts.get(fresh(), "PT-00004")[1]) == "ready"
r = api_c.post("/api/v1/drafts/publish", headers=H, json={"skus": ["PT-00004"]})
assert r.status_code == 502 and r.get_json()["error"]["code"] == "ebay_error", r.get_json()
REFUSE["down"] = False

# --- quantity: several identical units on one listing ---
d5 = {"batch": pb + "q", "tote": "Q7", "items": [dict({k: v for k, v in READY_DRAFT.items()
      if k not in ("_version", "published", "publish_error", "skip", "quantity")}, sku="PT-00005", needs_check=[])]}
json.dump(d5, open(path, "w")); drafts_conn = fresh(); drafts.import_json(drafts_conn, path, "test"); drafts_conn.commit(); drafts_conn.close()
qform = lambda **kw: dict({"csrf": tok, "version": str(drafts.get(fresh(), "PT-00005")[1]["_version"]), "title": "Qty test",
                           "price": "12.00", "condition": d5["items"][0]["condition"], "condition_description": "",
                           "category_id": d5["items"][0]["category_id"], "description": "One of several.",
                           "aspects": "\n".join("%s: %s" % (k, " | ".join(v)) for k, v in d5["items"][0]["aspects"].items()),
                           "needs_check": "", "comp_query": "", "weight_oz": "8", "length_in": "6", "width_in": "4",
                           "height_in": "2", "then": "save"}, **kw)
check(c.get("/drafts/%sq/PT-00005" % pb), has=['name="quantity"', 'value="1"'])
check(c.post("/drafts/%sq/PT-00005" % pb, data=qform(quantity="abc"), follow_redirects=True), has=["Quantity must be a whole number"])
check(c.post("/drafts/%sq/PT-00005" % pb, data=qform(quantity="0"), follow_redirects=True), has=["Quantity must be from 1 to 999"])
assert "quantity" not in drafts.get(fresh(), "PT-00005")[1], "a bad quantity saves nothing"
check(c.post("/drafts/%sq/PT-00005" % pb, data=qform(quantity="3"), follow_redirects=True), has=["Saved.", 'value="3"'])
assert drafts.get(fresh(), "PT-00005")[1]["quantity"] == 3
assert fresh().execute("select quantity from items where sku = 'PT-00005'").fetchone()[0] == 3, "mirrored onto the item"
check(c.get("/drafts/" + pb + "q"), has=["×3"])
r = api_c.get("/api/v1/drafts/batches/" + pb + "q", headers=H).get_json()
assert r["items"][0]["quantity"] == 3, r
v = drafts.get(fresh(), "PT-00005")[1]["_version"]
r = api_c.patch("/api/v1/drafts/PT-00005", headers=H, json={"version": v, "quantity": 0})
assert r.status_code == 400 and "1 to 999" in r.get_json()["error"]["message"], r.get_json()
r = api_c.patch("/api/v1/drafts/PT-00005", headers=H, json={"version": v, "quantity": 4})
assert r.status_code == 200 and r.get_json()["draft"]["quantity"] == 4, r.get_json()
v = r.get_json()["version"]
r = api_c.patch("/api/v1/drafts/PT-00005", headers=H, json={"version": v, "quantity": 4, "title": "Qty test again"})
assert r.get_json()["version"] == v + 1  # same quantity isn't logged as a change
last = fresh().execute("select data from events where entity_id = 'PT-00005' and action = 'edited' order by id desc limit 1").fetchone()[0]
assert "quantity" not in last and "title" in last, last
sent_bodies.clear()
check(c.post("/drafts/%sq/publish" % pb, data={"csrf": tok}, follow_redirects=True), has=["PT-00005: published as listing L-PT-00005"])
inv = sent_bodies[("PUT", "/sell/inventory/v1/inventory_item/PT-00005")]
offer = sent_bodies[("POST", "/sell/inventory/v1/offer")]
assert inv["availability"]["shipToLocationAvailability"]["quantity"] == 4 and offer["availableQuantity"] == 4, (inv, offer)
assert tuple(fresh().execute("select status, quantity from items where sku = 'PT-00005'").fetchone()) == ("LISTED", 4)
# a draft that never had a quantity still lists one
assert listings.quantity({}) == 1 and listings._offer({**READY_DRAFT, "quantity": None}, {})["availableQuantity"] == 1
api.call, media.upload_image, listings.policy_ids = _saved
listings.publish = fake_publish

c.post("/logout", data={"csrf": tok}); assert c.get("/").status_code == 302
print("all checks passed")
shutil.rmtree(S)
