"""USDA FoodData Central (Foundation + SR Legacy) in a local sqlite file, plus unit -> gram.

    mealprep fdc-load            download (cached) + load ~/.config/mealprep/fdc.sqlite; safe to rerun
    mealprep fdc-search onion    fuzzy search, for mapping a recipe ingredient to an FDC id
    mealprep fdc-show 170000     per-100 g nutrients + portions

From Python (all take an optional `db=` sqlite path, default paths.fdc_db()):
    nutrients(fdc_id)                  -> Nutrients (per 100 g)
    nutrients_for(fdc_id, grams)       -> Nutrients scaled to `grams`
    search(query, limit=10)            -> [(fdc_id, description, data_type)]
    to_grams(fdc_id, qty, unit)        -> grams (raises UnitError when it can't tell)
"""
import csv
import difflib
import re
import shutil
import sqlite3
import sys
import unicodedata
import urllib.request
import zipfile
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

from . import paths

BASE = "https://fdc.nal.usda.gov/fdc-datasets/"
# Newest first: a release can be published with files missing (2026-10-29 Foundation lacked
# food.csv), so the loader tries each candidate until one has the tables it needs.
DATASETS = {
    "foundation": [f"FoodData_Central_foundation_food_csv_{d}.zip" for d in ("2026-10-29", "2026-04-30", "2025-12-18")],
    "sr_legacy": ["FoodData_Central_sr_legacy_food_csv_2018-04.zip"],
}
NEEDED = ("food.csv", "food_nutrient.csv", "food_portion.csv", "measure_unit.csv")
DATA_TYPES = ("foundation_food", "sr_legacy_food")

# nutrient ids; first one present wins
NUTRIENT_IDS = {
    "kcal": (1008, 2047, 2048),
    "protein_g": (1003,),
    "fat_g": (1004,),
    "carbs_g": (1005,),
    "fiber_g": (1079,),
    "sugar_g": (2000, 1063),
    "sat_fat_g": (1258,),
}


class UnitError(ValueError):
    pass


@dataclass(frozen=True)
class Nutrients:
    kcal: float = 0.0
    protein_g: float = 0.0
    fat_g: float = 0.0
    carbs_g: float = 0.0
    fiber_g: float = 0.0
    sugar_g: float = 0.0
    sat_fat_g: float = 0.0
    missing: tuple = ()  # nutrients FDC has no value for (counted as 0 above)

    def scaled(self, factor: float) -> "Nutrients":
        d = {f.name: getattr(self, f.name) * factor for f in fields(self) if f.name != "missing"}
        return Nutrients(**d, missing=self.missing)

    def __add__(self, o: "Nutrients") -> "Nutrients":
        d = {f.name: getattr(self, f.name) + getattr(o, f.name) for f in fields(self) if f.name != "missing"}
        return Nutrients(**d, missing=tuple(sorted(set(self.missing) | set(o.missing))))

    @property
    def net_carbs_g(self) -> float:
        return max(self.carbs_g - self.fiber_g, 0.0)


# ---------------------------------------------------------------- download + load

def _download(name: str, dest: Path) -> Path:
    out = dest / name
    if out.exists():
        return out
    dest.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    print(f"downloading {BASE + name}", file=sys.stderr)
    with urllib.request.urlopen(BASE + name, timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    tmp.rename(out)
    return out


def _extract(zip_path: Path) -> Path | None:
    """Extract next to the zip; return the dir holding the CSVs, or None if tables are missing."""
    out = zip_path.with_suffix("")
    if not out.exists():
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(out.parent)
    for d in [out, *out.glob("*")]:
        if d.is_dir() and all((d / n).exists() for n in NEEDED):
            return d
    return None


def download(dest: Path | None = None) -> list[Path]:
    """Fetch (cached) and unpack both datasets; return their CSV directories."""
    dest = dest or paths.fdc_downloads()
    dirs = []
    for kind, names in DATASETS.items():
        for name in names:
            d = _extract(_download(name, dest))
            if d:
                dirs.append(d)
                break
            print(f"{name} lacks required tables, trying an older release", file=sys.stderr)
        else:
            raise RuntimeError(f"no usable {kind} release among {names}")
    return dirs


SCHEMA = """
CREATE TABLE food(fdc_id INTEGER PRIMARY KEY, data_type TEXT, description TEXT);
CREATE TABLE nutrient(fdc_id INTEGER PRIMARY KEY, kcal REAL, protein_g REAL, fat_g REAL,
                      carbs_g REAL, fiber_g REAL, sugar_g REAL, sat_fat_g REAL);   -- per 100 g, NULL = no data
CREATE TABLE portion(fdc_id INTEGER, seq INTEGER, amount REAL, label TEXT, gram_weight REAL);
CREATE INDEX portion_fdc ON portion(fdc_id);
"""


def _rows(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        yield from csv.DictReader(f)


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _portion_label(row, units):
    unit = units.get(row["measure_unit_id"], "")
    if unit in ("", "undetermined"):
        unit = ""
    mod = (row.get("modifier") or "").strip()
    if mod.isdigit():  # Foundation uses numeric modifier codes
        mod = ""
    desc = (row.get("portion_description") or "").strip()
    return ", ".join(p for p in (unit, desc, mod) if p).lower()


def load(csv_dirs, db: Path | None = None) -> dict:
    """(Re)build the sqlite file from FDC CSV directories. Idempotent: always a full rebuild,
    written to a temp file and swapped in, so a failure leaves the old DB alone."""
    db = db or paths.fdc_db()
    paths.ensure(db)
    tmp = db.with_suffix(".sqlite.part")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    id_to_col = {i: c for c, ids in NUTRIENT_IDS.items() for i in ids}
    for d in map(Path, csv_dirs):
        foods = {}
        for r in _rows(d / "food.csv"):
            if r["data_type"] in DATA_TYPES:
                foods[int(r["fdc_id"])] = (r["data_type"], r["description"])
        con.executemany("INSERT OR REPLACE INTO food VALUES (?,?,?)", [(k, *v) for k, v in foods.items()])
        vals: dict[int, dict] = {}
        for r in _rows(d / "food_nutrient.csv"):
            fid, nid = int(r["fdc_id"]), int(r["nutrient_id"])
            if fid in foods and nid in id_to_col:
                vals.setdefault(fid, {})[nid] = _num(r["amount"])
        cols = list(NUTRIENT_IDS)
        for fid in foods:
            v = vals.get(fid, {})
            row = []
            for c in cols:
                row.append(next((v[i] for i in NUTRIENT_IDS[c] if v.get(i) is not None), None))
            con.execute(f"INSERT OR REPLACE INTO nutrient VALUES (?,{','.join('?' * len(cols))})", (fid, *row))
        units = {r["id"]: r["name"] for r in _rows(d / "measure_unit.csv")}
        ports = []
        for r in _rows(d / "food_portion.csv"):
            if not r["fdc_id"]:
                continue
            fid, g, amt = int(r["fdc_id"]), _num(r["gram_weight"]), _num(r["amount"]) or 1.0
            if fid in foods and g:
                ports.append((fid, int(_num(r["seq_num"]) or 0), amt, _portion_label(r, units), g))
        con.executemany("INSERT INTO portion VALUES (?,?,?,?,?)", ports)
    con.commit()
    stats = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("food", "nutrient", "portion")}
    con.close()
    tmp.replace(db)
    return stats


# ---------------------------------------------------------------- lookup

def connect(db: Path | None = None) -> sqlite3.Connection:
    db = Path(db) if db else paths.fdc_db()
    if not db.exists():
        raise FileNotFoundError(f"{db} not found; run: mealprep fdc-load")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def description(fdc_id: int, db=None) -> str:
    row = connect(db).execute("SELECT description FROM food WHERE fdc_id=?", (fdc_id,)).fetchone()
    if not row:
        raise KeyError(f"unknown FDC id {fdc_id}")
    return row[0]


def nutrients(fdc_id: int, db=None) -> Nutrients:
    """Nutrients per 100 g."""
    row = connect(db).execute("SELECT * FROM nutrient WHERE fdc_id=?", (fdc_id,)).fetchone()
    if not row:
        raise KeyError(f"unknown FDC id {fdc_id}")
    vals = {c: row[c] for c in NUTRIENT_IDS}
    return Nutrients(**{c: (v or 0.0) for c, v in vals.items()}, missing=tuple(c for c, v in vals.items() if v is None))


def nutrients_for(fdc_id: int, grams: float, db=None) -> Nutrients:
    return nutrients(fdc_id, db).scaled(grams / 100.0)


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(s: str) -> list[str]:
    return [t.rstrip("s") if len(t) > 3 else t for t in _TOKEN.findall(s.lower())]


def search(query: str, limit: int = 10, db=None) -> list[tuple[int, str, str]]:
    """Fuzzy match a free-text ingredient to FDC foods. Ranked by the share of query words found,
    then string similarity, then shorter (more generic) descriptions. Mapping is a one-time,
    human-checked step; the chosen id is stored in the recipe file."""
    q = _tokens(query)
    if not q:
        return []
    scored = []
    for fid, desc, dt in connect(db).execute("SELECT fdc_id, description, data_type FROM food"):
        dt_tokens = set(_tokens(desc))
        hit = sum(t in dt_tokens for t in q) / len(q)
        if hit == 0:
            continue
        first = 1.0 if _tokens(desc)[:1] == q[:1] else 0.0
        sim = difflib.SequenceMatcher(None, query.lower(), desc.lower()).ratio()
        scored.append((-(hit + 0.3 * first), -sim, len(desc), fid, desc, dt))
    scored.sort()
    return [(fid, desc, dt) for *_, fid, desc, dt in scored[:limit]]


# ---------------------------------------------------------------- curated aliases

_ALIAS_NOISE_WORDS = ("fresh", "large", "small", "medium", "raw", "finely", "thinly", "sliced", "chopped",
                      "minced", "grated", "shredded", "optional", "ripe", "whole", "boneless", "skinless", "peeled", "drained", "rinsed")


ALIAS_NOISE = {t for w in _ALIAS_NOISE_WORDS for t in _tokens(w)}     # same stemming as the names


def alias_key(name: str) -> frozenset:
    """Order-, plural-, accent- and filler-insensitive key: 'Fresh Jalapeños, chopped' == 'jalapeno'."""
    folded = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    toks = [t[:-1] if t.endswith("oe") and len(t) > 4 else t for t in _tokens(folded)]   # tomatoes -> tomato
    return frozenset(t for t in toks if t not in ALIAS_NOISE)


def load_aliases() -> dict:
    """{alias_key: FDC description} from data/fdc_aliases.yaml, then ~/.config/mealprep/fdc_aliases.yaml (wins)."""
    merged: dict = {}
    for p in (Path(__file__).parent / "data" / "fdc_aliases.yaml", paths.fdc_aliases_yaml()):
        if p.exists():
            for name, desc in (yaml.safe_load(p.read_text()) or {}).items():
                merged[alias_key(str(name))] = str(desc)
    return merged


def alias_fdc(name: str, db=None, aliases=None):
    """(fdc_id, description) of the curated alias for an ingredient name, or None (also None when the
    alias's FDC description is not in the loaded DB). Among equal descriptions prefer SR Legacy, then
    the entry with a portion table."""
    desc = (load_aliases() if aliases is None else aliases).get(alias_key(name))
    if not desc:
        return None
    row = connect(db).execute(
        "SELECT f.fdc_id FROM food f WHERE f.description=? ORDER BY (f.data_type='sr_legacy_food') DESC, "
        "(SELECT COUNT(*) FROM portion p WHERE p.fdc_id=f.fdc_id) DESC, f.fdc_id LIMIT 1", (desc,)).fetchone()
    return (row[0], desc) if row else None


def portion_counts(fdc_ids, db=None) -> dict:
    """{fdc_id: number of portion rows} (0 = no unit conversion possible beyond grams)."""
    ids = list(fdc_ids)
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    got = dict(connect(db).execute(f"SELECT fdc_id, COUNT(*) FROM portion WHERE fdc_id IN ({q}) GROUP BY fdc_id", ids))
    return {i: got.get(i, 0) for i in ids}


# ---------------------------------------------------------------- unit -> grams

MASS_G = {"g": 1.0, "gram": 1.0, "kg": 1000.0, "oz": 28.3495, "ounce": 28.3495, "lb": 453.592, "pound": 453.592}
VOLUME_ML = {"ml": 1.0, "l": 1000.0, "liter": 1000.0, "tsp": 4.92892, "teaspoon": 4.92892, "tbsp": 14.7868,
             "tablespoon": 14.7868, "floz": 29.5735, "cup": 236.588, "pint": 473.176, "quart": 946.353,
             "gallon": 3785.41}
ALIASES = {"c": "cup", "t": "tsp", "tb": "tbsp", "tbs": "tbsp", "tbl": "tbsp", "ozs": "oz", "lbs": "lb",
           "grams": "g", "gr": "g", "milliliter": "ml", "millilitre": "ml", "litre": "l", "liters": "l",
           "fl oz": "floz", "fl. oz": "floz", "fluid ounce": "floz", "pints": "pint", "quarts": "quart"}


def normalize_unit(unit: str) -> str:
    u = unit.lower().strip().rstrip(".")
    u = ALIASES.get(u, u)
    if u.endswith("s") and u not in ("tbs", "ozs", "lbs") and u[:-1] in {*MASS_G, *VOLUME_ML, *ALIASES}:
        u = u[:-1]
    return ALIASES.get(u, u)


def _load_overrides() -> dict:
    merged: dict = {}
    for p in (Path(__file__).parent / "data" / "unit_overrides.yaml", paths.unit_overrides_yaml()):
        if p.exists():
            for k, v in (yaml.safe_load(p.read_text()) or {}).items():
                merged.setdefault(k, {}).update(v)
    return merged


def _override(fdc_id: int, desc: str, unit: str, overrides=None):
    overrides = _load_overrides() if overrides is None else overrides
    for key, units in overrides.items():
        match = (key == fdc_id) if isinstance(key, int) else str(key).lower() in desc.lower()
        if match:
            for name, g in units.items():
                n = normalize_unit(str(name))
                if n == unit or str(name).lower() == unit or (unit.endswith("s") and n == unit[:-1]):   # "cans" -> can
                    return float(g)
    return None


def _portion_grams(con, fdc_id: int, unit: str):
    """Grams per 1 `unit` from the portion table: label == unit, else label starting with it
    ("cup, chopped"), taking FDC's first listed (seq) match."""
    rows = con.execute("SELECT amount, label, gram_weight FROM portion WHERE fdc_id=? ORDER BY seq", (fdc_id,)).fetchall()
    singular = unit[:-1] if unit.endswith("s") and len(unit) > 3 else unit        # "tortillas" -> "tortilla"
    for pred in (lambda l: l in (unit, singular), lambda l: re.match(rf"(?:{re.escape(unit)}|{re.escape(singular)})\b", l)):
        for amount, label, g in rows:
            if pred(label) or (unit == "floz" and pred(label.replace("fl oz", "floz"))):
                return g / (amount or 1.0)
    return None


COUNT_UNITS = {"each", "whole", "piece", "item", "fruit", "head", "bunch", "small", "medium", "large"}
_NOT_A_COUNT = re.compile(r"^(cup|tbsp|tablespoon|tsp|teaspoon|oz|fl|slice|nlea|lb|g\b|ml|pint|quart|serving|stick|bulb)", re.I)


def _count_grams(con, fdc_id: int, unit: str):
    """Grams for one 'each' of a food ("1 lime", "2 shallots", "an apple"): the portion labelled like
    a size ("medium"), else the first FDC portion that is a whole item (not a volume, slice or serving)."""
    rows = con.execute("SELECT amount, label, gram_weight FROM portion WHERE fdc_id=? ORDER BY seq", (fdc_id,)).fetchall()
    items = [(a or 1.0, l, g) for a, l, g in rows if not _NOT_A_COUNT.match(l)]
    for a, l, g in items:
        if l.startswith("medium"):
            return g / a
    return items[0][2] / items[0][0] if items else None


def to_grams(fdc_id: int, qty: float, unit: str, db=None, overrides=None) -> float:
    """Convert `qty unit` of a food to grams. Order: mass units; override file; FDC portion table
    for that unit; any other FDC volume portion scaled by volume ("1 cup" known -> tbsp). A bare
    count ("2 eggs") uses unit "" / "each" / "whole"."""
    unit = normalize_unit(unit or "each")
    if unit in MASS_G:
        return qty * MASS_G[unit]
    con = connect(db)
    row = con.execute("SELECT description FROM food WHERE fdc_id=?", (fdc_id,)).fetchone()
    if not row:
        raise KeyError(f"unknown FDC id {fdc_id}")
    g = _override(fdc_id, row[0], unit, overrides)
    if g is None:
        g = _portion_grams(con, fdc_id, unit)
    if g is not None:
        return qty * g
    if g is None and unit in COUNT_UNITS:
        g = _count_grams(con, fdc_id, unit)
        if g is not None:
            return qty * g
    if unit in VOLUME_ML:
        for other, ml in VOLUME_ML.items():
            if other != unit and (og := _portion_grams(con, fdc_id, other)) is not None:
                return qty * VOLUME_ML[unit] / ml * og
    raise UnitError(f"no gram weight for '{unit}' of FDC {fdc_id} ({row[0]}); add it to {paths.unit_overrides_yaml()}")


# ---------------------------------------------------------------- CLI

def _cmd_load(args):
    dirs = [Path(d) for d in args.csv_dir] or download()
    print(load(dirs), "->", paths.fdc_db())


def _cmd_search(args):
    for fid, desc, dt in search(" ".join(args.query), args.n):
        print(f"{fid}\t{dt}\t{desc}")


def _cmd_show(args):
    print(description(args.fdc_id))
    n = nutrients(args.fdc_id)
    for f in fields(n):
        if f.name != "missing":
            print(f"  {f.name:10} {getattr(n, f.name):8.2f} per 100 g")
    if n.missing:
        print("  no data:", ", ".join(n.missing))
    for amt, label, g in connect().execute("SELECT amount, label, gram_weight FROM portion WHERE fdc_id=? ORDER BY seq", (args.fdc_id,)):
        print(f"  portion: {amt:g} {label or '(unit)'} = {g:g} g")


def register(sub):
    p = sub.add_parser("fdc-load", help="download USDA FDC (Foundation + SR Legacy) and load fdc.sqlite")
    p.add_argument("csv_dir", nargs="*", help="already-unpacked FDC CSV dirs (skips the download)")
    p.set_defaults(func=_cmd_load)
    p = sub.add_parser("fdc-search", help="fuzzy-search FDC foods by name")
    p.add_argument("query", nargs="+")
    p.add_argument("-n", type=int, default=10)
    p.set_defaults(func=_cmd_search)
    p = sub.add_parser("fdc-show", help="nutrients and portions of one FDC id")
    p.add_argument("fdc_id", type=int)
    p.set_defaults(func=_cmd_show)
