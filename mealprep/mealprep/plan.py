"""Weekly plan: pick recipes, solve them against real Vons candidates, order the servings, make the list.

    mealprep plan [--date YYYY-MM-DD] [--recipes N] [--random] [--seed N] [--pin NAME] [--skip NAME] [--unskip NAME]
                  [--show [WEEK]] [--no-save]

From Python (the cart and phone-site tickets consume this):
    plan = build_plan(cfg, recipes, week=None, search_fn=foods.live_search)   # raises PlanError (one line)
    save_plan(plan) / load_plan(week=None) -> Plan       ~/.config/mealprep/plans/<week>.json
    Plan.week (cook date, YYYY-MM-DD), .cook_date, .recipes -> tuple[PlannedRecipe]
        PlannedRecipe: name, keeps_days, freezes, servings {eater: n}, grams {food: batch g, raw}, scale,
                       ratio_deviation, cost, leftovers {food: g}, people -> tuple[PersonServing]
        PersonServing: eater, servings, container_g, share, serving {kcal, protein_g, ..., net_carbs_g}
    Plan.eating -> tuple[Slot]     day-by-day: day (1 = day after cooking), date, eater, recipe, container,
                                   freeze (True: freeze it, move to the fridge the night before)
    Plan.shopping -> tuple[ShopItem]
        ShopItem: food, key (foods.json key), kind "packaged" | "unit", grams (needed), bought_g, have_g
                  (pantry stock already subtracted), products -> tuple[ProductPick(bpn, name, price, count,
                  unit_g, sell_by_weight, fdc_id)], cost, recipes. The cart buys `count` of each `bpn`.
    Plan.staples_needed -> [str]   pantry staples marked low/out (not in the cart: no product known)
    Plan.notes -> [str]            recipes skipped while choosing, and why

Selection (no AI): score = sum of named weighted terms (RECIPE_TERMS / PAIR_TERMS: preferred tags
(history.json "preferred"), uses stock, recently planned, perishables shared with the other recipe);
add a term by appending a ScoreTerm. The "rating" term and the would-not-repeat exclusion come from
`mealprep rate` (rate.py); the plan prints each recipe's notes as "last time: ...". `--random [--seed N]` samples combos with probability ~ exp(score/T)
and drops those infeasible even with any pack size (`mealprep pick` shows the choice and breakdown). Recipes with an unmapped food are skipped (and said so);
a pinned recipe with one stops the plan. Every food must be a foods.json entry (pinned/commodity,
gets a product) or a pantry staple; otherwise the plan stops with one line.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import itertools
import json
import math
import random
import re
import sys
from dataclasses import dataclass, field

from . import config as config_mod
from . import foods as foods_mod
from . import history, pantry, paths, rate as rate_mod, skills as skills_mod, solve as solve_mod
from . import protein as protein_mod
from . import recipe as recipe_mod

RECENT_WEEKS = 3
MAX_ATTEMPTS = 8             # recipe combos solved before giving up
W_PREFERRED, W_STOCK, W_SHARED, W_RECENT = 3.0, 1.0, 1.5, 10.0
W_RATING = 4.0           # rate.py: (mean taste - 3) / 2 in [-1, 1]; the positive side only outside the recent window
W_INSTANT_POT = 10.0     # applied to -1 when both recipes of a week use the Instant Pot
TRIAL_STATUSES = ("candidate", "trial")      # recipe.status values that can fill the trial slot
SAMPLE_TEMP = 3.0            # --random: probability ~ exp(score / SAMPLE_TEMP)


class PlanError(Exception):
    """Stops the plan; str(e) is one actionable line."""


# ---------------------------------------------------------------- the Plan object

@dataclass(frozen=True)
class ProductPick:
    bpn: str
    name: str
    price: float
    count: int
    unit_g: float | None
    sell_by_weight: str = "I"
    fdc_id: int | None = None


@dataclass(frozen=True)
class ShopItem:
    food: str                    # as written in the recipe
    key: str                     # foods.json key
    kind: str                    # "packaged" (solver-chosen packs) | "unit" (ceil to packs/pieces)
    grams: float                 # needed, after subtracting pantry stock
    bought_g: float
    have_g: float
    products: tuple              # ProductPick
    cost: float
    recipes: tuple = ()


@dataclass(frozen=True)
class PersonServing:
    eater: str
    servings: int
    container_g: float
    share: float
    serving: dict                # per serving: kcal, protein_g, fat_g, carbs_g, fiber_g, sugar_g, sat_fat_g, veg_g, added_sugar_g, net_carbs_g


@dataclass(frozen=True)
class PlannedRecipe:
    name: str
    keeps_days: int
    freezes: bool
    servings: dict
    grams: dict
    scale: float
    ratio_deviation: float
    cost: float
    leftovers: dict
    people: tuple
    protein: str = ""            # main protein (protein.py)
    trial: bool = False          # the week's trial slot: a candidate/trial recipe, rate it afterwards


@dataclass(frozen=True)
class Slot:
    day: int
    date: str
    eater: str
    recipe: str
    container: int               # 1-based within that eater's containers of the recipe
    freeze: bool = False


@dataclass(frozen=True)
class Plan:
    week: str
    cook_date: str
    recipes: tuple
    eating: tuple
    shopping: tuple
    staples_needed: tuple = ()
    notes: tuple = ()

    @property
    def freeze_slots(self):
        return tuple(s for s in self.eating if s.freeze)

    @property
    def cost(self) -> float:
        return sum(i.cost for i in self.shopping)

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Plan":
        return cls(
            week=d["week"], cook_date=d["cook_date"],
            recipes=tuple(PlannedRecipe(**{**r, "people": tuple(PersonServing(**p) for p in r["people"])})
                          for r in d["recipes"]),
            eating=tuple(Slot(**s) for s in d["eating"]),
            shopping=tuple(ShopItem(**{**i, "products": tuple(ProductPick(**p) for p in i["products"]),
                                       "recipes": tuple(i.get("recipes", ()))}) for i in d["shopping"]),
            staples_needed=tuple(d.get("staples_needed", ())), notes=tuple(d.get("notes", ())))


def save_plan(plan: Plan):
    p = paths.ensure(paths.plan_json(plan.week))
    p.write_text(json.dumps(plan.to_dict(), indent=1))
    return p


def load_plan(week: str | None = None) -> Plan:
    """The plan for `week` (cook date), or the most recent saved one."""
    if week is None:
        files = sorted(paths.plans_dir().glob("*.json")) if paths.plans_dir().exists() else []
        if not files:
            raise PlanError("no saved plan; run `mealprep plan` first")
        p = files[-1]
    else:
        p = paths.plan_json(week)
        if not p.exists():
            raise PlanError(f"no saved plan for {week}; run `mealprep plan --date {week}`")
    return Plan.from_dict(json.loads(p.read_text()))


# ---------------------------------------------------------------- food resolution

def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def resolve_foods(r: recipe_mod.Recipe, foods: dict, staples: dict) -> dict:
    """component food -> ("staple", status) | ("food", foods.json key). Raises PlanError if unmapped.
    A pantry staple wins (assumed in stock) unless it is marked low/out and has a product."""
    out, missing = {}, []
    for c in r.components:
        try:
            key, _ = foods_mod.lookup(c.food, foods)
        except foods_mod.FoodsError:
            key = None
        st = staples.get(pantry.norm(c.food)) or (staples.get(pantry.norm(key)) if key else None)  # 'garlic raw' -> garlic
        if st == "ok" or (st and key is None):
            out[c.food] = ("staple", st)
        elif key:
            out[c.food] = ("food", key)
        else:
            missing.append(c.food)
    if missing:
        raise PlanError(f"{r.name}: no Vons mapping for {', '.join(missing)}; add a pinned product or "
                        f"commodity spec to foods.json, or mark it a staple (`mealprep pantry ok <food>`)")
    return out


def _vons_failure(e: Exception) -> PlanError:
    return PlanError(f"Vons search failed ({e!r}); run `vons login`, then retry (or try again later)")


class _Candidates:
    """foods.candidates with a per-run cache (a food shared by two recipes is searched once)."""

    def __init__(self, search_fn, foods, pause=0.0):
        self.search_fn, self.foods, self.pause, self.cache, self.queries = search_fn, foods, pause, {}, {}

    def _search(self, q):
        if q not in self.queries:
            self.queries[q] = self.search_fn(q)
        return self.queries[q]

    def get(self, key: str) -> list:
        if key not in self.cache:
            try:
                self.cache[key] = foods_mod.candidates(key, search_fn=self._search, foods=self.foods,
                                                       pause=self.pause)
            except foods_mod.FoodsError as e:
                raise PlanError(str(e)) from e
            except PlanError:
                raise
            except Exception as e:
                raise _vons_failure(e) from e
            self.cache[key] = [c for c in self.cache[key] if c.in_stock]
            if not self.cache[key]:
                raise PlanError(f"{key}: no in-stock Vons candidate; pin another product in foods.json or retry later")
        return self.cache[key]


# ---------------------------------------------------------------- selection
# Score = sum of named, weighted terms. Add a term by appending to RECIPE_TERMS (one recipe) or
# PAIR_TERMS (two recipes in the same plan); `mealprep pick` prints each term's contribution.

@dataclass(frozen=True)
class ScoreContext:
    pref: frozenset = frozenset()          # preferred tags (lowercase)
    planned: dict = field(default_factory=dict)
    week: str = ""
    stock_foods: frozenset = frozenset()
    keys: dict = field(default_factory=dict)   # recipe name -> {food: (kind, key)}
    skills: object = None                  # skills.SkillState (None = skill terms are 0)
    ratings: dict = field(default_factory=dict)   # recipe name -> rate.Summary
    proteins: dict = field(default_factory=dict)  # recipe name -> main protein (protein.py), every known recipe
    protein_w: tuple = tuple(config_mod.DEFAULT_PROTEIN_WEIGHTS.items())   # config protein_variety


@dataclass(frozen=True)
class ScoreTerm:
    name: str
    weight: float
    fn: object                             # RECIPE_TERMS: fn(r, ctx) -> raw; PAIR_TERMS: fn(a, b, ctx) -> raw

    def __call__(self, *args) -> float:
        return self.weight * self.fn(*args)


def _t_preferred(r, ctx):
    return len(ctx.pref & {t.lower() for t in r.tags})


def _t_stock(r, ctx):
    return sum(1 for c in r.components if pantry.norm(c.food) in ctx.stock_foods)


def _t_recent(r, ctx):
    """Negative: cooked within the last RECENT_WEEKS weeks, more so the more recent."""
    pen = 0.0
    for wk, names in ctx.planned.items():
        if wk != ctx.week and r.name in names:
            ago = history.weeks_ago(wk, ctx.week)
            if 0 < ago <= RECENT_WEEKS:
                pen -= RECENT_WEEKS + 1 - ago
    return pen


def _t_rating(r, ctx):
    """From `mealprep rate`: favourites (mean taste above 3) come back, but only once outside the
    not-cooked-recently window; low taste is down-weighted whenever. No rating = 0."""
    s = ctx.ratings.get(r.name)
    if s is None or s.taste is None:
        return 0.0
    v = (s.taste - 3) / 2
    return v if v < 0 or _t_recent(r, ctx) == 0 else 0.0


def _protein(r, ctx) -> str:
    return ctx.proteins.get(r.name) or protein_mod.main_protein(r)


def _t_protein_last_week(r, ctx):
    """Negative: this recipe's main protein was cooked last week (a different recipe; the same recipe is
    already covered by `recent`)."""
    mine = _protein(r, ctx)
    for wk, names in ctx.planned.items():
        if wk != ctx.week and 0 < history.weeks_ago(wk, ctx.week) <= 1.5 and \
                any(n != r.name and ctx.proteins.get(n) == mine for n in names):
            return -dict(ctx.protein_w)["last_week"]
    return 0.0


def _t_protein_same_week(a, b, ctx):
    """Negative when both recipes of the week share a main protein."""
    return -dict(ctx.protein_w)["same_week"] * int(_protein(a, ctx) == _protein(b, ctx))


def _t_instant_pot(a, b, ctx):
    """Negative when both recipes lean on the Instant Pot (it turns many things mushy)."""
    return -int(all("instant_pot" in uses_equipment(r) for r in (a, b)))


def uses_equipment(r) -> set:
    return {config_mod.canonical_equipment(k) for s in r.steps for k in s.uses}


def _t_shared(a, b, ctx):
    """Perishables (protein/veg) both recipes buy under the same foods.json key."""
    perish = lambda r: {ctx.keys[r.name][c.food][1] for c in r.components
                        if c.category in ("protein", "veg") and ctx.keys[r.name].get(c.food, ("",))[0] == "food"}
    return len(perish(a) & perish(b))


def _skill(fn):
    return lambda *a: 0.0 if a[-1].skills is None else fn(*a[:-1], a[-1].skills, a[-1].week)


W_NEW_SKILL, W_OVERLOAD, W_JUMP = 4.0, 4.0, 3.0   # skills.py has the rules; ~1 stretch every 1-2 weeks


RECIPE_TERMS = [
    ScoreTerm("preferred", W_PREFERRED, _t_preferred),
    ScoreTerm("stock", W_STOCK, _t_stock),
    ScoreTerm("recent", W_RECENT, _t_recent),
    ScoreTerm("rating", W_RATING, _t_rating),
    ScoreTerm("protein_last_week", 1.0, _t_protein_last_week),
    ScoreTerm("new_skill", W_NEW_SKILL, _skill(skills_mod.new_skill)),
    ScoreTerm("skill_overload", W_OVERLOAD, _skill(skills_mod.overload)),
    ScoreTerm("skill_jump", W_JUMP, _skill(skills_mod.jump)),
]
PAIR_TERMS = [
    ScoreTerm("shared", W_SHARED, _t_shared),
    ScoreTerm("protein_same_week", 1.0, _t_protein_same_week),
    ScoreTerm("instant_pot", W_INSTANT_POT, _t_instant_pot),
    ScoreTerm("skill_pair", W_OVERLOAD, _skill(skills_mod.pair_overload)),
]


def score_breakdown(r, ctx: ScoreContext) -> dict:
    return {t.name: t(r, ctx) for t in RECIPE_TERMS}


def pair_breakdown(a, b, ctx: ScoreContext) -> dict:
    return {t.name: t(a, b, ctx) for t in PAIR_TERMS}


def combo_breakdown(combo, ctx: ScoreContext) -> dict:
    """term name -> total over the combo's recipes and pairs."""
    out: dict = {}
    for r in combo:
        for k, v in score_breakdown(r, ctx).items():
            out[k] = out.get(k, 0.0) + v
    for a, b in itertools.combinations(combo, 2):
        for k, v in pair_breakdown(a, b, ctx).items():
            out[k] = out.get(k, 0.0) + v
    return out


def score_recipe(r, pref: set, planned: dict, week: str, stock_foods: set) -> float:
    ctx = ScoreContext(frozenset(pref), planned, week, frozenset(stock_foods))
    return sum(score_breakdown(r, ctx).values())


def rank_combos(recipes, keys: dict, n: int, pins, scores: dict, *, rng=None, temperature: float = SAMPLE_TEMP,
                ctx: ScoreContext | None = None):
    """Combos of n recipes (containing all pins). Best score first; with `rng`, a weighted random order
    (probability ~ exp(score / temperature), sampled without replacement) so good combos come up first
    but not always."""
    pool = [r for r in recipes if r.name not in pins]
    pinned = [r for r in recipes if r.name in pins]
    ctx = ctx or ScoreContext(keys=keys)
    combos = []
    for rest in itertools.combinations(pool, n - len(pinned)):
        combo = pinned + list(rest)
        s = sum(scores[r.name] for r in combo)
        s += sum(sum(pair_breakdown(a, b, ctx).values()) for a, b in itertools.combinations(combo, 2))
        names = [r.name for r in combo]
        if rng is None:
            combos.append(((-s, names), combo))
        else:   # Efraimidis-Spirakis: larger key first, key = u ** (1 / weight)
            w = math.exp((s - 0) / temperature)
            combos.append(((-math.log(max(rng.random(), 1e-300)) / w, names), combo))
    combos.sort(key=lambda t: t[0])
    return [c for _, c in combos]


def is_trial_week(week: str, every: int) -> bool:
    """Every `every`th week (counted from the calendar, so it needs no stored state) has a trial slot.
    every <= 0: never."""
    return every > 0 and (dt.date.fromisoformat(week).toordinal() // 7) % every == 0


def rank_trials(pool, library) -> list:
    """Trial candidates (status candidate|trial in `pool`), best first: recipes already on trial (they get
    one more go) before fresh candidates, then `source_kind: tested` imports (when the recipe carries that
    key), then the emptiest protein/cuisine/technique cells of the library (generate.coverage), then name."""
    from . import generate
    cov = generate.coverage([r for r in library if r.planned])

    def need(r):
        c = generate.recipe_cells(r)
        return (cov["protein"][c["protein"]] + sum(cov["cuisine"][x] for x in c["cuisines"])
                + sum(cov["technique"][x] for x in c["techniques"]))

    cands = [r for r in pool if r.status in TRIAL_STATUSES]
    return sorted(cands, key=lambda r: (r.status != "trial", not getattr(r, "source_kind", "").startswith("tested"),
                                        need(r), r.name))


@dataclass
class Selection:
    eligible: list
    keys: dict
    notes: list
    pins: list
    scores: dict
    ctx: ScoreContext
    week: str
    n: int


def prepare_selection(recipes, week: str, n: int, pins=(), foods: dict | None = None, hist: dict | None = None,
                      equipment=None, protein_weights: dict | None = None, trials=()) -> Selection:
    """Resolve pins/skips/foods and score every eligible recipe (no Vons, no solving).
    `equipment` (config.equipment): recipes needing a tracked appliance not in it are ineligible
    (a note says why; a pinned one is an error). None = don't check.
    `trials`: ranked trial candidates (rank_trials); the first that has equipment and mapped foods is
    pinned into the plan (the "NEW, rate it" slot) unless the pins already fill it."""
    recipes = [r for r in recipes if r.planned]       # candidate/trial/retired are never normal picks
    hist = history.load() if hist is None else hist
    foods = foods_mod.load_foods() if foods is None else foods
    staples = pantry.load()["staples"]
    stock_foods = frozenset(e["food"] for e in pantry.load()["stock"])
    pins = list(dict.fromkeys([*pins, *hist.get("pins", {}).get(week, [])]))
    notes = []
    for t in (trials if len(pins) < n else ()):
        lacks = [] if equipment is None else config_mod.missing_equipment([k for st in t.steps for k in st.uses], equipment)
        try:
            if lacks:
                raise PlanError(f"needs {', '.join(lacks)} (not in config equipment)")
            resolve_foods(t, foods, staples)
        except PlanError as e:
            notes.append(f"trial {t.name} skipped: {e}")
            continue
        recipes, pins = [*recipes, t], [*pins, t.name]
        break
    def find(pool, p):                                # allow a file stem / case differences
        return next((r for r in pool if r.name == p or _slug(r.name) == _slug(p) or r.name.lower() == p.lower()), None)
    unplanned = None
    for p in pins:
        r = find(recipes, p)
        if r is None:                                 # an explicit pin may name a candidate/trial (it plans as a trial)
            if unplanned is None:
                try:
                    unplanned = [x for x in recipe_mod.load_all(include_unplanned=True) if x.status in TRIAL_STATUSES]
                except (recipe_mod.RecipeError, FileNotFoundError):
                    unplanned = []
            r = find(unplanned, p)
            if r is not None:
                recipes = [*recipes, r]
        if r is None:
            raise PlanError(f"pinned recipe {p!r} not found in recipes/")
        pins[pins.index(p)] = r.name
    if len(pins) > n:
        raise PlanError(f"{len(pins)} recipes pinned for {week} but the plan has {n}; raise `recipes` or unpin")
    skips = set(hist.get("skips", []))
    keys, eligible = {}, []
    sums = rate_mod.summaries()
    for r in recipes:
        if r.name in skips and r.name not in pins:
            continue
        if sums.get(r.name) is not None and sums[r.name].repeat is False and r.name not in pins:
            notes.append(f"skipped {r.name}: rated would-not-repeat (pin it to cook it anyway)")
            continue
        lacks = [] if equipment is None else config_mod.missing_equipment(
            [k for st in r.steps for k in st.uses], equipment)
        if lacks:
            msg = f"{r.name}: needs {', '.join(lacks)} (not in config equipment)"
            if r.name in pins:
                raise PlanError(f"pinned recipe {msg}")
            notes.append(f"skipped {msg}")
            continue
        try:
            keys[r.name] = resolve_foods(r, foods, staples)
        except PlanError as e:
            if r.name in pins:
                raise
            notes.append(f"skipped {e}")
            continue
        eligible.append(r)
    if len(eligible) < n:
        raise PlanError(notes[0].removeprefix("skipped ") if notes else
                        f"only {len(eligible)} eligible recipes for {n} slots; add recipes or `--unskip`")
    ctx = ScoreContext(frozenset(t.lower() for t in hist.get("preferred", [])), hist.get("planned", {}),
                       week, stock_foods, keys, skills_mod.load(), sums,
                       {r.name: protein_mod.main_protein(r) for r in recipes},
                       tuple((protein_weights or config_mod.DEFAULT_PROTEIN_WEIGHTS).items()))
    scores = {r.name: sum(score_breakdown(r, ctx).values()) for r in eligible}
    return Selection(eligible, keys, notes, pins, scores, ctx, week, n)


def any_pack_feasible(combo, cfg, servings, cache: dict | None = None) -> str | None:
    """Cheap check: every recipe solves with packaged items as 'any pack size'. None if feasible,
    else a one-line reason. `cache` (shared across calls) remembers each (recipe, servings) answer."""
    cache = {} if cache is None else cache
    for r, sv in zip(combo, servings):
        k = (r.name, tuple(sorted(sv.items())))
        if k not in cache:
            try:
                res = solve_mod.solve(r, cfg.eaters, servings=sv)
                cache[k] = None if res.ok else f"{r.name}: {res.failing.describe()}"
            except solve_mod.SolveError as e:
                cache[k] = f"{r.name}: {e}"
        if cache[k]:
            return cache[k]
    return None


# ---------------------------------------------------------------- ordering

def split_servings(cfg, n_recipes: int) -> list[dict]:
    """Per recipe: {eater: servings}. Each eater's weekly total is split evenly, remainder to the first."""
    out = [dict() for _ in range(n_recipes)]
    for e in cfg.eaters:
        base, extra = divmod(e.servings_per_week, n_recipes)
        for i in range(n_recipes):
            out[i][e.name] = base + (1 if i < extra else 0)
    return out


def order_servings(cfg, planned: list[PlannedRecipe], cook: dt.date) -> tuple:
    """Shortest keeps_days first, one prepped meal per eater per day starting the day after cooking.
    A serving past its recipe's keeps_days is refused unless the recipe freezes (then it is marked)."""
    slots = []
    for e in cfg.eaters:
        boxes = [(pr.keeps_days, pr.name, k, pr.freezes) for pr in planned
                 for k in range(1, pr.servings.get(e.name, 0) + 1)]
        boxes.sort(key=lambda b: (b[0], b[1], b[2]))
        for day, (keeps, name, k, freezes) in enumerate(boxes, 1):
            freeze = day > keeps
            if freeze and not freezes:
                raise PlanError(f"{name}: {e.name}'s container {k} lands on day {day} but it keeps {keeps} days "
                                f"and can't be frozen; cut servings or pick another recipe")
            slots.append(Slot(day, (cook + dt.timedelta(days=day)).isoformat(), e.name, name, k, freeze))
    return tuple(sorted(slots, key=lambda s: (s.day, s.eater)))


# ---------------------------------------------------------------- building

def _pick(c: foods_mod.Candidate, count: int) -> ProductPick:
    return ProductPick(c.bpn, c.name, c.price, count, c.unit_g, c.sell_by_weight, c.fdc_id)


def _planned_recipe(r, sol, servings) -> PlannedRecipe:
    people = tuple(PersonServing(p.eater, p.servings, p.container_g, p.share,
                                 {**dataclasses.asdict(p.serving), "net_carbs_g": p.serving.net_carbs_g})
                   for p in sol.people)
    return PlannedRecipe(r.name, r.keeps_days, r.freezes, {k: v for k, v in servings.items() if v},
                         {k: round(v, 2) for k, v in sol.grams.items()}, sol.scale, sol.ratio_deviation,
                         sol.cost, {k: round(v, 1) for k, v in sol.leftovers.items()}, people,
                         protein_mod.main_protein(r), r.status in TRIAL_STATUSES)


def solve_combo(combo, cfg, keys, cands: _Candidates, servings):
    """[(Recipe, Solution)] or raises PlanError naming the first problem."""
    out = []
    for r, sv in zip(combo, servings):
        packaged = {c.food: cands.get(keys[r.name][c.food][1]) for c in r.components
                    if c.packaged and keys[r.name][c.food][0] == "food"}
        try:
            res = solve_mod.solve(r, cfg.eaters, packaged, servings=sv)
        except solve_mod.SolveError as e:
            raise PlanError(f"{r.name}: {e}") from e
        if not res.ok:
            raise PlanError(f"{r.name}: no combination of packs meets the targets "
                            f"({res.failing.describe()}); see `mealprep solve {_slug(r.name)}`")
        out.append((r, res))
    return out


def shopping_list(solved, keys, cands: _Candidates) -> list[ShopItem]:
    items, loose = [], {}
    for r, sol in solved:
        packs = {p.component: p for p in sol.packs}
        for c in r.components:
            kind, key = keys[r.name][c.food]
            if kind != "food":
                continue
            if c.food in packs and packs[c.food].items:
                p = packs[c.food]
                items.append(ShopItem(c.food, key, "packaged", round(p.used_g, 1), round(p.bought_g, 1), 0.0,
                                      tuple(_pick(pr, n) for pr, n in p.items), round(p.cost, 2), (r.name,)))
            elif not c.packaged:
                g = sol.grams.get(c.food, 0.0)
                if g > 0.05:
                    e = loose.setdefault(key, {"food": c.food, "g": 0.0, "recipes": []})
                    e["g"] += g
                    e["recipes"].append(r.name)
    for key, e in loose.items():
        have = pantry.in_stock(e["food"]) or pantry.in_stock(key)
        need = e["g"] - have
        if need <= 0.5:
            continue
        # "yield": the usable share of what is bought (lime juice comes from whole limes)
        pick = foods_mod.cheapest_for(cands.get(key), need / foods_mod.lookup(key, cands.foods)[1].get("yield", 1.0))
        if pick is None:
            raise PlanError(f"{key}: no Vons product with a known weight; pin another product")
        best, n, _ = pick
        items.append(ShopItem(e["food"], key, "unit", round(need, 1), round(n * best.unit_g, 1), round(have, 1),
                              (_pick(best, n),), round(n * best.price, 2), tuple(e["recipes"])))
    return items


def build_plan(cfg, recipes, week: str | None = None, search_fn=foods_mod.live_search, *,
               trial_pool=None, **kw) -> Plan:
    """See _build_plan. If the trial slot's recipe cannot be planned (no product, infeasible) the plan is
    rebuilt without it and a note says so."""
    used = []
    try:
        return _build_plan(cfg, recipes, week, search_fn, trial_pool=trial_pool, _used=used, **kw)
    except PlanError as e:
        if not used or "vons login" in str(e):
            raise
        p = _build_plan(cfg, recipes, week, search_fn, trial_pool=None, **kw)
        return dataclasses.replace(p, notes=(*p.notes, f"trial slot dropped: {e}"))


def _build_plan(cfg, recipes, week: str | None = None, search_fn=foods_mod.live_search, *,
                n_recipes: int | None = None, pins=(), foods: dict | None = None, pause: float = 0.0,
                rng=None, trial_pool=None, _used=None) -> Plan:
    """rng (a random.Random): weighted-random combo order instead of best-first; combos that are
    infeasible even with 'any pack size' are dropped before Vons is searched.
    trial_pool: recipes of any status (`recipe.load_all(include_unplanned=True)`); on a trial week
    (cfg.trial_every_weeks) one candidate/trial recipe from it takes a slot. If that trial cannot be
    planned (no product, infeasible) the plan is rebuilt without it and a note says so."""
    cook = dt.date.fromisoformat(week) if week else history.next_cook_day()
    week = cook.isoformat()
    n = n_recipes or cfg.recipes
    foods = foods_mod.load_foods() if foods is None else foods
    trials = rank_trials(trial_pool, recipes) if trial_pool and is_trial_week(week, cfg.trial_every_weeks) else ()
    sel = prepare_selection(recipes, week, n, pins, foods, equipment=cfg.equipment,
                            protein_weights=cfg.protein_weights, trials=trials)
    notes, keys, eligible, pins, scores = sel.notes, sel.keys, sel.eligible, sel.pins, sel.scores
    if _used is not None and any(r.status in TRIAL_STATUSES for r in eligible):
        _used.append(True)
    cands = _Candidates(search_fn, foods, pause)
    servings = split_servings(cfg, n)
    first_err = None
    ranked = rank_combos(eligible, keys, n, pins, scores, rng=rng, ctx=sel.ctx)
    if rng is not None:
        ok, memo = [], {}
        for combo in ranked:
            why = any_pack_feasible(combo, cfg, servings, memo)
            if why:
                notes.append(f"dropped {' + '.join(r.name for r in combo)}: {why}")
            else:
                ok.append(combo)
            if len(ok) >= MAX_ATTEMPTS:
                break
        ranked = ok or ranked
    for combo in ranked[:MAX_ATTEMPTS]:
        try:
            solved = solve_combo(combo, cfg, keys, cands, servings)
            planned_recipes = [_planned_recipe(r, s, sv) for (r, s), sv in zip(solved, servings)]
            eating = order_servings(cfg, planned_recipes, cook)
            shop = shopping_list(solved, keys, cands)
        except PlanError as e:
            if "vons login" in str(e) or len(pins) == len(combo):   # Vons down, or nothing else to try
                raise
            first_err = first_err or e
            notes.append(f"tried {' + '.join(r.name for r in combo)}: {e}")
            continue
        needed = pantry.needed_staples()
        return Plan(week, week, tuple(planned_recipes), eating, tuple(shop), tuple(needed), tuple(notes))
    raise first_err or PlanError("no recipe combination could be planned")


# ---------------------------------------------------------------- printing

TRIAL_TAG = "  [NEW, rate it]"


def format_plan(plan: Plan) -> str:
    from . import site as site_mod   # site imports plan
    sums = rate_mod.summaries()
    L = [f"Plan for the week cooked {plan.week} (est. cart ${plan.cost:.2f})", ""]
    for pr in plan.recipes:
        L.append(f"{pr.name}{TRIAL_TAG if pr.trial else ''}  ({pr.protein + ', ' if pr.protein else ''}keeps {pr.keeps_days} d{', freezes' if pr.freezes else ''}; "
                 f"scale {pr.scale:.2f}x, ratio deviation {pr.ratio_deviation:.1%})")
        for p in pr.people:
            s = p.serving
            L.append(f"  {p.eater}: {p.servings} x {p.container_g:.0f} g raw  kcal {s['kcal']:.0f}  "
                     f"protein {s['protein_g']:.0f} g  net carbs {s['net_carbs_g']:.0f} g  fiber {s['fiber_g']:.0f} g  "
                     f"sat fat {s['sat_fat_g']:.1f} g  veg {s['veg_g']:.0f} g")
        L.append("  batch (raw g): " + ", ".join(f"{k} {site_mod.kitchen_g(v)}" for k, v in pr.grams.items() if v > 0.05))
        if lt := rate_mod.last_time(pr.name, sums):
            L.append("  " + lt)
    L += ["", "Eating order:"]
    for s in plan.eating:
        d = dt.date.fromisoformat(s.date)
        L.append(f"  day {s.day} {d:%a %b %d}  {s.eater}: {s.recipe} #{s.container}"
                 + ("   FREEZE, move to the fridge the night before" if s.freeze else ""))
    L += ["", "Shopping list:"]
    for i in plan.shopping:
        what = " + ".join(f"{p.count} x {p.name} (${p.price:.2f})" for p in i.products)
        have = f", have {i.have_g:.0f} g" if i.have_g else ""
        L.append(f"  {i.food}: need {i.grams:.0f} g{have} -> {what} = ${i.cost:.2f}")
    if plan.staples_needed:
        L.append("Staples low/out (add by hand): " + ", ".join(plan.staples_needed))
    if plan.notes:
        L += ["", "Notes:"] + [f"  {n}" for n in plan.notes]
    return "\n".join(L)


def _cmd(args):
    try:
        if args.skip or args.unskip:
            for name in args.skip or []:
                history.skip(name)
            for name in args.unskip or []:
                history.skip(name, on=False)
            print("skips: " + (", ".join(history.load().get("skips", [])) or "(none)"))
            return 0
        if args.show is not None:
            print(format_plan(load_plan(args.show or None)))
            return 0
        cfg = config_mod.load_config()
        everything = recipe_mod.load_all(include_unplanned=True)
        recipes = [r for r in everything if r.planned]
        week = args.date or history.next_cook_day().isoformat()
        for name in args.pin or []:                   # resolve a file stem to the name before remembering it
            history.pin(week, recipe_mod.load(name).name)
        rng = random.Random(args.seed) if (args.random or args.seed is not None) else None
        plan = build_plan(cfg, recipes, week, n_recipes=args.recipes, pause=args.pause, rng=rng,
                          trial_pool=everything)
    except PlanError as e:
        print(f"mealprep plan: {e}")
        return 1
    except (config_mod.ConfigError, recipe_mod.RecipeError, FileNotFoundError, ValueError) as e:
        print(f"mealprep plan: {e}")
        return 1
    print(format_plan(plan))
    if not args.no_save:
        history.record_plan(plan.week, [r.name for r in plan.recipes])
        print(f"\nsaved {save_plan(plan)}")
    return 0


def register(sub):
    p = sub.add_parser("plan", help="pick recipes, solve with real Vons products, print eating order + shopping list")
    p.add_argument("--date", help="cook day YYYY-MM-DD (default: the coming Sunday)")
    p.add_argument("--recipes", type=int, help="recipes this week (default: config)")
    p.add_argument("--pin", action="append", help="force this recipe into the plan (repeatable)")
    p.add_argument("--skip", action="append", help="never auto-pick this recipe (remembered)")
    p.add_argument("--unskip", action="append")
    p.add_argument("--show", nargs="?", const="", metavar="WEEK", help="print the saved plan instead of planning")
    p.add_argument("--random", action="store_true", help="pick recipes at random, weighted by score (see `mealprep pick`)")
    p.add_argument("--seed", type=int, help="seed for --random (implies it)")
    p.add_argument("--no-save", action="store_true")
    p.add_argument("--pause", type=float, default=4.0, help="seconds between a spec's searches")
    p.set_defaults(func=_cmd)
