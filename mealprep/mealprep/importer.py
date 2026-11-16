"""Import a recipe web page as a DRAFT recipe file.

    mealprep import <url> [--html saved.html] [--out DIR] [--force]

recipe-scrapers reads the page's schema.org data; ingredient-parser-nlp splits each line into
quantity/unit/food. Each food is guessed into a component category (protein/veg/carb/sauce/other)
by keyword lists and mapped to an FDC id with `nutrition.search` (top hit, accepted only when it
covers most of the query words). The result is written to recipes/<slug>.yaml with `draft: true`
and validated with `recipe.parse`. Nothing is guessed silently: every unmapped food, doubtful FDC
match, assumed amount or unconvertible unit is marked `note: UNMAPPED/CHECK/...` on the component
and listed in the file's top-level `notes`. A human reviews, fixes and deletes `draft: true`.
Unmapped foods carry `per_100g` zeros so the file still parses; they count as 0 nutrients until fixed.

The first run of ingredient-parser downloads a small NLTK tagger (network, once).
"""
import re
import sys
from urllib.parse import urlparse
import unicodedata
from fractions import Fraction
from pathlib import Path

import yaml

from . import nutrition, paths, recipe

FLAG_PREFIXES = ("UNMAPPED", "CHECK", "QTY")

_SAUCE = {"sauce", "oil", "vinegar", "stock", "broth", "bouillon", "sugar", "honey", "syrup", "salt", "mirin",
          "sake", "wine", "paste", "mustard", "ketchup", "mayonnaise", "mayo", "cornstarch", "cornflour",
          "seasoning", "spice", "paprika", "cumin", "oregano", "thyme", "basil", "cinnamon", "turmeric",
          "cayenne", "powder", "flakes", "extract", "marinade", "dressing", "salsa", "tahini", "miso",
          "gochujang", "sriracha", "ginger", "pepper", "water", "flour", "molasses", "juice", "zest"}
_VEG_PHRASES = ("bell pepper", "chili pepper", "chilli pepper", "jalapeno", "jalapeño", "capsicum", "sweet pepper")
_CARB = {"rice", "pasta", "noodle", "noodles", "spaghetti", "penne", "potato", "potatoes", "quinoa", "bread",
         "tortilla", "tortillas", "couscous", "oats", "oat", "barley", "farro", "bun", "buns", "wrap", "wraps"}
_PROTEIN = {"chicken", "beef", "pork", "turkey", "shrimp", "prawn", "prawns", "salmon", "fish", "cod", "tuna",
            "tofu", "tempeh", "egg", "eggs", "sausage", "bacon", "lamb", "ham", "steak", "chorizo", "pancetta", "prosciutto", "meatballs", "meatball", "pepperoni", "beans", "bean",
            "lentil", "lentils", "chickpea", "chickpeas", "brisket", "mince", "venison"}
_VEG = {"broccoli", "carrot", "carrots", "onion", "onions", "scallion", "scallions", "shallot", "spinach", "kale",
        "cabbage", "zucchini", "courgette", "cauliflower", "mushroom", "mushrooms", "tomato", "tomatoes",
        "celery", "pea", "peas", "corn", "lettuce", "cucumber", "eggplant", "asparagus", "sprouts", "leek",
        "garlic", "avocado", "squash", "pumpkin", "radish", "beet", "capsicum", "greens", "herbs", "cilantro",
        "parsley", "coriander", "apple"}
_PIECE_G = re.compile(r"(\d+(?:\.\d+)?)\s*g\b")
_SIZE_WORDS = ("small", "medium", "large")
_CANLIKE = {"can", "cans", "jar", "jars", "package", "packages", "pack", "packet", "bottle", "bag", "box", "tin", "tins"}
_PAREN_WEIGHT = re.compile(r"((?:\d+\s+)?\d+/\d+|\d+(?:\.\d+)?)\s*(kg|g|lbs?|pounds?|oz|ounces?)\b", re.I)
_VULGAR = {"½": " 1/2", "¼": " 1/4", "¾": " 3/4", "⅓": " 1/3", "⅔": " 2/3"}
# "salt and pepper to taste" has no amount; it is nutritionally nothing, so assume a pinch without a flag
_TO_TASTE = {"salt", "fine salt", "kosher salt", "sea salt", "black pepper", "pepper", "white pepper", "salt and pepper"}
# Count units FDC has no portion for: typical grams each (applied only after the FDC conversion fails).
_COUNT_G = {"sprig": 1.0, "sprigs": 1.0, "stick": 4.0, "sticks": 4.0, "stalk": 40.0, "stalks": 40.0, "rib": 40.0,
            "ribs": 40.0, "bunch": 90.0, "bunches": 90.0, "handful": 15.0, "handfuls": 15.0, "slice": 12.0, "slices": 12.0,
            "whole": 4.0, "star": 1.0, "can": 400.0, "cans": 400.0, "inch": 5.0, "inches": 5.0}
# Bare counts ("16 olives", "3 star anise") FDC has no portion for: typical grams each, by food keyword.
_FOOD_COUNT_G = (("olive", 4.0), ("star anise", 0.7), ("cinnamon", 3.0), ("bay leaf", 0.2), ("bay leaves", 0.2),
                 ("cardamom", 0.3), ("clove", 0.2), ("jalapeno", 14.0), ("poblano", 120.0), ("serrano", 6.0),
                 ("chilli", 8.0), ("chilies", 8.0), ("chili", 8.0), ("chile", 8.0), ("chillies", 8.0),
                 ("lemongrass", 10.0), ("kaffir", 0.3), ("curry leaves", 0.1), ("anchovy", 4.0))
# "15 ounce can", "2- 15-ounce cans", "2 (14 oz) cans", "10oz. can": the parser glues the weight onto the unit
# ("ounces cans") and loses the per-can weight, so read count x weight-per-container from the text itself.
_CONTAINER = r"(?:cans?|tins?|jars?|packages?|packets?|pack|bottles?|bags?|boxes|box)"
_CONTAINER_WEIGHT = re.compile(
    r"^\s*(?:(\d+(?:\.\d+)?)(?:\s*[x-]\s*|\s+))?\(?\s*(\d+(?:\.\d+)?)[\s-]*(kg|g|grams?|lbs?|pounds?|oz|ounces?)\b\.?\)?\s*"
    + _CONTAINER + r"\b", re.I)
_SMALL = {"pinch": 0.3, "dash": 0.6, "splash": 5.0, "drizzle": 5.0}
# FDC ranks "Chicken, thigh, ... raw" vs "cooked/canned": prefer raw for whole foods unless asked.
_PREFER_RAW = {"protein", "veg", "carb"}
_AVOID = ("cooked", "canned", "frozen", "dehydrated", "roasted", "fried", "babyfood", "baby food",
          "sweetened", "powder")

# Words that say how a food is sold or prepared, not what it is: they alone never justify an FDC match
# ("bacon raw" must not land on "Taro, raw"; "chipotle in adobo sauce" not on "Pulled pork in barbecue sauce").
_GENERIC = {"raw", "canned", "frozen", "dry", "dried", "drained", "cooked", "fresh", "sauce", "ground", "seed",
            "powder", "prepared", "unprepared", "in", "with", "without", "long", "grain"}
# Prepared dishes / other food categories: never a match for a plain ingredient unless the name asks for it.
_DISH = ("dogs", "loaf", "spaghetti", "pasta", "bread", "pizza", "sandwich", "burrito", "lasagna", "soup",
         "entree", "meatballs", "pulled pork", "chili with beans", "focaccia", "salami", "sausage", "frank",
         "meatless", "olive garden", "dinner", "casserole")

_AVOID_ALL = ("reduced", "low sodium", "fat free", "nonfat", "imitation")


def _words(s: str) -> list[str]:
    s = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()      # jalapeño -> jalapeno
    return re.findall(r"[a-z]+", s)


def categorize(food: str) -> str:
    w = set(_words(food))
    low = food.lower()
    if any(p in low for p in _VEG_PHRASES):
        return "veg"
    if w & {"sauce", "stock", "broth", "oil", "vinegar", "paste", "powder", "seasoning", "marinade", "bouillon",
            "cube", "cubes"}:
        return "sauce"                     # "chicken stock", "garlic powder" must not hit the food words
    for cat, words in (("carb", _CARB), ("protein", _PROTEIN), ("sauce", _SAUCE), ("veg", _VEG)):
        if w & words:
            return cat
    return "other"


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-") or "recipe"


def strip_parens(text: str) -> str:
    """Drop (nested) parenthetical asides and trailing ', ...' prep notes the NLP parser trips on."""
    prev = None
    while prev != text:
        prev, text = text, re.sub(r"\([^()]*\)", "", text)
    return re.sub(r"\s+", " ", text.replace("(", " ").replace(")", " ")).strip()


def clean_food(name: str) -> str:
    name = re.split(r"/|\bor\b", strip_parens(name))[0]
    return re.sub(r"\s+", " ", name).strip(" ,.-").lower()


_NOISE = {"fresh", "large", "small", "medium", "ordinary", "good", "quality", "cooking", "japanese", "extra",
          "virgin", "finely", "thinly", "sliced", "chopped", "diced", "minced", "grated", "ground", "boneless",
          "skinless", "lean", "plain", "light", "low", "sodium", "unsalted", "kikkoman", "optional", "whole"}
_SYNONYMS = {"oil": "oil soybean salad cooking", "vegetable oil": "oil soybean salad cooking",
             "cooking oil": "oil soybean salad cooking", "japanese cooking wine": "alcoholic beverage wine cooking",
             "sake": "alcoholic beverage wine cooking",
             "scallion": "onions spring", "scallions": "onions spring", "green onion": "onions spring",
             "chicken thigh fillets": "chicken thigh boneless raw",
             "frozen corn": "corn sweet frozen kernels cut off cob unprepared",
             "diced tomatoes": "tomatoes canned diced", "canned diced tomatoes": "tomatoes canned diced",
             "poblano pepper": "peppers poblano raw", "poblano": "peppers poblano raw",
             "plain greek yogurt": "yogurt greek plain", "greek yogurt": "yogurt greek plain"}
# any of these words (chilli/chile/chillies...) means a hot chili pepper, not the chili-con-carne/soup entries
_CHILI_WORDS = {"chilli", "chillies", "chili", "chilies", "chile", "chiles"}


def search_query(food: str) -> str:
    if food in _SYNONYMS:
        return _SYNONYMS[food]
    if set(_words(food)) & _CHILI_WORDS and not set(_words(food)) & {"powder", "sauce", "flakes", "paste", "con", "carne"}:
        return "peppers hot chili raw"
    kept = [w for w in _words(food) if w not in _NOISE]
    return " ".join(kept) or food


def _starts(desc: str, qseq: list[str]) -> bool:
    return nutrition._tokens(desc)[:len(qseq)] == qseq


def pick_fdc(food: str, category: str, db=None):
    """(fdc_id, description, ok) for the best FDC match, or (None, '', False). A curated alias
    (data/fdc_aliases.yaml) wins and is always ok. Otherwise re-ranks nutrition.search hits:
    description whose first comma-segment is (close to) the query wins, raw preferred for whole
    foods, entries with a portion table preferred (so "2 tbsp"/"1 medium" convert), brand-name
    entries avoided. ok=False means the match is doubtful and gets a CHECK flag."""
    if (a := nutrition.alias_fdc(food, db)) or (a := nutrition.alias_fdc(search_query(food), db)):
        return a[0], a[1], True
    query = search_query(food)
    qseq = nutrition._tokens(query)
    q = set(qseq)
    if not q:
        return None, "", False
    hits = nutrition.search(query, limit=40, db=db)
    if not hits:
        return None, "", False

    # cross-category guard: a hit must cover at least 2/3 of the query's content words (not only raw/canned/sauce...),
    # and may not be a prepared dish unless the food names one. No survivor -> unmapped, never a wrong food.
    core = {t for t in q if t not in {g[:-1] if g.endswith("s") and len(g) > 3 else g for g in _GENERIC}}
    need = -(-2 * len(core) // 3)
    hits = [h for h in hits if len(core & set(nutrition._tokens(h[1]))) >= need
            and not any(d in h[1].lower() and d not in food.lower() for d in _DISH)]
    if not hits:
        return None, "", False

    portions = nutrition.portion_counts([h[0] for h in hits], db)

    def score(item):
        pos, (fid, desc, dt) = item
        low = desc.lower()
        toks = set(nutrition._tokens(desc))
        first = set(nutrition._tokens(desc.split(",")[0]))
        s = -pos * 0.01 - 0.05 * len(toks - q)
        s += 1.0 if first == q else 0.6 if _starts(desc, qseq) else 0
        s += 1.0 * (len(q & toks) / len(q))
        s -= 0.5 * sum(a in low and a not in food.lower() for a in _AVOID_ALL)
        s += 0.4 if portions[fid] else 0                    # no portion table: only grams/oz/lb convert
        s += 0.15 if dt == "sr_legacy_food" else 0          # SR Legacy has the household-unit portions
        s -= 1.0 if re.search(r"[A-Z]{3,}", desc) else 0    # brand entries ("SWANSON", "McDONALD'S")
        if category in _PREFER_RAW:
            s += 0.5 if "raw" in low else 0
            s -= 0.5 * sum(a in low and a not in food.lower() for a in _AVOID)
        return s

    _, (fid, desc, _dt) = max(enumerate(hits), key=score)
    toks = set(nutrition._tokens(desc))
    first = nutrition._tokens(desc.split(",")[0])
    ok = q <= toks and (set(first) == q or _starts(desc, qseq) or (set(first) <= q and len(toks - q) <= len(q) + 3))
    return fid, desc, ok


_UNIT_ADJ = {"big", "heaping", "heaped", "generous", "good", "level", "scant", "rounded", "packed"}


def _unit_str(u) -> str:
    """The parser's unit text, cleaned: "cloves cloves" -> "cloves", "cloves-" -> "cloves", "big handful" -> "handful"."""
    if not u:
        return ""
    words = []
    for w in re.sub(r"[^A-Za-z.\s]", " ", str(u).replace("_", " ")).split():
        w = w.strip(".")
        if w and w.lower() not in _UNIT_ADJ and not (words and words[-1].lower() == w.lower()):
            words.append(w)
    return " ".join(words)


def _quantity(a) -> float | None:
    """Numeric quantity of a parsed amount, or None. The parser can return '' ("Pinch of salt") or
    garbage ('#1$2+' for "½+ tablespoon"), which used to crash the whole import."""
    try:
        return float(a.quantity)
    except (TypeError, ValueError):
        pass
    if str(a.quantity).strip() == "" and a.unit:
        return 1.0                                           # a bare "pinch"/"dash"
    m = re.match(r"\s*(\d+(?:\.\d+)?(?:/\d+)?)", str(getattr(a, "text", "")))
    try:
        return float(Fraction(m.group(1))) if m else None   # fall back to the original text: "1/2+ tablespoons"
    except (ValueError, ZeroDivisionError):
        return None


def _qty_candidates(parsed, line: str):
    """Yield (quantity, unit) options, mass units first (most precise)."""
    amounts = [a for a in parsed.amount if a.quantity is not None and not getattr(a, "MULTIPLIER", False)]
    mass = [a for a in amounts if nutrition.normalize_unit(_unit_str(a.unit)) in nutrition.MASS_G]
    for a in mass + [a for a in amounts if a not in mass]:
        q = _quantity(a)
        if q is not None:
            yield q, _unit_str(a.unit)


def _fmt(q: float, unit: str) -> str:
    return f"{q:g} {unit}".strip()


def _paren_weight_g(line: str):
    """Grams from the first weight in the line's parentheses: '(14 ounces)', '(1 ½ pounds or less)', '(15oz / 400g)'."""
    inner = " ".join(re.findall(r"\(([^()]*)\)", line))
    for k, v in _VULGAR.items():
        inner = inner.replace(k, v)
    m = _PAREN_WEIGHT.search(inner)
    if not m:
        return None
    amount = float(sum(Fraction(p) for p in m.group(1).split()))
    unit = nutrition.normalize_unit(m.group(2))
    return amount * nutrition.MASS_G[unit] if unit in nutrition.MASS_G else None


def convert(parsed, line: str, fdc, db=None, food: str = ""):
    """(qty string recipe.parse accepts, flag or None). Falls back to an assumed 1 g with a QTY flag."""
    size = parsed.size.text if parsed.size else ""
    if re.search(r"\bdried\b[^,]*\bchil", line.lower()) and not any(
            a.unit for a in parsed.amount):                      # "12 dried chilies": ~2 g each, not FDC's fresh 45 g
        for q, _u in _qty_candidates(parsed, line):
            return f"{q * 2:g} g", None
    if (m := _CONTAINER_WEIGHT.match(line)):
        unit_g = nutrition.MASS_G.get(nutrition.normalize_unit(m.group(3)))
        if unit_g:
            return f"{float(m.group(1) or 1) * float(m.group(2)) * unit_g:.0f} g", None
    for q, unit in _qty_candidates(parsed, line):
        low = unit.lower()
        if low in _SMALL:
            return f"{round(q * _SMALL[low], 2):g} g", None
        tries = [_fmt(q, unit)]
        if low.split(" ")[0] in _SIZE_WORDS and " " in low:      # "large clove" -> "clove"
            tries = [_fmt(q, low.split(" ", 1)[1]), _fmt(q, low.split(" ", 1)[0])] + tries
        if not unit:                               # "1/2 medium carrot": try the size word, then a bare count
            tries = ([_fmt(q, size)] if size else []) + tries
        for s in tries:
            try:
                recipe.parse_qty(s, fdc, db)
                return s, None
            except recipe.RecipeError:
                pass
        if not unit and (m := _PIECE_G.search(line.split("(", 1)[-1] if "(" in line else "")):
            return f"{q * float(m.group(1)):g} g", None       # "4 thigh fillets (about 150g each)"
        if (w := _paren_weight_g(line)) and (not unit or low in _CANLIKE):
            each = low in _CANLIKE or "each" in line.lower()  # "2 cans (15 ounces each)", "1 squash (1 1/2 pounds)"
            return f"{q * w if each else w:.0f} g", None
    for q, unit in _qty_candidates(parsed, line):
        if (low := unit.lower().split(" ")[0]) in _COUNT_G:
            return f"{q * _COUNT_G[low]:.3g} g", None
    for q, unit in _qty_candidates(parsed, line):            # bare count of a food FDC has no "each" for
        if not unit and (g := next((g for k, g in _FOOD_COUNT_G if k in (food or line).lower()), None)):
            return f"{q * g:.3g} g", None
    if fdc is not None:                          # FDC lacks a portion for this household volume: water density
        for q, unit in _qty_candidates(parsed, line):
            if (u := nutrition.normalize_unit(unit)) in nutrition.VOLUME_ML:
                return (f"{round(q * nutrition.VOLUME_ML[u], 1):g} g",
                        "CHECK volume converted at 1 g/ml (FDC has no portion for it): check")
    if fdc is None:                              # unmapped liquid: water density beats 1 g
        for q, unit in _qty_candidates(parsed, line):
            if (u := nutrition.normalize_unit(unit)) in nutrition.VOLUME_ML:
                return (f"{round(q * nutrition.VOLUME_ML[u], 1):g} g",      # never 1.18e+03: parse_qty rejects exponents
                        "QTY volume converted at 1 g/ml (no FDC food to weigh): check")
    if not parsed.amount and food in _TO_TASTE:
        return "0.5 g", None
    if not parsed.amount:
        return "1 g", "QTY no amount given in the recipe (salt, 'to taste'...): assumed 1 g"
    return "1 g", f"QTY could not convert {line!r} to grams: assumed 1 g, fix qty"


def _yields(s) -> int:
    try:
        m = re.search(r"\d+", s.yields() or "")
    except Exception:
        m = None
    return max(int(m.group()), 1) if m else 4


def build_recipe(html: str, url: str, db=None) -> tuple[dict, list[str]]:
    """Recipe mapping (as it will be written to YAML) and a list of review flags."""
    from ingredient_parser import parse_ingredient
    from recipe_scrapers import scrape_html
    s = scrape_html(html, org_url=url)
    flags: list[str] = []
    components: dict[str, list] = {}
    used: set[str] = set()
    omitted: list[str] = []
    for line in s.ingredients():
        p = parse_ingredient(strip_parens(line), discard_isolated_stop_words=True)
        raw = p.name[0].text if p.name else line
        food = clean_food(raw) or clean_food(line)
        cat = categorize(food)
        fdc, desc, ok = pick_fdc(food, cat, db)
        base, n = food, 2
        while food in used:
            food, n = f"{base} {n}", n + 1
        used.add(food)
        qty, qflag = convert(p, line, fdc, db, food)
        if qflag and qflag.startswith("QTY no amount") and food not in _TO_TASTE:
            omitted.append(line)                         # "rice, to serve", "parsley": no amount, so not in the batch
            continue
        item: dict = {"food": food}
        notes = []
        if fdc is None:
            item["per_100g"] = {"kcal": 0}
            notes.append("UNMAPPED no FDC match (nutrients count as 0): set fdc or per_100g")
        else:
            item["fdc"] = fdc
            if not ok:
                notes.append(f"CHECK weak FDC match -> {desc!r}")
        if qflag:
            notes.append(qflag)
        item["qty"] = qty
        if cat in ("protein", "veg", "carb"):
            item["scalable"] = True
        if notes:
            item["note"] = "; ".join(notes)
            flags += [f"{food}: {n}" for n in notes]
        components.setdefault(cat, []).append(item)
        item["_line"] = line
    for items in components.values():
        for it in items:
            line = it.pop("_line")
            if "note" in it:
                it["note"] += f" [source line: {line}]"
    if not components.get("protein"):
        # recipe.parse defaults sauce.scales_with to "protein" and rejects it when there is no protein
        # component (the crash "ground cumin.scales_with 'protein' but the recipe has no such component")
        for it in components.get("sauce", []):
            it["scales_with"] = None
        flags.append("recipe: no protein component detected (the solver expects one); recategorize by hand")
    steps = [{"id": f"s{i}", "do": re.sub(r"[{}]", "", t), "minutes": 0}
             for i, t in enumerate(s.instructions_list(), 1)]
    steps = weave_refs(components, steps)
    try:
        tags = [t.strip().lower() for t in (s.category() or "").split(",") if t.strip()]
    except Exception:
        tags = []
    data = {"draft": True, "name": s.title(), "servings_basis": _yields(s), "keeps_days": 4, "freezes": False,
            "components": components, "steps": steps, "tags": tags, "source": url}
    total = None
    try:
        total = s.total_time()
    except Exception:
        pass
    notes = ["DRAFT imported by `mealprep import`: review every flag below, set keeps_days/freezes,"
             " add step minutes/hands_on (page total time: %s min), then remove `draft: true`." % total]
    notes += [f"omitted (no amount on the page): {line}" for line in omitted]
    data["notes"] = "\n".join(notes + [f"- {f}" for f in flags])
    return data, flags


def write_draft(data: dict, out_dir: Path | None = None, db=None, force: bool = False, where: str = "draft"):
    """Validate `data` with recipe.parse, write <out_dir>/<slug>.yaml. Returns (path, Recipe)."""
    r = recipe.parse(data, db, where=where)         # raises RecipeError: nothing is written
    out_dir = Path(out_dir) if out_dir else paths.recipes_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{slugify(data['name'])}.yaml"
    if path.exists() and not force:
        raise FileExistsError(f"{path} exists (use --force to overwrite)")
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120))
    return path, r


def import_html(html: str, url: str, out_dir: Path | None = None, db=None, force: bool = False):
    """Build, validate with recipe.parse, write <out_dir>/<slug>.yaml. Returns (path, Recipe, flags)."""
    data, flags = build_recipe(html, url, db)
    path, r = write_draft(data, out_dir, db, force, where=url)
    return path, r, flags


def _cache_file(url: str) -> Path:
    import hashlib
    return paths.import_cache() / f"{slugify(urlparse(url).netloc + urlparse(url).path)[:80]}-{hashlib.sha1(url.encode()).hexdigest()[:8]}.html"


def fetch(url: str, use_cache: bool = True) -> str:
    """The page's HTML. Successful fetches are cached in ~/.config/mealprep/import_cache/ so re-runs
    (parser fixes, --adapt) don't hit the site again."""
    cf = _cache_file(url)
    if use_cache and cf.exists():
        return cf.read_text()
    import requests
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (mealprep importer)"}, timeout=30)
    resp.raise_for_status()
    paths.ensure(cf.parent)
    cf.write_text(resp.text)
    return resp.text


# ---------------------------------------------------------------- batch import

SOURCES_FILE = Path(__file__).parent / "data" / "import_sources.txt"
FETCH_DELAY = 1.0          # seconds between fetches


def read_url_list(path) -> list[str]:
    """URLs from a text file: one per line, blank lines and `#` comments ignored, duplicates dropped."""
    out: list[str] = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line and line not in out:
            out.append(line)
    return out


def weave_refs(components: dict, steps: list) -> list:
    """Page instructions never say {food}, but the planner/lint want every component referenced by a step so the
    cook-day page can show its grams. Wrap the first whole-word mention (full name, else last word, else first
    word) in `{food}`; components no step mentions are listed in a leading zero-minute "Gather" step."""
    steps = [dict(st) for st in steps]
    loose = []
    for cat_items in components.values():
        for it in cat_items:
            food = it["food"]
            words = re.sub(r"\s+\d+$", "", food).split()
            for needle in dict.fromkeys([" ".join(words), words[-1], words[0]] if words else []):
                pat = re.compile(rf"(?<![\w{{}}])({re.escape(needle)}s?)(?![\w}}])", re.I)
                for st in steps:
                    parts = re.split(r"(\{[^{}]*\})", st["do"])
                    hit = next((i for i, t in enumerate(parts) if not t.startswith("{") and pat.search(t)), None)
                    if hit is not None:
                        parts[hit] = pat.sub("{" + food + "}", parts[hit], count=1)
                        st["do"] = "".join(parts)
                        break
                else:
                    continue
                break
            else:
                loose.append(food)
    if loose:
        steps.insert(0, {"id": "s0", "do": "Gather: " + ", ".join("{%s}" % f for f in loose) + ".", "minutes": 0})
    return steps


def mark_tested(data: dict, kind: str = "tested"):
    """Mark a page-sourced recipe: `source_kind: tested` (as published) or `tested-adapted`. The lifecycle trial
    pick reads the key; the old stopgap `tested` tag is no longer written."""
    data["source_kind"] = kind
    data["tags"] = [t for t in (data.get("tags") or []) if t != "tested"]


def base_text(data: dict, db=None) -> str:
    """The parsed page recipe as plain text for the adapt prompt: ingredients with whole-batch grams, then steps."""
    r = recipe.parse(data, db, where="adapt base")
    lines = [f"Title: {r.name}", f"Servings in the source: {r.servings_basis}", "Ingredients:"]
    for c, g in zip(r.components, r.grams):
        lines.append(f"- {c.food} ({c.category}): {g:.0f} g" if g >= 10 else f"- {c.food} ({c.category}): {g:.1f} g")
    lines.append("Method:")
    lines += [f"{i}. {re.sub(r'[{}]', '', st.do)}" for i, st in enumerate(r.steps, 1) if st.do]
    return "\n".join(lines)


def import_batch(urls, cfg, *, recipes_dir: Path | None = None, staging: Path | None = None, db=None,
                 fetch_fn=None, delay: float = FETCH_DELAY, today=None, log_path: Path | None = None,
                 sleep=None, say=print, adapt: bool = False, draft_fn=None, model: str | None = None) -> list:
    """Import each URL, run it through generate.evaluate (the same filter as `generate`), file survivors in
    recipes/ as `status: candidate` and rejects in recipes/rejected/ with a REJECTED header. One fetch at a
    time, `delay` seconds apart. URLs already filed (generate log or a recipe with that `source`) are skipped;
    network failures are not logged, so they retry next run. Returns generate.Outcome objects.

    adapt=True: instead of filing the page recipe as published, hand the parsed recipe to the draft model as a
    base ("keep the dish, adjust protein/carb/veg and swaps to hit the targets"), then run the same filter on
    the adapted result; survivors get `source: <url>` and `source_kind: tested-adapted`. `draft_fn(brief,
    out_dir) -> Path` replaces the model call (tests). Adapt runs are logged under their own cell so a prior
    plain import of the same URL does not skip them."""
    import datetime as dt
    import tempfile
    import time
    from . import generate

    sleep = sleep or time.sleep
    fetch_fn = fetch_fn or fetch
    recipes_dir = recipes_dir or paths.recipes_dir()
    today = today or dt.date.today()
    staging = staging or Path(tempfile.mkdtemp(prefix="import-", dir=str(paths.ensure(paths.home() / "generate_staging"))))
    staging.mkdir(parents=True, exist_ok=True)
    library = recipe.load_all(db, recipes_dir, include_unplanned=True)
    done = {e.get("cell") for e in generate.read_log(log_path)}
    done |= {f"{'adapt' if adapt else 'import'}|{r.source}" for r in library
             if r.source and (r.source_kind == "tested-adapted") == adapt}
    results, first = [], True
    for url in urls:
        cell = f"{'adapt' if adapt else 'import'}|{url}"
        if cell in done or (adapt and any(r.source == url and r.status != "retired" and r.source_kind == "tested-adapted"
                                          for r in library)):
            say(f"skipped   {url} (already imported)")
            continue
        if not first:
            sleep(delay)
        first = False
        o = generate.Outcome(cell, generate.Brief(), "error")
        try:
            html = fetch_fn(url)
            data, _flags = build_recipe(html, url, db)
            if adapt:
                o.brief = generate.Brief(base=base_text(data, db), base_url=url)
                try:
                    staged = (draft_fn or _draft_adapted(model, db))(o.brief, staging)
                except recipe.RecipeError as e:         # model/CLI/quota failure or an invalid draft: retry next run
                    raise RuntimeError(f"draft failed: {e}") from None
            else:
                mark_tested(data)
                staged, _r = write_draft(data, staging, db, force=True, where=url)
            host = re.sub(r"^www\.|\.\w+$", "", urlparse(url).netloc)
            for suffix in ([slugify(host), "adapted"] if adapt else [slugify(host)]):
                if any((d / staged.name).exists() for d in (recipes_dir, recipes_dir / "rejected")):
                    staged = staged.rename(staged.with_name(f"{staged.stem}-{suffix}.yaml"))   # same title again
        except recipe.RecipeError as e:
            o.reasons = [f"does not parse: {e}"]
        except Exception as e:                      # network, scraper, parser: this URL only
            o.reasons = [f"import failed: {type(e).__name__}: {e}"]
            say(f"error     {url}: {o.reasons[0]}")
            results.append(o)
            if "quota exhausted" in str(e):
                break
            continue
        else:
            v = generate.evaluate(staged, library, cfg, db=db)
            o.metrics, o.reasons, o.name = v.metrics, v.reasons, v.metrics.get("name", "")
            if v.ok:
                o.outcome, dest, header = "candidate", recipes_dir, ""
            else:
                o.outcome, dest = "rejected", recipes_dir / "rejected"
                header = (f"# REJECTED {today.isoformat()} by mealprep import ({url}): " + "; ".join(v.reasons))
            try:
                o.path = generate._finalize(staged, o.outcome, o.brief, dest, header)
            except FileExistsError as e:
                o.outcome, o.reasons = "error", [*o.reasons, f"target exists: {e}"]
            if o.outcome == "candidate":
                library.append(recipe.load_file(o.path, db))
        if o.outcome != "error":
            generate.append_log({"ts": dt.datetime.now().isoformat(timespec="seconds"), "cell": cell,
                                 "source": "import", "outcome": o.outcome, "name": o.name,
                                 "path": str(o.path or ""), "reasons": o.reasons, "metrics": o.metrics}, log_path)
        results.append(o)
        say(f"{o.outcome:9} {url}: {o.name or '-'}" + (f"  [{'; '.join(o.reasons)}]" if o.reasons else ""))
    return results


def _draft_adapted(model, db):
    from . import draft
    return lambda brief, out_dir: draft.draft_from_brief(brief, out_dir, model=model, db=db)


def _cmd_batch(args):
    from . import config as config_mod
    try:
        urls = read_url_list(SOURCES_FILE if args.starter else args.from_file)
        res = import_batch(urls, config_mod.load_config(), delay=args.delay, adapt=args.adapt, model=args.model)
    except (recipe.RecipeError, config_mod.ConfigError, FileNotFoundError) as e:
        print(f"mealprep import: {e}", file=sys.stderr)
        return 1
    from collections import Counter
    n = Counter(o.outcome for o in res)
    print(f"{len(urls)} URL(s): {n['candidate']} candidate(s) kept, {n['rejected']} rejected, {n['error']} error(s)."
          " Candidates are not planned until promoted (status: library).")
    return 0


def _cmd_import(args):
    if args.adapt and not (args.from_file or args.starter):
        print("mealprep import: --adapt is a batch option (--from-file FILE or --starter)", file=sys.stderr)
        return 2
    if args.from_file or args.starter:
        return _cmd_batch(args)
    if not args.url:
        print("mealprep import: give a URL, --from-file FILE or --starter", file=sys.stderr)
        return 2
    try:
        html = Path(args.html).read_text() if args.html else fetch(args.url)
        path, r, flags = import_html(html, args.url, args.out, force=args.force)
    except (recipe.RecipeError, FileExistsError, FileNotFoundError) as e:
        print(f"mealprep import: {e}", file=sys.stderr)
        return 1
    print(f"wrote {path} (draft, {len(r.components)} components, {r.servings_basis} servings)")
    for f in flags:
        print(f"  FLAG {f}")
    print(f"review, then remove `draft: true`; check with: mealprep macros {path}")


def register(sub):
    p = sub.add_parser("import", help="import a recipe URL as a draft recipes/<slug>.yaml")
    p.add_argument("url", nargs="?")
    p.add_argument("--from-file", help="batch: file of URLs (one per line); each goes through the generate filter")
    p.add_argument("--starter", action="store_true", help="batch: the curated list in mealprep/data/import_sources.txt")
    p.add_argument("--adapt", action="store_true",
                   help="batch: have the draft model adapt each page recipe to the nutrition targets (one LLM call per URL), "
                        "then filter; survivors are source_kind: tested-adapted")
    p.add_argument("--model", help="--adapt: model id (default env MEALPREP_DRAFT_MODEL)")
    p.add_argument("--delay", type=float, default=FETCH_DELAY, help="seconds between batch fetches")
    p.add_argument("--html", help="use this saved HTML file instead of fetching the URL")
    p.add_argument("--out", help="output directory (default: the recipes library)")
    p.add_argument("--force", action="store_true", help="overwrite an existing file")
    p.set_defaults(func=_cmd_import)
