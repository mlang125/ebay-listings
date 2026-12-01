"""Draft a listing from an item's photos with the Claude API.

One request per item: the whiteboard (divider) photo plus the item's photos go to
Claude, which returns the draft as JSON (a fixed schema, so the reply always parses).
eBay's Taxonomy API then picks the category ID from Claude's description of the item. Item
specifics the category requires are recorded on the draft (`required_aspects`); measurements among
them are filled from Claude's estimate of the item's size, and any still missing stop publishing
until someone fills them in. Open questions never stop publishing; they're advice, and a person can
skip them.

The API key lives in the Keychain (service ebay-listings, account anthropic-api-key).
"""

import base64
import io
import json
import re
import time
import urllib.parse
from pathlib import Path

import anthropic
from PIL import Image, ImageOps

from . import api, keychain, lookup

# The seller's own drafting notes, read fresh for every request so editing the files is all it takes.
# ASSUMPTIONS.md: what to assume about every item unless its note says otherwise (working, complete...).
# CHECKLIST.md: what every title and description must do. Either file may be missing.
NOTES_DIR = Path(__file__).resolve().parent.parent
NOTES = (("ASSUMPTIONS.md", "The seller's standing assumptions"), ("CHECKLIST.md", "The seller's checklist"))
# Finished listings the seller liked, used as a style reference (not facts). Business data, so it lives in the
# gitignored data folder; drafting works the same without it.
EXAMPLES = NOTES_DIR / "data" / "listing_examples.json"

MODELS = {
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
}

# USD per million tokens (input, output), for prompts under 100K tokens. Thinking counts as output.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}

CONDITIONS = [
    "NEW", "NEW_OTHER", "NEW_WITH_DEFECTS", "LIKE_NEW", "CERTIFIED_REFURBISHED", "SELLER_REFURBISHED",
    "USED_EXCELLENT", "USED_VERY_GOOD", "USED_GOOD", "USED_ACCEPTABLE", "FOR_PARTS_OR_NOT_WORKING",
]

TITLE_MAX = 80  # eBay's limit

# Claude looks at images at up to about this many pixels on the long edge; bigger only costs upload time.
MAX_EDGE = 1568

# Shared by drafting and by applying answers. eBay search matches title words, so the title is the SEO.
TITLE_RULES = """title: at most 80 characters (count them: eBay rejects 81), and use most of them, \
because eBay's search matches title words. Put first the words buyers type: brand, then model, \
name or number, then the item type, then the details they search and filter by (size, color, \
material, edition, year, platform, quantity such as "Set of 4" or "Lot of 3", and condition words \
such as "New Sealed", "Complete", "CIB", "Open Box", "Untested", "For Parts"). Prefer the plain \
words people search for over clever ones; add a common synonym only if room is left (e.g. \
"Hoodie Sweatshirt"). No filler or hype ("L@@K", "Wow", "Great", "Rare" unless it truly is), no \
repeated words, no punctuation names don't need, no emoji or ALL CAPS."""

SYSTEM = """You write eBay listings for a small resale business that sells secondhand and \
open-box goods. You get photos of one item and return its draft listing, ready to publish. \
Identify the item confidently from what you can read and see: labels, markings, model numbers, \
packaging, shape. Name the brand and product when the evidence supports it; never invent a brand, \
model, year, rarity, licensing, material or completeness nobody can see. A person reviews every \
draft, but their time is the scarce thing: questions are a last resort (see needs_check).

The first photo is a divider photo of a small whiteboard (or a screen). Whatever is written on \
it is the seller's note about this item: condition ("tested", "not working", "no lid", "open \
box"), or what it is. Copy that note into whiteboard_notes and let it override what the photos \
suggest. Short codes like "N1", "T3" or "MV-00012" are tote or item IDs: leave them out of \
whiteboard_notes and don't ask about them. The divider photo is never listed.

Items photographed in the phone app have no divider photo: the seller's note comes as text \
instead (quick tags like "Untested" plus anything they typed). Treat it exactly like the \
whiteboard: copy it into whiteboard_notes and let it override the photos. Tags and text may \
repeat each other.

Matches on eBay: before you see the item, eBay's image search looks for live listings that look \
like its first photo. When several are clearly the same product as yours, trust them over your \
own guess for the brand, product name, model, year and the words buyers search (other sellers' \
titles show them). Write your own title and description from that evidence; never copy one \
whole, and never take condition, flaws or included parts from a match: those come only from \
your photos and the notes. Ignore matches that are a different item (similar shape, other \
product). Their prices are asking prices of active listings, not sales: for a used item, price \
it near the low-to-middle of the close matches' prices, lower for wear or missing parts. Use \
their item specifics as a guide to which specifics to fill and how eBay names them.

When eBay's required item specifics for the category are listed, fill every one of them: from \
labels, the matches, or your best estimate for measurements.

A tote is often mostly one kind of thing, so the app's items may also come with a tote note, \
written once for every item in the tote. It works like the item's note, except that the item's \
own note wins wherever the two disagree. Put what applies from it into whiteboard_notes too.

Fields:
- {TITLE_RULES}
- condition: one of the enum values. NEW only for sealed, unused items; NEW_OTHER for open box \
or unused without original packaging; USED_EXCELLENT is eBay's general "Pre-owned"; \
FOR_PARTS_OR_NOT_WORKING when it's broken or the whiteboard says so. Look for shrink wrap, \
factory tape or seals: intact ones mean NEW; if you can't tell whether it's sealed, ask.
- condition_description: one or two plain sentences on the actual condition: wear, flaws, \
what's missing, whether it works. Base it on the photos, the seller's standing assumptions and \
the seller's note (the note overrides the assumptions).
- description: plain text in two paragraphs. First, what the item is, specifically: brand, \
product line, model or item number, year, character or theme, size, material and every marking \
you can read, plus exactly what's included (for a lot or set, list every piece and count). Then a \
paragraph that starts "CONDITION:" and states every flaw and quirk you can see or were told: \
scratches, chips, stains, fading, box wear, missing pieces, how it was tested or that it wasn't, \
odd operation. Never hide a defect behind "see photos". No headings, no hype, no claims nobody \
can see (genuine leather, official licensing, complete, rare).
- aspects: eBay item specifics as name/values pairs, using eBay's usual names (Brand, Model, \
Type, Color, Material, Size, Character, Franchise, Platform, MPN, Country of Origin, ...). \
Include only values you can read or clearly see; put "Unbranded" for Brand only when there is \
clearly no brand.
- category_query: 2-5 words naming the item type for eBay's category search \
(e.g. "spice rack organizer", "hubcap wheel cover", "teapot").
- category_guess: the eBay category path you'd expect, for a person to sanity-check.
- comp_query: 2-6 words to search eBay for the same item when pricing: brand plus model or name, \
not the whole title.
- price_guess: a starting price in USD for a fixed-price listing with calculated shipping, \
based on what this sells for used on eBay. A person checks it against real sales.
- price_note: one short sentence on what the price is based on (e.g. "6 close matches asking \
$25-50; priced to sell").
- quantity: how many identical units are for sale as separate purchases, only when the note \
says so (e.g. "x3", "qty 3", "3 of these", "have 4"); otherwise 1. A lot, set or bundle sold \
together is 1 (say "Lot of 3" in the title instead). Describe and price one unit.
- package: shipping weight in ounces (item plus packing) and box size in inches. Estimate \
from the item's apparent size; close is good enough. The person edits these themselves: never \
ask about weight, box size or packing.
- item_size: the item's own height, length and width in inches, estimated from the photos \
(nearby objects, labels and typical sizes help). Used for eBay's measurement specifics; a person \
corrects it if it matters. Never ask about measurements.
- policy_flag: empty, unless the item looks counterfeit or unofficial (fake branded goods, \
imitation trading cards) or is something eBay prohibits or restricts: then one plain sentence \
saying why. Flagged items aren't listed until a person decides.
- needs_check: at most 3 short questions, and only when the answer would change the price a lot \
or a wrong guess would likely cause a return (e.g. which of two editions worth very different \
amounts; whether a crack that may be a reflection is real), and only things a person can settle \
by looking at the item. Never ask about weight, size, measurements, packing, the brand when the \
photos or matches show it, what it plays or says, or anything an assumption already answers \
(e.g. whether it works) unless the photos or note give a real reason to doubt it. Usually empty.""".replace("{TITLE_RULES}", TITLE_RULES)

SCHEMA = {
    "type": "object",
    "properties": {
        "whiteboard_notes": {"type": "string"},
        "title": {"type": "string"},
        "condition": {"type": "string", "enum": CONDITIONS},
        "condition_description": {"type": "string"},
        "description": {"type": "string"},
        "aspects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "values": {"type": "array", "items": {"type": "string"}}},
                "required": ["name", "values"],
                "additionalProperties": False,
            },
        },
        "category_query": {"type": "string"},
        "category_guess": {"type": "string"},
        "comp_query": {"type": "string"},
        "price_guess": {"type": "number"},
        "price_note": {"type": "string"},
        "quantity": {"type": "integer"},
        "package": {
            "type": "object",
            "properties": {k: {"type": "number"} for k in ("weight_oz", "length_in", "width_in", "height_in")},
            "required": ["weight_oz", "length_in", "width_in", "height_in"],
            "additionalProperties": False,
        },
        "item_size": {
            "type": "object",
            "properties": {k: {"type": "number"} for k in ("height_in", "length_in", "width_in")},
            "required": ["height_in", "length_in", "width_in"],
            "additionalProperties": False,
        },
        "policy_flag": {"type": "string"},
        "needs_check": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["whiteboard_notes", "title", "condition", "condition_description", "description", "aspects",
                 "category_query", "category_guess", "comp_query", "price_guess", "price_note", "quantity", "package", "item_size",
                 "policy_flag", "needs_check"],
    "additionalProperties": False,
}


def seller_notes(folder=None):
    """ASSUMPTIONS.md and CHECKLIST.md as one block for the system prompt ("" if neither exists)."""
    parts = []
    for name, heading in NOTES:
        try:
            text = (Path(folder or NOTES_DIR) / name).read_text().strip()
        except FileNotFoundError:
            continue
        if text:
            parts.append("%s (%s):\n%s" % (heading, name, text))
    if not parts:
        return ""
    return ("\n\nThe seller wrote these notes for every draft. Follow them. The standing assumptions hold for \
every item unless its note (whiteboard or typed) says otherwise, or the photos clearly show otherwise \
(e.g. a visible crack). Go through the checklist before you answer.\n\n" + "\n\n".join(parts))


def style_examples(path=None):
    """The seller's example listings as one block for the system prompt ("" without the file)."""
    try:
        examples = json.loads(Path(path or EXAMPLES).read_text())["examples"]
    except (FileNotFoundError, ValueError, KeyError):
        return ""
    parts = []
    for e in examples:
        specifics = "; ".join("%s: %s" % kv for kv in (e.get("item_specifics") or {}).items())
        parts.append("Title: %s\nCondition: %s\nDescription: %s\nItem specifics: %s\nWhy it's written this way: %s"
                     % (e.get("title"), e.get("condition"), e.get("description"), specifics, e.get("lesson") or ""))
    return ("\n\nListings the seller liked, as a style reference. Match how specific their titles are, the shape of \
their descriptions (what it is in detail, then CONDITION: with every flaw), how fully they fill item specifics and \
how careful they are about claims. Never copy facts, prices or wording from them into a different item. Some \
end in a caution (e.g. not to claim genuine leather without a label); follow those cautions in general.\n\n"
            + "\n\n".join(parts))


def _system(text):
    """The fixed instructions as a cached block: every item in a job sends the same ones, and a cache read
    costs a tenth of fresh input."""
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def client():
    key = keychain.get("anthropic-api-key")
    if not key:
        raise SystemExit("No Claude API key. Store one with:\n"
                         "  security add-generic-password -U -s ebay-listings -a anthropic-api-key -w")
    return anthropic.Anthropic(api_key=key)


def _image_block(source):
    """A JPEG image block, shrunk to MAX_EDGE. `source` is a path or an open file."""
    with Image.open(source) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        img.thumbnail((MAX_EDGE, MAX_EDGE))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(buf.getvalue()).decode()}}


def cost(model, usage):
    """USD for one request. Writing the prompt cache costs 1.25x input; reading it 0.1x."""
    price_in, price_out = PRICES[model]
    cached_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cached_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    return ((usage.input_tokens + 1.25 * cached_write + 0.1 * cached_read) * price_in
            + usage.output_tokens * price_out) / 1_000_000


def _category(query):
    """eBay's top category suggestion for the words, plus the runners-up."""
    found = api.call("GET", "/commerce/taxonomy/v1/category_tree/0/get_category_suggestions?q=" + urllib.parse.quote(query))
    suggestions = [(s["category"]["categoryId"], " > ".join(
        [a["categoryName"] for a in reversed(s.get("categoryTreeNodeAncestors", []))] + [s["category"]["categoryName"]]))
        for s in found.get("categorySuggestions", [])]
    return suggestions[0] if suggestions else (None, None), suggestions[1:4]


def _required_aspects(category_id):
    found = api.call("GET", "/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category?category_id=" + category_id)
    return [a["localizedAspectName"] for a in found.get("aspects", []) if a.get("aspectConstraint", {}).get("aspectRequired")]


MAX_QUESTIONS = 3
# Questions people answer with the edit box anyway, so Claude must never ask them (it estimates instead).
NEVER_ASK = re.compile(r"\b(weigh\w*|ounces?|oz|lbs?|pounds?|box size|packag\w*|packing|dimensions?|measure\w*"
                       r"|how (tall|wide|long|big|deep|heavy)|height|width|length|depth|inches)\b", re.I)
_SKIP_WORDS = {"the", "and", "for", "are", "was", "does", "this", "that", "with", "any", "there", "what", "which",
               "item", "have", "has", "from", "its", "can", "you", "could", "would", "should", "please", "confirm"}


def _words(question):
    return {w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) > 2 and w not in _SKIP_WORDS}


def same_question(a, b):
    """True when two questions ask the same thing in other words (most of their words shared)."""
    wa, wb = _words(a), _words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.5


def clean_questions(questions, settled=()):
    """Claude's open questions without the ones it must never ask, repeats, or anything already answered
    or skipped (`settled`), at most MAX_QUESTIONS."""
    kept = []
    for q in (" ".join(str(q).split()) for q in questions):
        if q and not NEVER_ASK.search(q) and not any(same_question(q, s) for s in list(settled) + kept):
            kept.append(q)
    return kept[:MAX_QUESTIONS]


# eBay's measurement specifics, filled from Claude's estimate of the item's size instead of asking.
SIZE_ASPECTS = {"Item Height": "height_in", "Height": "height_in", "Item Length": "length_in", "Length": "length_in",
                "Item Width": "width_in", "Width": "width_in", "Item Depth": "width_in", "Depth": "width_in"}


def fill_measurements(item, size):
    """Put the size estimate into required measurement specifics the draft lacks, and note which are estimates."""
    for name in item.get("required_aspects", []):
        key = SIZE_ASPECTS.get(name)
        if key and name not in item["aspects"] and (size or {}).get(key):
            item["aspects"][name] = ["%g in" % round(size[key], 1)]
            item.setdefault("estimated_aspects", []).append(name)


def missing_required(item):
    """Item specifics eBay requires for the category that the draft still lacks. Older drafts kept these
    as an "eBay requires: ..." question instead of `required_aspects`."""
    required = list(item.get("required_aspects") or [])
    for q in item.get("needs_check") or []:
        if q.startswith("eBay requires: "):
            required += [a.strip() for a in q[len("eBay requires: "):].split(",") if a.strip()]
    aspects = item.get("aspects") or {}
    return [a for a in dict.fromkeys(required) if not aspects.get(a)]


def fit_title(item):
    """Claude sometimes overshoots by a character or two: cut the title back to 80 at a word break
    (dropping the least important words, which come last) and keep the original for a person to see."""
    title = " ".join(item["title"].split())
    if len(title) > TITLE_MAX:
        item["title_trimmed_from"] = title
        cut = title[:TITLE_MAX + 1]
        title = (cut[:cut.rindex(" ")] if " " in cut else cut[:TITLE_MAX]).rstrip(" ,-/&+|")
    item["title"] = title


def _matches(photos, find):
    """eBay's image search for the first photo: (matches, agreed category id, its path, required specifics,
    problem). Any failure just means drafting without matches."""
    if not photos or find is None:
        return [], None, None, [], None
    try:
        matches, category_id, path = find(photos[0])
        required = _required_aspects(category_id) if category_id else []
        return matches, category_id, path, required, None
    except Exception as e:  # network, quota, an unreadable photo: draft without matches
        return [], None, None, [], str(e)[:200]


def draft(claude, model, divider, photos, tote=None, effort="medium", note=None, tote_note=None, find=lookup.find):
    """Draft one item. `divider` and each photo are paths or open files; `note` is the seller's typed
    note (the phone app's replacement for the divider photo) and `tote_note` the note for its whole tote.
    `find` looks the first photo up on eBay (see lookup.find; None to skip). Returns (draft, run info)."""
    matches, category_id, category_path, required, lookup_error = _matches(photos, find)
    content = []
    if matches:
        content.append({"type": "text", "text": "Matches on eBay for the first photo (live listings, asking prices):\n"
                                                + lookup.for_prompt(matches)})
    if required:
        content.append({"type": "text", "text": "eBay's category for it: %s. Item specifics eBay requires there "
                                                "(fill every one): %s" % (category_path or category_id, ", ".join(required))})
    if tote_note:
        content.append({"type": "text", "text": "The tote note (for every item in this tote; this item's own note "
                                                "wins where they disagree):\n" + tote_note})
    content.append({"type": "text", "text": "Divider photo (the whiteboard note for this item):"})
    if divider is not None:
        content.append(_image_block(divider))
    elif note:
        content[-1]["text"] = "The seller's note about this item:\n" + note
    else:
        content[-1]["text"] = "There is no divider photo or note for this item." if tote_note else \
            "There is no divider photo for this item."
    content.append({"type": "text", "text": "Item photos, in listing order:"})
    content += [_image_block(p) for p in photos]
    content.append({"type": "text", "text": "Draft the listing."})

    started = time.monotonic()
    with claude.messages.stream(
        model=model,
        max_tokens=16000,
        system=_system(SYSTEM + seller_notes() + style_examples()),
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": content}],
    ) as stream:
        response = stream.get_final_message()
    run = {
        "model": model,
        "effort": effort,
        "seconds": round(time.monotonic() - started, 1),
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cost_usd": round(cost(model, response.usage), 4),
        "stop_reason": response.stop_reason,
    }
    if response.stop_reason != "end_turn":
        raise RuntimeError("Claude stopped early (%s)" % response.stop_reason)
    out = json.loads(next(b.text for b in response.content if b.type == "text"))

    item = {
        "whiteboard_notes": out["whiteboard_notes"],
        "title": out["title"],
        "condition": out["condition"],
        "condition_description": out["condition_description"],
        "description": out["description"],
        "aspects": {a["name"]: a["values"] for a in out["aspects"] if a["values"]},
        "comp_query": out["comp_query"],
        "price": round(out["price_guess"], 2),
        "price_note": out["price_note"] or "Claude's guess; check comps",
        "package": out["package"],
        "item_size": out["item_size"],
        "needs_check": clean_questions(out["needs_check"]),
        "category_guess": out["category_guess"],
    }
    if isinstance(out.get("quantity"), int) and 1 < out["quantity"] <= 999:
        item["quantity"] = out["quantity"]
    if tote_note:
        item["tote_note"] = tote_note
    if out["policy_flag"].strip():
        item["skip"] = "Claude flagged it: " + out["policy_flag"].strip()
    fit_title(item)
    if matches:
        item["ebay_matches"] = [{k: m.get(k) for k in ("title", "price", "condition", "category", "url", "image")}
                                for m in matches[:8]]
    if lookup_error:
        item["lookup_error"] = lookup_error
    (found_id, found_path), others = _category(out["category_query"])
    if category_id:  # the matches agreed; the word search is the runner-up
        item["category_id"], item["category"] = category_id, category_path
        others = [(found_id, found_path)] + others if found_id and found_id != category_id else others
    else:
        item["category_id"], item["category"] = found_id, found_path
        required = _required_aspects(found_id) if found_id else []
    if others:
        item["category_alternatives"] = [{"id": i, "path": p} for i, p in others if i][:3]
    if item["category_id"]:
        item["required_aspects"] = required
        fill_measurements(item, out["item_size"])
    item["drafted_by"] = run
    return item, run


RESOLVE_SYSTEM = """You revise an eBay draft listing for a small resale business. When it was \
drafted from photos, some questions were left open; a person who has the item in hand has now \
answered some of them. Their answers are facts about the item: they override the photos and the \
current draft. Put each answer where it belongs:
- what's included or missing, whether it was tested or works: condition_description and the \
condition paragraph of description; in the title too when buyers search for it ("Complete", \
"Tested", "Missing Lid").
- sealed, new or unused: condition (NEW only for sealed and unused; NEW_OTHER for open box or \
unused without its packaging), and drop any wording about wear or use; "New Sealed" in the title.
- broken or not working: FOR_PARTS_OR_NOT_WORKING, and say what's wrong.
- brand, model, size, edition, measurements and the like: aspects (eBay's usual names), and the \
title when buyers search for them.
Change only what the answers affect and keep everything else as it is, word for word. Never add \
details the answers and the draft don't give.
- {TITLE_RULES}
- still_open: almost always empty. Only a new question the answers make essential (the answer \
was "not sure" about something that changes the price a lot). Never repeat or reword a question \
that was answered, skipped or is still open, and never ask about weight, size, measurements or \
packing: the person edits those directly.
- summary: one short plain sentence on what you changed, for the person to check.""".replace("{TITLE_RULES}", TITLE_RULES)

_ASPECTS = SCHEMA["properties"]["aspects"]
RESOLVE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "condition": {"type": "string", "enum": CONDITIONS},
        "condition_description": {"type": "string"},
        "description": {"type": "string"},
        "aspects": _ASPECTS,
        "still_open": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["title", "condition", "condition_description", "description", "aspects", "still_open", "summary"],
    "additionalProperties": False,
}

RESOLVED_FIELDS = ("title", "condition", "condition_description", "description", "aspects")


def resolve(claude, model, item, answers, effort="low", settled=()):
    """Rewrite a draft from a person's answers to its open questions: one small text-only request (no
    photos), a few cents. `answers` is [(question, answer)]. Returns (new values for RESOLVED_FIELDS
    plus still_open and summary, run info)."""
    current = {k: item.get(k) for k in RESOLVED_FIELDS}
    current["whiteboard_notes"] = item.get("whiteboard_notes") or ""
    if item.get("tote_note"):
        current["tote_note"] = item["tote_note"]  # the item's own note (whiteboard_notes) wins over it
    text = ("The draft as it is now (JSON):\n" + json.dumps(current, indent=1) + "\n\nThe person's answers:\n"
            + "\n".join("Q: %s\nA: %s" % qa for qa in answers)
            + ("\n\nAlready settled, never ask again:\n" + "\n".join("- " + q for q in settled) if settled else "")
            + "\n\nRevise the draft.")
    started = time.monotonic()
    with claude.messages.stream(
        model=model,
        max_tokens=8000,
        system=RESOLVE_SYSTEM + seller_notes(),
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": RESOLVE_SCHEMA}},
        messages=[{"role": "user", "content": text}],
    ) as stream:
        response = stream.get_final_message()
    run = {
        "model": model,
        "effort": effort,
        "seconds": round(time.monotonic() - started, 1),
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
        "cost_usd": round(cost(model, response.usage), 4),
        "stop_reason": response.stop_reason,
    }
    if response.stop_reason != "end_turn":
        raise RuntimeError("Claude stopped early (%s)" % response.stop_reason)
    out = json.loads(next(b.text for b in response.content if b.type == "text"))
    out["aspects"] = {a["name"]: a["values"] for a in out["aspects"] if a["values"]}
    return out, run
