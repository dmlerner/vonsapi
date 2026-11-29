"""Vons product -> Walmart item, deterministic (no LLM), cached and pinnable in ~/.config/walmart/map.json.

Walmart has no purchase history for this account, so the "usual" list is the Vons usual list
(vons/history.py) mapped onto Walmart. For each Vons item: search walmart.com for the cleaned name
(and, for store brands, the name without the brand), score every result, keep the best:

- name words: how many of the Vons item's key words the Walmart name has (recall, x2.5) and how
  few extra words it carries (precision, x1.5): "Banana" beats "Freeze Dried Banana Chips";
- brand: the Walmart name starts with the Vons first word (+0.8; "Boneless Whole Pork ..." is not a
  brand, so it no longer drags in "Sliced Boneless Pork Belly"); a Vons store brand (Lucerne, Signature
  SELECT, O Organics, Open Nature, ...) maps onto Walmart's Great Value / Marketside (+0.4), and neither
  side's store-brand words count as name words ("Lucerne Milk Whole" = "milk whole");
- size: log ratio of the package sizes in the same unit (oz, fl oz, count), up to -0.6;
- form: a processed form the Vons name doesn't name (powder, sliced, canned, frozen, spread, ...) -1.0;
  organic when the Vons item isn't -0.5; for a loose Vons item, a Walmart "each" item +0.4, a bag -1.5,
  a can, jar, pouch or frozen pack -0.5 (Vons often leaves "Frozen" off packaged foods, so only here);
- delivery: in stock and deliverable from the delivery store (+0.5, else -0.3: the same product out of
  stock today still beats a different product, since the map is cached and stock changes; compare and
  `usual` flag it, `oos --swap` finds a substitute at cart time); marketplace
  (third-party) sellers are never candidates; a small bonus for search rank and cheaper unit price.

An entry below MIN_SCORE is not mapped. `pinned: true` entries are never touched: `walmart map BPN
USITEMID` pins one. `factor` = Vons package size / Walmart package size; `usual --add` and `compare`
scale the quantity by it (a 24 oz Vons jar -> 1.5 x a 16 oz Walmart jar, rounded).
"""
import json
import math
import re

from . import units
from .transport import CONF, Blocked

MAP = CONF / "map.json"
WALLED = CONF / "walled.json"   # bpn -> query that drew a PerimeterX wall; skipped until `usual --refresh`
MIN_SCORE = 3.0
VERSION = 3   # bump when scoring changes: unpinned entries from an older version are re-mapped
STORE_BRANDS = {"lucerne", "signature", "o", "open", "safeway", "waterfront", "primo", "debi", "refreshe",
                "soleil", "value", "ready", "bettergoods"}
WALMART_STORE_BRANDS = ("great value", "marketside", "freshness guaranteed", "bettergoods")
STOP = {"the", "and", "with", "of", "a", "in", "for", "fresh", "prepacked", "prepackaged", "pre", "packaged",
        "family", "size", "frozen", "meal", "all", "natural", "each", "per", "bag", "pack", "-", "select", "farms",
        "oz", "fl", "lb", "lbs", "ct", "count", "large", "medium", "small", "bunch", "tub", "box", "pk",
        "milkfat", "pound", "ounce", "gallon", "gal", "bulk", "container", "jar", "can", "bottle", "tray",
        "piece", "ea"}   # not "whole": whole milk vs 2% milk
STORE_BRAND_RE = re.compile(r"^\s*(lucerne( farms)?|signature( select| farms| cafe| care| kitchens)*(/\w+)?|open nature|"
                            r"o organics|safeway( kitchens)?|waterfront bistro|primo taglio|debi lilly|refreshe|soleil|"
                            r"value corner|ready meals|bettergoods|great value|marketside|freshness guaranteed)\b[\s,]*", re.I)
SIZE_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:fl\.?\s*oz|oz|ounces?|lbs?|pounds?|ct|count|pk|pack|gal|gallons?|liters?|l|ml|g)\b\.?",
                     re.I)
FORM_WORDS = {"powder", "canned", "dried", "sliced", "diced", "chopped", "minced", "shredded", "spiral",
              "juice", "syrup", "sauce", "seasoning", "ground", "preserve", "jam", "jelly", "chip", "pickled",
              "peeled", "puree", "paste", "spread"}   # a processed form of the thing: "Garlic" is not garlic powder
LOOSE_PACK = {"mass": 16.0, "ct": 3.0}   # a Walmart bag/pack this big is not a loose Vons item sold each


def load_map(path=None):
    try:
        return json.loads((path or MAP).read_text())
    except (OSError, ValueError):
        return {}


def save_map(m, path=None):
    p = path or MAP
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(m, indent=1, sort_keys=True))


def _stem(w):
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("es") and w[-3] in "sxz":
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def base_name(name):
    """'Kerrygold Cheese Reserve Cheddar - 7 Oz' -> 'Kerrygold Cheese Reserve Cheddar'."""
    return re.sub(r"\s+-\s+[\d.].*$", "", name).strip()


def strip_store_brand(name):
    """'Signature SELECT/FARMS Red Potatoes' -> 'Red Potatoes'; 'Great Value, 2% Milk' -> '2% Milk'."""
    return STORE_BRAND_RE.sub("", name, count=1)


def key_words(name):
    name = strip_store_brand(name)
    t = re.sub(r"[’']s\b", "s", name.lower())
    t = re.sub(r"\b(low|reduced|fat)[- ](fat|free)\b", r"\1\2", t)   # "Low-Fat" / "low fat" = Vons "Lowfat"
    t = re.sub(r"\d+(?:\.\d+)?\s*(?:fl\.?\s*oz|oz|lbs?|ct|count|pk|pack|gal|gallon|l|ml|g)\b", " ", t)
    words = re.findall(r"[a-z][a-z0-9%]*|\d+%", t)
    return {_stem(w) for w in words if w not in STOP}


def brand_of(name):
    return re.sub(r"[^a-z]", "", name.lower().split()[0]) if name.split() else ""


def queries(name):
    """Search queries for a Vons item name, most specific first."""
    clean = lambda t: re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 %.]", " ", SIZE_RE.sub(" ", t))).strip(" .")
    base = clean(base_name(name).replace("'", "").replace("’", ""))   # no punctuation: PerimeterX walled a query with an apostrophe
    qs = [base]
    words = base.split()
    unbranded = clean(strip_store_brand(base))
    if unbranded != base:
        qs.append(unbranded)               # store brand: Walmart's own brand is the match
    elif len(words) > 2:
        qs.append(" ".join(words[1:]))     # without the brand word
    return list(dict.fromkeys(q for q in qs if q))


def score(vons_name, cand, rank=0, vons_size=None):
    """Score one Walmart candidate (a parse_item dict) for a Vons item name; higher is better."""
    a, b = key_words(vons_name), key_words(cand["name"])
    if not a:
        return -9.0
    inter = len(a & b)
    s = 2.5 * inter / len(a) + 1.5 * inter / max(1, len(b))
    brand = brand_of(vons_name)
    cname = cand["name"].lower()
    if brand in STORE_BRANDS:
        if cname.startswith(WALMART_STORE_BRANDS):
            s += 0.4
    elif brand and brand_of(cand["name"]) == brand and len(a) > 1:
        s += 0.8
    vsize = vons_size if vons_size is not None else units.parse_size(vons_name)
    s -= units.size_penalty(vsize, cand.get("size") or {})
    vw, cw = raw_words(vons_name), raw_words(cand["name"])
    if (cw & FORM_WORDS) - vw:
        s -= 1.0   # "Garlic" -> garlic powder, "Carrots" -> canned sliced carrots, "Zucchini" -> frozen spirals
    if "organic" in cw and "organic" not in vw:
        s -= 0.5
    if not vsize:  # Vons sells it loose ("Lemon Large"): prefer Walmart's "each" item over its 5 lb bag or a can
        if is_loose_to_pack(vsize, cand.get("size") or {}):
            s -= 1.5
        if (cw & {"can", "jar", "pouch", "frozen"}) - vw:
            s -= 0.5
        if re.search(r"\b(each|1\s?ea)\b", cname):
            s += 0.4
    s += 0.5 if cand.get("delivery") else -0.3
    s += 0.25 / (1 + rank)
    if cand.get("unit_price"):
        s += 0.0   # the unit price only breaks exact ties, see best()
    return s


def pick_best(vons_name, cands, vons_size=None):
    """(score, cand) of the best candidate, or (None, None). Third-party sellers never qualify."""
    pool = [(i, c) for i, c in enumerate(cands) if c.get("store_item") and c.get("price") is not None]
    scored = [(score(vons_name, c, i, vons_size), c) for i, c in pool]
    scored.sort(key=lambda t: (-round(t[0], 3), t[1].get("unit_price") or 9e9))
    return scored[0] if scored else (None, None)


def raw_words(name):
    return {_stem(w) for w in re.findall(r"[a-z]+", re.sub(r"[’']s\b", "s", name.lower()))}


def is_loose_to_pack(vons_size, cand_size):
    """A Vons item with no package size (produce sold each) against a Walmart bag or multi-pack."""
    return not vons_size and any(cand_size.get(k, 0) >= v for k, v in LOOSE_PACK.items())


def qty_factor(vons_size, cand_size):
    if is_loose_to_pack(vons_size, cand_size):
        return 0.01   # 3 loose lemons -> one 2 lb bag (scaled_qty never goes below 1)
    r = units.size_ratio(vons_size, cand_size)
    if not r:
        return 1.0
    f = r[1]
    return f if 0.2 <= f <= 6 else 1.0


def scaled_qty(qty, factor):
    return max(1, int(math.floor(qty * factor + 0.5)))


def entry_for(bpn, vons_name, score_, cand, vons_size):
    return {"bpn": str(bpn), "vons_name": vons_name, "usItemId": cand["usItemId"], "offerId": cand["offerId"],
            "name": cand["name"], "price": cand["price"], "size": cand.get("size") or {},
            "vons_size": vons_size, "factor": round(qty_factor(vons_size, cand.get("size") or {}), 3),
            "score": round(score_, 2), "delivery": cand.get("delivery", False), "pinned": False, "v": VERSION}


def map_item(w, bpn, vons_name, m=None, force=False, log=print):
    """Map one Vons item (cache first). Returns the map entry; entry['usItemId'] is None if nothing fits."""
    m = load_map() if m is None else m
    ent = m.get(str(bpn))
    if ent and (ent.get("pinned") or (not force and ent.get("usItemId") and ent.get("v") == VERSION)):
        return ent
    vsize = units.parse_size(vons_name)
    walled = load_map(WALLED)
    if str(bpn) in walled and not force:
        return {"bpn": str(bpn), "vons_name": vons_name, "usItemId": None, "pinned": False, "score": None,
                "best_guess": "skipped: its search drew a PerimeterX wall (pin it: walmart map BPN USITEMID)"}
    cands = []
    try:
        for q in queries(vons_name):
            cands += [c for c in w.search(q, n=20) if c["usItemId"] not in {x["usItemId"] for x in cands}]
            sc, best = pick_best(vons_name, cands, vsize)
            if sc is not None and sc >= MIN_SCORE + 1.0:   # a clearly good hit on the first query: stop
                break
    except Blocked:
        walled[str(bpn)] = q
        save_map(walled, WALLED)
        raise
    sc, best = pick_best(vons_name, cands, vsize)
    if best is None or sc < MIN_SCORE:
        ent = {"bpn": str(bpn), "vons_name": vons_name, "usItemId": None, "pinned": False,
               "best_guess": best["name"] if best else None, "score": round(sc, 2) if sc is not None else None}
    else:
        ent = entry_for(bpn, vons_name, sc, best, vsize)
    m[str(bpn)] = ent
    save_map(m)
    return ent


def pin(w, bpn, us_item_id, vons_name=None, log=print):
    """Pin Vons item `bpn` to a Walmart usItemId (looked up live for its offerId, name, price).
    us_item_id "none": pin it as having no Walmart equivalent (compare and usual skip it)."""
    m = load_map()
    old = m.get(str(bpn), {})
    vname = vons_name or old.get("vons_name") or str(bpn)
    if str(us_item_id).lower() == "none":
        ent = {"bpn": str(bpn), "vons_name": vname, "usItemId": None, "pinned": True, "score": None,
               "best_guess": "pinned: no Walmart equivalent"}
        m[str(bpn)] = ent
        save_map(m)
        return ent
    cand = w.lookup(us_item_id)
    vsize = units.parse_size(vname)
    ent = entry_for(bpn, vname, 99.0, cand, vsize)
    ent["pinned"] = True
    m[str(bpn)] = ent
    save_map(m)
    return ent
