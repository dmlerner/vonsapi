"""Vons food mapping: foods.json (pinned products and commodity specs) -> in-stock Candidates.

Read-only against Vons: this only searches (`vons.direct.search`), never touches the cart.
`candidates(name)` returns `Candidate`s, cheapest $/lb first for commodity specs and in ranked
order for pinned foods. Prices are normalised to $/lb whatever the API's `pricePer` unit is
(LB, OZ, EA, CT). Nutrition is not in the search results; `Candidate.fdc_id` points into FDC and
follows the pick (90% lean vs 93% lean get different ids; a spec with `accept.lean_pct` only accepts values its `fdc.lean_pct` maps).

foods.json (shipped default `data/foods.json`, user file `paths.foods_json()` overrides by key):
  pinned:    {"pinned": [bpn, ...ranked], "query": "fage 2% greek", "fdc": 12345}
  commodity: {"each_g": grams of one bunch/head when the API lists no weight, "count_g": grams per egg
              for "N Count" packs, "query": [...], "shelf": [...], "require_any": [...], "require_all": [...], "exclude": [...],
              "accept": {"lean_pct": [90, 96]}, "unit": "lb", "fdc": id | {"default": id, "lean_pct": {...}},
              "yield": usable share of what is bought, e.g. 0.45 for "lime juice" bought as limes}
"""
import json
import math
import re
import time
from dataclasses import dataclass, asdict
from pathlib import Path

from . import paths

G_PER_LB = 453.592
G_PER_OZ = G_PER_LB / 16
DATA_FOODS = Path(__file__).parent / "data" / "foods.json"


class FoodsError(Exception):
    pass


@dataclass(frozen=True)
class Candidate:
    bpn: str
    name: str
    price: float                 # what one unit costs now (the sale price)
    base_price: float            # regular price; on_sale = price < base_price
    on_sale: bool
    sell_by_weight: str          # I fixed item, P prepacked by weight, W weighed (loose produce)
    pack_g: float | None         # grams in one fixed pack (I, P)
    average_g: float | None      # grams of one loose unit (W); order ceil(g / average_g) units
    price_per_lb: float | None   # $/lb, None when no weight is known
    fdc_id: int | None
    in_stock: bool               # in stock for delivery
    shelf: str = ""
    lean_pct: int | None = None

    @property
    def unit_g(self):
        return self.average_g if self.sell_by_weight == "W" else self.pack_g

    def units_needed(self, grams: float) -> int | None:
        """Whole units (packs, or loose pieces) to cover `grams`; None when the weight is unknown."""
        return math.ceil(grams / self.unit_g - 1e-9) if self.unit_g else None

    def cost_for(self, grams: float):
        """(units, dollars) to cover `grams` with whole units, or None when the weight is unknown.
        The one cost function for choosing between packs (plan, cart dry-run)."""
        n = self.units_needed(grams)
        return None if not n else (n, round(n * self.price, 2))

    def to_dict(self):
        return asdict(self)


# ---- foods.json ------------------------------------------------------------------------------

def _norm(s):
    return re.sub(r"\s+", " ", s.strip().lower())


def load_foods() -> dict:
    """Shipped defaults, overridden by the user's foods.json (except its `auto` entries). Keys starting with '_'
    are comments."""
    foods = json.loads(DATA_FOODS.read_text())
    user = paths.foods_json()
    if user.exists():
        # hand-written user entries override; auto_map's guesses never shadow a hand-tuned shipped spec
        foods.update({k: v for k, v in json.loads(user.read_text()).items() if not (v.get("auto") and k in foods)})
    return {k: v for k, v in foods.items() if not k.startswith("_")}


# Preference: red onion over yellow/white/plain, always (the recipe's own fdc still sets nutrition).
# Names with one of these words are a different ingredient and keep their own spec.
PREFERRED_ONION = "red onion"
_NOT_A_BULB_ONION = {"green", "spring", "powder", "pearl", "pickled", "fried", "crispy", "soup", "flakes", "dried",
                     "minced", "salt", "rings"}


def _onion_preference(n: str, foods: dict) -> str | None:
    words = set(re.findall(r"[a-z]+", n))
    if not words & {"onion", "onions"} or words & _NOT_A_BULB_ONION or PREFERRED_ONION not in foods:
        return None
    return PREFERRED_ONION


def lookup(name: str, foods: dict | None = None) -> tuple[str, dict]:
    """(key, spec) by key or alias, case-insensitive. Any bulb onion (yellow, white, plain, 'shallot or
    yellow onion') resolves to PREFERRED_ONION."""
    foods = load_foods() if foods is None else foods
    n = _norm(name)
    if pref := _onion_preference(n, foods):
        return pref, foods[pref]
    for key, spec in foods.items():
        if n == _norm(key) or n in [_norm(a) for a in spec.get("aliases", [])]:
            return key, spec
    raise FoodsError(f"no food {name!r} in foods.json; add a pinned product or a commodity spec "
                     f"(known: {', '.join(sorted(foods))})")


# ---- normalising a search doc ----------------------------------------------------------------

_SIZE = re.compile(r"(\d+)\s*-\s*(\d*\.?\d+)\s*(?:fl\.?\s*)?(lbs?|oz|ml|l|liters?)\b|(\d*\.?\d+)\s*(?:fl\.?\s*)?(lbs?|oz|ml|l|liters?)\b", re.I)
_G_PER_UNIT = {"ml": 1.0, "l": 1000.0}      # liquids: 1 ml ~ 1 g
_COUNT = re.compile(r"(\d+)\s*(?:count|ct)\b", re.I)


def _name_grams(name):
    """Pack weight from a name like '... - 3 Lb' / '15 Oz' / '3-10 Oz'; the last mention wins."""
    last = None
    for m in _SIZE.finditer(name):
        count, qty, unit = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (1, m.group(4), m.group(5))
        u = unit.lower()
        per = G_PER_LB if u.startswith("lb") else G_PER_OZ if u == "oz" else _G_PER_UNIT["ml" if u == "ml" else "l"]
        last = float(count) * float(qty) * per
    return last


def _avg_lb(doc):
    try:
        return float((doc.get("averageWeight") or [0])[0])
    except (TypeError, ValueError):
        return 0.0


def _lean_pct(name):
    m = re.search(r"(\d+)\s*%\s*lean", name, re.I)
    return int(m.group(1)) if m else None


def _in_stock(doc):
    ch = doc.get("channelInventory") or {}
    el = doc.get("channelEligibility") or {}
    return (doc.get("status", "active") == "active" and str(doc.get("inventoryAvailable")) == "1"
            and str(ch.get("delivery")) == "1" and el.get("delivery", True) is not False)


def _fdc(spec, lean):
    f = spec.get("fdc")
    if isinstance(f, dict):
        return f.get("lean_pct", {}).get(str(lean), f.get("default")) if lean else f.get("default")
    return f


def normalize(doc: dict, spec: dict | None = None) -> Candidate:
    """One search doc -> Candidate. $/lb comes from the best weight source available: the average
    weight for P/W items, else the size in the name, else the API's own unit price."""
    spec = spec or {}
    price, base = float(doc.get("price") or 0), float(doc.get("basePrice") or doc.get("price") or 0)
    sbw = doc.get("sellByWeight") or "I"
    uom = (doc.get("unitOfMeasure") or "").upper()
    per = doc.get("pricePer")
    avg_g = _avg_lb(doc) * G_PER_LB or None
    pack_g = average_g = None
    ppl = None
    if sbw == "W":
        average_g = avg_g
        ppl = per if uom == "LB" and per else (price / (avg_g / G_PER_LB) if avg_g else None)
    elif sbw == "P":
        pack_g = avg_g or _name_grams(doc["name"])
        ppl = per if uom == "LB" and per else (price / (pack_g / G_PER_LB) if pack_g else None)
    else:  # I: fixed item; its name usually carries the size
        pack_g = _name_grams(doc["name"]) or avg_g
        if not pack_g and per and uom in ("LB", "OZ"):
            pack_g = price / per * (G_PER_LB if uom == "LB" else G_PER_OZ)
        if not pack_g and spec.get("count_g") and (m := _COUNT.search(doc["name"])):
            pack_g = int(m.group(1)) * spec["count_g"]        # eggs: "18 Count"
        if not pack_g and spec.get("each_g") and uom in ("EA", "CT"):
            pack_g = spec["each_g"]                           # a bunch/head with no weight listed
        ppl = price / (pack_g / G_PER_LB) if pack_g else None
    lean = _lean_pct(doc["name"])
    return Candidate(
        bpn=str(doc["pid"]), name=doc["name"], price=price, base_price=base, on_sale=price < base - 1e-9,
        sell_by_weight=sbw, pack_g=pack_g, average_g=average_g,
        price_per_lb=round(ppl, 4) if ppl else None, fdc_id=_fdc(spec, lean), in_stock=_in_stock(doc),
        shelf=doc.get("shelfName", ""), lean_pct=lean)


# ---- filtering and ranking -------------------------------------------------------------------

def accepts(doc: dict, spec: dict) -> bool:
    """Commodity filter: right shelf, name has a required word, no excluded word, accepted values."""
    name = doc["name"].lower()
    if spec.get("shelf") and doc.get("shelfName", "").lower() not in [s.lower() for s in spec["shelf"]]:
        return False
    if spec.get("require_any") and not any(w.lower() in name for w in spec["require_any"]):
        return False
    if not all(w.lower() in name for w in spec.get("require_all", [])):
        return False
    if any(w.lower() in name for w in spec.get("exclude", [])):
        return False
    lo_hi = spec.get("accept", {}).get("lean_pct")
    if lo_hi:
        lean = _lean_pct(doc["name"])
        if lean is None or not lo_hi[0] <= lean <= lo_hi[1]:
            return False
        f = spec.get("fdc")
        if isinstance(f, dict) and "lean_pct" in f and str(lean) not in f["lean_pct"]:
            return False        # a variant with different macros but no FDC id of its own: never accept
    return True


def cheapest_for(cands, grams: float):
    """(candidate, units, cost) with the lowest total cost for `grams` (ties: lower $/lb, then bpn)."""
    best = None
    for c in cands:
        uc = c.cost_for(grams)
        if uc and (best is None or (uc[1], c.price_per_lb or 0, c.bpn) < (best[2], best[0].price_per_lb or 0, best[0].bpn)):
            best = (c, uc[0], uc[1])
    return best


def live_search(q, rows=15):
    from vons.direct import search
    return search(q, rows=rows)


def candidates(name: str, search_fn=live_search, foods: dict | None = None, pause: float = 0.0,
               in_stock_only: bool = True) -> list[Candidate]:
    """Candidates for a food. Commodity: accepted, in stock for delivery, cheapest $/lb first
    (items with no known weight are dropped). Pinned: the pinned bpns found by the query, in ranked
    order, in stock or not (check `in_stock`). `search_fn(q)` returns docs; tests pass a fixture."""
    key, spec = lookup(name, foods)
    queries = spec["query"] if isinstance(spec.get("query"), list) else [spec.get("query") or key]
    seen: dict[str, dict] = {}
    for i, q in enumerate(queries):
        if i and pause:
            time.sleep(pause)
        for d in search_fn(q):
            seen.setdefault(str(d["pid"]), d)
    if spec.get("pinned"):
        order = [str(b) for b in spec["pinned"]]
        found = [normalize(seen[b], spec) for b in order if b in seen]
        if not found:
            raise FoodsError(f"{key}: none of the pinned products {order} showed up for {queries}; "
                             "check the bpn or the query")
        return found
    out = [normalize(d, spec) for d in seen.values() if accepts(d, spec)]
    out = [c for c in out if c.price_per_lb is not None and (c.in_stock or not in_stock_only)]
    return sorted(out, key=lambda c: (c.price_per_lb, c.bpn))


# ---- auto-mapping new foods (import / generate pipeline) -----------------------------------------

import os

_DESCRIPTORS = {"raw", "drained", "cooked", "fresh", "canned", "lean", "low", "sodium", "and", "or", "of", "the"}


def offline() -> bool:
    """True when live Vons searches are disabled (tests set MEALPREP_OFFLINE=1)."""
    return bool(os.environ.get("MEALPREP_OFFLINE"))


def _words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z]+", name.lower()) if w not in _DESCRIPTORS and len(w) > 2]


# Recipe-site names -> what a US grocery search calls them (applied to the search words only).
_SYNONYMS = {"scallions": "green onions", "scallion": "green onion", "capsicum": "bell pepper",
             "yoghurt": "yogurt", "coriander leaves": "cilantro", "egg whole": "eggs", "whole egg": "eggs",
             "lentils raw": "lentils dry", "cooking salt": "salt", "cooking oil": "vegetable oil",
             "tofu raw firm prepared with calcium sulfate": "extra firm tofu",
             "tofu firm raw prepared with calcium sulfate": "extra firm tofu", "paprika powder": "paprika", "turmeric powder": "turmeric", "plain yogurt": "plain yogurt"}


def _synonymize(food: str) -> str:
    f = " ".join(re.findall(r"[a-z]+", food.lower()))
    for k, v in _SYNONYMS.items():
        f = re.sub(rf"\b{k}\b", v, f)
    return f


# Auto-spec excludes. The user prefers fresh, whole ingredients: no frozen and no precut (FRESH_EXCLUDE) unless the
# recipe's food name asks for it ("frozen peas", "diced tomatoes canned").
FRESH_EXCLUDE = ("frozen", "diced", "chopped", "sliced", "shredded", "riced", "spiralized", "florets", "minced",
                 "cubed", "stir fry", "stir-fry", "steam")
AUTO_EXCLUDE = ("organic", "seasoned", "marinated", "breaded", "cooked", "sauce", "soup", "pet ") + FRESH_EXCLUDE


def spec_for(food: str, fdc: int | None) -> dict:
    """Deterministic commodity spec for a recipe food name: every content word must be in the product name
    (plural-insensitive); the query is the name minus FDC-style descriptors (raw, drained, ...)."""
    words = _words(_synonymize(food))
    # an exclude word that is part of the food itself ("fish sauce", "tomato sauce", "cooked rice", "frozen peas",
    # "diced tomatoes") can't exclude
    exclude = [w for w in AUTO_EXCLUDE if w.strip() not in food.lower()]
    return {"query": [" ".join(words)], "require_all": [w[:-1] if w.endswith("s") and len(w) > 3 else w for w in words],
            "exclude": exclude, "unit": "lb", "fdc": fdc}


def _relaxed_specs(spec: dict):
    """Looser specs for names of 3+ words ("white rice long", "cumin seed ground"): drop one required word at a
    time, so a descriptor the product name doesn't carry doesn't block the map. 2-word names stay strict."""
    req = spec["require_all"]
    if len(req) < 3:
        return
    for i in range(len(req)):
        yield {**spec, "require_all": req[:i] + req[i + 1:]}


def remember(key: str, spec: dict):
    """Persist a mapping in the user's foods.json (overrides shipped defaults by key)."""
    p = paths.foods_json()
    data = json.loads(p.read_text()) if p.exists() else {}
    data[key] = spec
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


def auto_map(food: str, fdc: int | None, search_fn=None, foods: dict | None = None, save: bool = True) -> dict | None:
    """Map one unmapped recipe food to a Vons commodity spec via a read-only search. Returns the spec (saved to
    the user foods mapping) when at least one in-stock product with a known weight passes it, else None."""
    if fdc is None:
        return None
    search_fn = search_fn or live_search
    spec = spec_for(food, fdc)
    try:
        docs = search_fn(spec["query"][0])
    except Exception:           # blocked / network: leave unmapped, the caller rejects
        return None

    def usable(sp):
        return any(c.in_stock and c.price_per_lb is not None
                   for c in (normalize(d, sp) for d in docs if accepts(d, sp)))
    if not usable(spec):
        # a looser word set, then the same words allowing store-brand organic ("O Organics Tahini")
        loose = [*_relaxed_specs(spec), {**spec, "exclude": [w for w in spec["exclude"] if w != "organic"]}]
        spec = next((sp for sp in loose if usable(sp)), None)
        if spec is None:
            return None
    if save:
        remember(_norm(food), {**spec, "auto": True})
    return spec


def is_staple(food: str, staples: dict) -> bool:
    """A pantry staple, ignoring word order and descriptors ("thyme dried" == "dried thyme", "garlic raw" == "garlic")."""
    from . import pantry
    return pantry.norm(food) in staples or frozenset(_words(food)) in {frozenset(_words(k)) for k in staples}


def ensure_mapped(components, search_fn=None, foods: dict | None = None, staples: dict | None = None) -> list[str]:
    """Foods (of `components`: objects with .food/.fdc) that are neither staples nor mapped, after trying to
    auto-map each. Searching is read-only; with offline() or no search possible they just stay unmapped."""
    from . import pantry
    foods = load_foods() if foods is None else foods
    staples = pantry.load()["staples"] if staples is None else staples
    bad = []
    for c in components:
        if is_staple(c.food, staples):
            continue
        try:
            lookup(c.food, foods)
            continue
        except FoodsError:
            pass
        if not offline() and (spec := auto_map(c.food, c.fdc, search_fn)):
            foods[_norm(c.food)] = spec
        elif c.food not in bad:
            bad.append(c.food)
    return bad


# ---- CLI -------------------------------------------------------------------------------------

def _row(c: Candidate):
    size = f"{c.pack_g / G_PER_LB:.2f} lb" if c.pack_g else f"~{c.average_g / G_PER_LB:.2f} lb ea"
    sale = f" (was ${c.base_price:.2f})" if c.on_sale else ""
    stock = "" if c.in_stock else "  OUT OF STOCK"
    return (f"{c.bpn:>10}  ${c.price_per_lb or 0:>6.2f}/lb  ${c.price:>6.2f}{sale}  {size:>12}  "
            f"fdc {c.fdc_id}  {c.name}{stock}")


def missing_foods(recipes=None, foods: dict | None = None, staples: dict | None = None) -> dict[str, list[str]]:
    """Recipe foods with no foods.json entry (key or alias) and no pantry staple: food -> recipe names."""
    from . import pantry, recipe as recipe_mod
    recipes = recipe_mod.load_all() if recipes is None else recipes
    foods = load_foods() if foods is None else foods
    staples = pantry.load()["staples"] if staples is None else staples
    out: dict[str, list[str]] = {}
    for r in recipes:
        for c in r.components:
            if is_staple(c.food, staples):
                continue
            try:
                lookup(c.food, foods)
            except FoodsError:
                if r.name not in out.setdefault(c.food, []):
                    out[c.food].append(r.name)
    return out


def _cmd_foods(args):
    if args.missing:
        miss = missing_foods()
        for food, recipes in sorted(miss.items()):
            print(f"{food}  <- {', '.join(recipes)}")
        return 1 if miss else 0
    if not args.name:
        for k, v in sorted(load_foods().items()):
            print(f"{k:24} {'pinned' if v.get('pinned') else 'commodity'}")
        return 0
    try:
        cands = candidates(" ".join(args.name), pause=args.pause)
    except FoodsError as e:
        print(f"mealprep foods: {e}")
        return 1
    except Exception as e:  # SearchBlocked, network
        print(f"mealprep foods: Vons search failed ({e!r}). The search session may be blocked; "
              "try again later or run `vons login`.")
        return 1
    if args.json:
        print(json.dumps([c.to_dict() for c in cands], indent=1))
    else:
        for c in cands[: args.n]:
            print(_row(c))
        if not cands:
            print("no in-stock candidates match the spec")
    return 0


def register(sub):
    p = sub.add_parser("foods", help="show Vons candidates for a food, cheapest $/lb first (search only)")
    p.add_argument("name", nargs="*", help="food name or alias from foods.json; none lists them")
    p.add_argument("-n", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.add_argument("--missing", action="store_true",
                   help="list recipe foods with no foods.json entry and no pantry staple (exit 1 if any)")
    p.add_argument("--pause", type=float, default=4.0, help="seconds between a spec's searches")
    p.set_defaults(func=_cmd_foods)
