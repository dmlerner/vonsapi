"""Recipe library: load/validate recipes/*.yaml and compute per-serving macros.

    mealprep macros <recipe>        per-serving kcal/protein/net carbs/fiber/sat fat/veg/added sugar

For the solver:
    r = recipe.load("korean-beef-bowls")              # or load_all()
    r.names, r.grams                                  # component order + recipe amounts (g, whole batch)
    r.per_gram()                                      # (n_components, len(COLUMNS)) numpy, per gram of each component
    serving_vector(r.per_gram(), grams, servings)     # -> (len(COLUMNS),) per serving; grams may be (k, n) for k candidates
    per_serving(r, grams=None, servings=None)         # -> Serving (named, with net carbs), grams: dict name->g or sequence

COLUMNS are kcal, protein_g, fat_g, carbs_g, fiber_g, sugar_g, sat_fat_g, veg_g, added_sugar_g.
Net carbs are max(carbs - fiber, 0) of the *total*, so they are computed after the linear sum
(`Serving.net_carbs_g`); added sugar = total sugar of `sauce` components (zero for whole foods, see
design.md); veg_g = raw grams of `veg` components. Amounts in the YAML (`qty`) are for the whole batch of
`servings_basis` servings. `packaged: true` marks whole-pack items (default: category protein).
"""
import re
import shutil
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np
import yaml

from . import nutrition, paths, techniques
from .config import canonical_equipment

CATEGORIES = ("protein", "veg", "carb", "sauce", "other")
NUTRIENT_COLS = ("kcal", "protein_g", "fat_g", "carbs_g", "fiber_g", "sugar_g", "sat_fat_g")
COLUMNS = NUTRIENT_COLS + ("veg_g", "added_sugar_g")
STEP_KEYS = {"id", "do", "minutes", "hands_on", "after", "uses", "technique", "release", "phase"}
RELEASES = ("natural", "quick")   # Instant Pot pressure release; minutes are time at pressure only
COMPONENT_KEYS = {"food", "fdc", "qty", "scalable", "optional", "min_g_per_serving", "scales_with",
                  "packaged", "per_100g", "note", "flex"}
RECIPE_KEYS = {"draft", "name", "servings_basis", "keeps_days", "freezes", "components", "steps", "tags", "source", "notes", "techniques", "status", "source_kind"}
STATUSES = ("candidate", "trial", "library", "retired")   # absent = library; only "library" is planned


class RecipeError(ValueError):
    pass


@dataclass(frozen=True)
class Component:
    food: str
    category: str
    grams: float                      # whole batch, converted from qty
    fdc: int | None = None
    qty: str = ""
    scalable: bool = False
    optional: bool = False
    min_g_per_serving: float = 0.0
    scales_with: str | None = None    # a category or a component food name; sauce defaults to "protein"
    packaged: bool = False            # bought as whole packs (meat/poultry/tofu/canned beans)
    flex: float | None = None         # +- fraction of the recipe amount (relative to batch scale) the solver may move
                                      # this component; None = solver default (solve.DEFAULT_FLEX)
    nutrients_100g: nutrition.Nutrients = field(default_factory=nutrition.Nutrients)

    def row(self) -> list[float]:
        """Per-gram vector in COLUMNS order."""
        n = self.nutrients_100g
        v = [getattr(n, c) / 100.0 for c in NUTRIENT_COLS]
        return v + [1.0 if self.category == "veg" else 0.0, n.sugar_g / 100.0 if self.category == "sauce" else 0.0]


@dataclass(frozen=True)
class Step:
    id: str
    do: str
    minutes: float = 0.0
    hands_on: float = 0.0
    after: tuple = ()
    uses: dict = field(default_factory=dict)
    technique: str = ""               # id in mealprep/techniques/*.yaml ("" = none)
    release: str = ""                # Instant Pot: "natural" or "quick" pressure release after `minutes` ("" = none)
    phase: str = ""                  # printout heading this step sits under ("Prep", "Cook", ...; "" = none)


@dataclass(frozen=True)
class Recipe:
    name: str
    servings_basis: int
    components: tuple
    steps: tuple = ()
    keeps_days: int = 4
    freezes: bool = False
    tags: tuple = ()
    source: str = ""
    techniques: tuple = ()            # technique ids this recipe exercises (step techniques are included)
    source_kind: str = ""             # "" (invented) | tested (a page recipe as published) | tested-adapted (adapted to targets)
    status: str = "library"           # candidate | trial | library | retired; only library recipes are planned/picked

    @property
    def planned(self) -> bool:
        return self.status == "library"

    @property
    def names(self) -> list[str]:
        return [c.food for c in self.components]

    @property
    def grams(self) -> np.ndarray:
        return np.array([c.grams for c in self.components])

    def per_gram(self) -> np.ndarray:
        return np.array([c.row() for c in self.components])

    def component(self, food: str) -> Component:
        return next(c for c in self.components if c.food == food)


@dataclass(frozen=True)
class Serving:
    kcal: float
    protein_g: float
    fat_g: float
    carbs_g: float
    fiber_g: float
    sugar_g: float
    sat_fat_g: float
    veg_g: float
    added_sugar_g: float

    @property
    def net_carbs_g(self) -> float:
        return max(self.carbs_g - self.fiber_g, 0.0)


def serving_vector(per_gram: np.ndarray, grams, servings: float) -> np.ndarray:
    """Per-serving COLUMNS vector(s). grams: (n,) or (k, n) batch totals per component."""
    return np.asarray(grams, dtype=float) @ per_gram / servings


def net_carbs(vec: np.ndarray):
    """Net carbs from a serving vector (or (k, 9) array)."""
    v = np.asarray(vec)
    return np.maximum(v[..., COLUMNS.index("carbs_g")] - v[..., COLUMNS.index("fiber_g")], 0.0)


def per_serving(recipe: Recipe, grams=None, servings: float | None = None) -> Serving:
    """Macros per serving. `grams`: dict food->g, or a sequence in component order (default: the
    recipe's own amounts); `servings` default servings_basis."""
    if grams is None:
        g = recipe.grams
    elif isinstance(grams, dict):
        unknown = set(grams) - set(recipe.names)
        if unknown:
            raise KeyError(f"unknown components: {sorted(unknown)}")
        g = np.array([grams.get(c.food, c.grams) for c in recipe.components])
    else:
        g = np.asarray(grams, dtype=float)
        if g.shape != (len(recipe.components),):
            raise ValueError(f"expected {len(recipe.components)} amounts, got {g.shape}")
    v = serving_vector(recipe.per_gram(), g, servings or recipe.servings_basis)
    return Serving(*map(float, v))


# ---------------------------------------------------------------- parsing + validation

_QTY = re.compile(r"^\s*(\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*([A-Za-z. ]*?)\s*$")


def parse_qty(qty, fdc_id: int | None, db=None) -> float:
    """Grams for a qty: a number is grams; a string is '2 lb', '3/4 cup', '1 1/2 tbsp', '4 clove', '2'."""
    if isinstance(qty, (int, float)) and not isinstance(qty, bool):
        return float(qty)
    m = _QTY.match(str(qty))
    if not m:
        raise RecipeError(f"cannot parse qty {qty!r}")
    amount = float(sum(Fraction(p) for p in m.group(1).split()))
    unit = m.group(2).strip()
    if fdc_id is None:
        if normalized := nutrition.normalize_unit(unit or "each"):
            if normalized in nutrition.MASS_G:
                return amount * nutrition.MASS_G[normalized]
        raise RecipeError(f"qty {qty!r} needs an fdc id (or a mass unit)")
    try:
        return nutrition.to_grams(fdc_id, amount, unit or "each", db=db)
    except nutrition.UnitError as e:
        raise RecipeError(str(e)) from None


def _check_keys(d: dict, allowed: set, where: str):
    extra = set(d) - allowed
    if extra:
        raise RecipeError(f"{where}: unknown keys {sorted(extra)}")


def _parse_component(category: str, d: dict, where: str, db) -> Component:
    if not isinstance(d, dict) or "food" not in d or "qty" not in d:
        raise RecipeError(f"{where}: needs food and qty")
    _check_keys(d, COMPONENT_KEYS, where)
    fdc = d.get("fdc")
    if fdc is None and "per_100g" not in d:
        raise RecipeError(f"{where} ({d['food']}): needs an fdc id or per_100g nutrients")
    try:
        if "per_100g" in d:
            bad = set(d["per_100g"]) - set(NUTRIENT_COLS)
            if bad:
                raise RecipeError(f"{where}: per_100g has unknown nutrients {sorted(bad)}")
            n = nutrition.Nutrients(**{k: float(v) for k, v in d["per_100g"].items()})
        else:
            n = nutrition.nutrients(fdc, db)
    except KeyError as e:
        raise RecipeError(f"{where} ({d['food']}): {e.args[0]}") from None
    grams = parse_qty(d["qty"], fdc, db)
    if grams <= 0:
        raise RecipeError(f"{where} ({d['food']}): qty must be positive")
    packaged = bool(d.get("packaged", category == "protein"))
    flex = d.get("flex")
    if flex is not None:
        if isinstance(flex, bool) or not isinstance(flex, (int, float)) or not 0 <= flex <= 3:
            raise RecipeError(f"{where} ({d['food']}): flex must be a number from 0 to 3 (0.5 = +-50%)")
        flex = float(flex)
    scales = d.get("scales_with", "protein" if category == "sauce" else None)
    return Component(food=str(d["food"]), category=category, grams=grams, fdc=fdc, qty=str(d["qty"]),
                     scalable=bool(d.get("scalable", False)), optional=bool(d.get("optional", False)),
                     min_g_per_serving=float(d.get("min_g_per_serving", 0)), scales_with=scales,
                     packaged=packaged, flex=flex, nutrients_100g=n)


def _parse_steps(raw, food_names: set, where: str) -> tuple:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecipeError(f"{where}: steps must be a list")
    ids = [s.get("id") if isinstance(s, dict) else None for s in raw]
    if None in ids or len(set(ids)) != len(ids):
        raise RecipeError(f"{where}: every step needs a unique id (got {ids})")
    steps = []
    for s in raw:
        w = f"{where} step {s['id']!r}"
        _check_keys(s, STEP_KEYS, w)
        if not isinstance(s.get("do"), str) or not s["do"].strip():
            raise RecipeError(f"{w}: needs 'do' text")
        after = s.get("after") or []
        if isinstance(after, str) or not isinstance(after, list):
            raise RecipeError(f"{w}: after must be a list of step ids")
        missing = [a for a in after if a not in ids]
        if missing or s["id"] in after:
            raise RecipeError(f"{w}: after refers to unknown/own steps {missing or [s['id']]}")
        minutes, hands = float(s.get("minutes", 0)), float(s.get("hands_on", 0))
        if minutes < 0 or hands < 0 or hands > minutes:
            raise RecipeError(f"{w}: need 0 <= hands_on <= minutes (got {hands} of {minutes})")
        uses = s.get("uses") or {}
        if not isinstance(uses, dict):
            raise RecipeError(f"{w}: uses must be a mapping like {{oven: 425}}")
        for ph in re.findall(r"\{([^{}]*)\}", s["do"]):
            if ph not in food_names:
                raise RecipeError(f"{w}: {{{ph}}} is not a component (have {sorted(food_names)})")
        release = s.get("release") or ""
        if release:
            if release not in RELEASES:
                raise RecipeError(f"{w}: release must be one of {RELEASES} (got {release!r})")
            if canonical_equipment("instant_pot") not in {canonical_equipment(k) for k in uses}:
                raise RecipeError(f"{w}: release applies only to a step that uses instant_pot")
        tech = s.get("technique") or ""
        if tech:
            try:
                techniques.ensure_known([tech], w)
            except techniques.TechniqueError as e:
                raise RecipeError(str(e)) from None
        phase = s.get("phase") or ""
        if not isinstance(phase, str):
            raise RecipeError(f"{w}: phase must be a short heading like 'Prep'")
        steps.append(Step(s["id"], s["do"], minutes, hands, tuple(after), dict(uses), tech, release, phase.strip()))
    # cycle check (Kahn)
    deps = {s.id: set(s.after) for s in steps}
    while deps:
        ready = [k for k, v in deps.items() if not v]
        if not ready:
            raise RecipeError(f"{where}: steps have a cycle among {sorted(deps)}")
        for k in ready:
            del deps[k]
        for v in deps.values():
            v.difference_update(ready)
    return tuple(steps)


def parse(data: dict, db=None, where: str = "recipe") -> Recipe:
    """Validate a loaded YAML mapping and build a Recipe. Raises RecipeError with a message that names the problem."""
    if not isinstance(data, dict):
        raise RecipeError(f"{where}: top level must be a mapping")
    _check_keys(data, RECIPE_KEYS, where)
    for k in ("name", "servings_basis", "components"):
        if k not in data:
            raise RecipeError(f"{where}: missing {k}")
    if not isinstance(data["servings_basis"], int) or data["servings_basis"] < 1:
        raise RecipeError(f"{where}: servings_basis must be a positive integer")
    keeps = data.get("keeps_days", 4)
    if not isinstance(keeps, int) or not 1 <= keeps <= 4:
        raise RecipeError(f"{where}: keeps_days must be 1..4 (food-safety limit)")
    status = data.get("status", "library")
    if status not in STATUSES:
        raise RecipeError(f"{where}: status must be one of {STATUSES}, got {status!r}")
    comps_raw = data["components"]
    if not isinstance(comps_raw, dict):
        raise RecipeError(f"{where}: components must be a mapping of category -> list")
    comps = []
    for cat, items in comps_raw.items():
        if cat not in CATEGORIES:
            raise RecipeError(f"{where}: unknown component category {cat!r} (use {CATEGORIES})")
        for i, d in enumerate(items or []):
            comps.append(_parse_component(cat, d, f"{where} components.{cat}[{i}]", db))
    names = [c.food for c in comps]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise RecipeError(f"{where}: duplicate component names {sorted(dup)}")
    if not comps:
        raise RecipeError(f"{where}: no components")
    for c in comps:
        if c.scales_with and c.scales_with not in CATEGORIES and c.scales_with not in names:
            raise RecipeError(f"{where}: {c.food}.scales_with {c.scales_with!r} is neither a category nor a component")
        if c.scales_with in (c.food, c.category):
            raise RecipeError(f"{where}: {c.food} cannot scale with itself")
        if c.scales_with in CATEGORIES and not any(o.category == c.scales_with for o in comps):
            raise RecipeError(f"{where}: {c.food}.scales_with {c.scales_with!r} but the recipe has no such component")
    steps = _parse_steps(data.get("steps"), set(names), where)
    listed = data.get("techniques") or []
    if not isinstance(listed, list):
        raise RecipeError(f"{where}: techniques must be a list of technique ids")
    try:
        techniques.ensure_known(listed, where)
    except techniques.TechniqueError as e:
        raise RecipeError(str(e)) from None
    all_techs = tuple(dict.fromkeys([*listed, *(s.technique for s in steps if s.technique)]))
    return Recipe(name=str(data["name"]), servings_basis=data["servings_basis"], components=tuple(comps), steps=steps,
                  keeps_days=keeps, freezes=bool(data.get("freezes", False)), tags=tuple(data.get("tags") or ()),
                  source=str(data.get("source") or ""), source_kind=str(data.get("source_kind") or ""),
                  techniques=all_techs, status=status)


def load_file(path, db=None) -> Recipe:
    path = Path(path)
    return parse(yaml.safe_load(path.read_text()), db, where=path.name)


def load(name_or_path: str, db=None, directory: Path | None = None) -> Recipe:
    """By file path, file stem ('korean-beef-bowls') or recipe name."""
    p = Path(name_or_path)
    if p.suffix in (".yaml", ".yml") and p.exists():
        return load_file(p, db)
    directory = directory or paths.recipes_dir()
    for f in sorted(directory.glob("*.y*ml")):
        if f.stem == name_or_path or f.stem == name_or_path.lower().replace(" ", "-"):
            return load_file(f, db)
    for f in sorted(directory.glob("*.y*ml")):
        r = load_file(f, db)
        if r.name.lower() == name_or_path.lower():
            return r
    raise FileNotFoundError(f"no recipe {name_or_path!r} in {directory}")


def load_all(db=None, directory: Path | None = None, *, include_unplanned: bool = False) -> list[Recipe]:
    """The planable library. candidate/trial/retired recipes are left out unless `include_unplanned`
    (the candidate filter and lint need the whole set). recipes/rejected/ is never read."""
    directory = directory or paths.recipes_dir()
    out = [load_file(f, db) for f in sorted(directory.glob("*.y*ml"))]
    return out if include_unplanned else [r for r in out if r.planned]


def archive_dir(directory: Path | None = None) -> Path:
    """recipes/archive/: where retired recipes go (never deleted)."""
    return (directory or paths.recipes_dir()) / "archive"


def file_for(name: str, directory: Path | None = None) -> Path:
    """The top-level yaml of the recipe called `name` (or with that file stem); FileNotFoundError if none."""
    directory = directory or paths.recipes_dir()
    slug = name.lower().replace(" ", "-")
    for f in sorted(directory.glob("*.y*ml")):
        if f.stem in (name, slug):
            return f
    for f in sorted(directory.glob("*.y*ml")):
        try:
            if str((yaml.safe_load(f.read_text()) or {}).get("name", "")).lower() == name.lower():
                return f
        except yaml.YAMLError:
            continue
    raise FileNotFoundError(f"no recipe {name!r} in {directory}")


def set_status(name: str, status: str, directory: Path | None = None) -> Path:
    """Rewrite the `status:` line of a recipe file (other text and comments untouched). `retired` also moves
    the file into recipes/archive/ (a name clash gets a numeric suffix); nothing is ever deleted.
    Returns the file's new path."""
    if status not in STATUSES:
        raise RecipeError(f"status must be one of {STATUSES}, got {status!r}")
    path = file_for(name, directory)
    text = path.read_text()
    line = f"status: {status}"
    if re.search(r"^status:.*$", text, re.M):
        text = re.sub(r"^status:.*$", line, text, count=1, flags=re.M)
    elif re.search(r"^name:.*$", text, re.M):
        text = re.sub(r"^(name:.*)$", lambda m: m.group(1) + "\n" + line, text, count=1, flags=re.M)
    else:
        text = line + "\n" + text
    path.write_text(text)
    if status != "retired":
        return path
    dest_dir = archive_dir(directory or path.parent)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest, i = dest_dir / path.name, 1
    while dest.exists():
        i += 1
        dest = dest_dir / f"{path.stem}-{i}{path.suffix}"
    shutil.move(str(path), str(dest))
    return dest


# ---------------------------------------------------------------- CLI

def format_macros(r: Recipe) -> str:
    s = per_serving(r)
    lines = [f"{r.name}  ({r.servings_basis} servings)",
             f"  kcal {s.kcal:.0f}   protein {s.protein_g:.1f} g   fat {s.fat_g:.1f} g",
             f"  net carbs {s.net_carbs_g:.1f} g (carbs {s.carbs_g:.1f} - fiber {s.fiber_g:.1f})   sugar {s.sugar_g:.1f} g",
             f"  added sugar (sauce sugars) {s.added_sugar_g:.1f} g   sat fat {s.sat_fat_g:.1f} g   veg {s.veg_g:.0f} g raw"]
    miss = sorted({m for c in r.components for m in c.nutrients_100g.missing})
    if miss:
        lines.append(f"  note: FDC has no data for {', '.join(miss)} on some components (counted as 0)")
    return "\n".join(lines)


def _cmd_macros(args):
    try:
        recipes = load_all() if args.recipe == "all" else [load(args.recipe)]
    except (FileNotFoundError, RecipeError) as e:
        print(f"mealprep macros: {e}")
        return 1
    print("\n\n".join(format_macros(r) for r in recipes))


def register(sub):
    p = sub.add_parser("macros", help="per-serving macros of a recipe (name, file stem, or 'all')")
    p.add_argument("recipe")
    p.set_defaults(func=_cmd_macros)
