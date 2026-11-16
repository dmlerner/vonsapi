"""Solver: pick whole packs for packaged components and set the continuous amounts with a small LP.

    mealprep solve <recipe>          check a recipe against config.yaml targets; packaged components
                                     are treated as "any pack size" (continuous) with the recipe's fdc

From Python (plan.py):
    res = solve(recipe, eaters, candidates={"93% lean ground beef": [cand, ...]}, servings={"Alex": 4})
    if res.ok:   # Solution
        res.packs        -> tuple[PackChoice]  product(s) + pack counts, bought/used/leftover g, cost
        res.grams        -> {food: batch grams (raw)}
        res.people       -> tuple[PersonPlan]  per eater: servings, container_g, Serving, grams per serving
        res.cost, res.cost_term, res.leftovers, res.ratio_deviation, res.alternatives (runner-ups)
    else:        # Infeasible
        res.failing      -> Violation (constraint, eater, value, limit, margin) of the nearest combo
        res.nearest      -> Solution-shaped (feasible=False) with all its violations
    print(res.format())

Design (docs/design.md, 'Hitting the macros', 'Cart price optimization'):
- Every combination of packaged choices is enumerated: per packaged component, 1..max_packs packs of
  one product, or of two pack sizes that share an FDC entry (0 packs too when the component is
  optional). Each product brings its own nutrients (its fdc_id, or `nutrients_100g`), so a 90% lean
  pack is checked as 90% lean.
- Per combo, one linprog: variables are the batch grams of every component plus a free batch scale
  s. Fixed components follow s (x = s*g0), sauce follows what it `scales_with`, scalable and packaged
  ones float within +-flex of s*g0 (flex per ingredient in the recipe, default DEFAULT_FLEX; packaged
  ones also up to the grams bought). Objective: ratio deviation
  sum |x - s*g0| / (s0*g0) over scalable/packaged components (reported per component as |x - s*g0| / (s*g0), the same basis as flex), plus |batch kcal - K| / K, minus a
  small credit for using up bought packs.
- Hard constraints are per serving and per eater. The batch is shared; each eater's containers get
  the share kcal_e / K of it (K = sum servings_e * kcal_e), so eater e's per-serving nutrients are
  batch * kcal_e / K, checked against e's own Targets. They are elastic in the LP (slack at a huge
  price) only so an infeasible combo still says which constraint fails and by how much; any slack
  means infeasible. Nothing is ever relaxed in the answer.
- Survivors rank by ratio deviation (in DEV_STEP buckets), then cost_term = cart cost of the packs
  minus (1 - leftover_weight) of the value of what's left over (leftover goes to the pantry).

Product protocol (duck-typed, foods.Candidate fits): name, bpn, price, fdc_id, and a pack weight as
`unit_g` (preferred; loose produce = average weight) or `pack_g`. Optional: `nutrients_100g`
(nutrition.Nutrients, overrides fdc_id), `in_stock` (False -> skipped).
"""
from __future__ import annotations

import dataclasses
import itertools
import sys
from dataclasses import dataclass, field
from typing import Mapping, Protocol, Sequence

import numpy as np
from scipy.optimize import linprog

from . import config as config_mod
from . import nutrition, recipe as recipe_mod
from .recipe import COLUMNS, Recipe, Serving

MAX_PACKS = 4
LEFTOVER_WEIGHT = 0.5      # leftover counts at this fraction of its cost (it goes to the pantry)
DEV_STEP = 0.05            # ratio deviations within the same 5% bucket rank by cost
SCALE_RANGE = (0.25, 4.0)  # the batch scale itself may move within this factor of the kcal-matched scale
DEFAULT_FLEX = 0.30        # a scalable component may be +-30% of its recipe amount (at the batch scale); recipe `flex:` overrides
USE_UP_CREDIT = 0.1        # per unit fraction of a packaged component used: breaks ties toward no leftover
KCAL_DEV_WEIGHT = 1.0      # aim the batch at the kcal target, not just inside the window
SLACK_PRICE = 1e4
FEAS_TOL = 1e-6
ALTERNATIVES = 4

_I = {c: i for i, c in enumerate(COLUMNS)}


class Product(Protocol):
    name: str
    bpn: str
    price: float
    fdc_id: int | None


@dataclass(frozen=True)
class Pack:
    """A synthetic product (tests, `mealprep solve`, pinned items without a Candidate)."""
    name: str
    pack_g: float
    price: float = 0.0
    fdc_id: int | None = None
    bpn: str = ""
    nutrients_100g: nutrition.Nutrients | None = None


def pack_grams(p) -> float | None:
    g = getattr(p, "unit_g", None) or getattr(p, "pack_g", None)
    return float(g) if g else None


@dataclass(frozen=True)
class PackChoice:
    component: str
    items: tuple            # ((product, count), ...): one product, or two pack sizes of one FDC entry
    bought_g: float
    used_g: float
    cost: float

    @property
    def packs(self) -> int:
        return sum(n for _, n in self.items)

    @property
    def leftover_g(self) -> float:
        return max(self.bought_g - self.used_g, 0.0)

    @property
    def leftover_value(self) -> float:
        return self.cost * self.leftover_g / self.bought_g if self.bought_g else 0.0

    def describe(self) -> str:
        if not self.items:
            return f"{self.component}: none (optional, left out)"
        what = " + ".join(f"{n} x {p.name} ({pack_grams(p):.0f} g, ${p.price:.2f})" for p, n in self.items)
        s = f"{self.component}: {what} = {self.bought_g:.0f} g ${self.cost:.2f}; uses {self.used_g:.0f} g"
        return s + (f", leftover {self.leftover_g:.0f} g" if self.leftover_g > 0.5 else "")


@dataclass(frozen=True)
class Violation:
    constraint: str         # "kcal min", "protein min", "net carbs max", ..., "<food> min g/serving"
    eater: str | None       # None for batch-level constraints
    value: float            # per serving for that eater (or batch grams for a component minimum)
    limit: float
    margin: float           # how far past the limit (always > 0, in the constraint's units)

    def describe(self) -> str:
        who = f"{self.eater}: " if self.eater else ""
        kind = "short by" if self.constraint.endswith("min") or "min g" in self.constraint else "over by"
        return f"{who}{self.constraint} {self.value:.1f} vs {self.limit:.1f} ({kind} {self.margin:.1f})"


@dataclass(frozen=True)
class PersonPlan:
    eater: str
    servings: int
    share: float                # fraction of the batch per serving container (kcal_e / K)
    container_g: float          # raw grams per container
    serving: Serving            # per-serving nutrients
    grams: dict                 # food -> raw grams per serving
    targets: config_mod.Targets


@dataclass(frozen=True)
class Solution:
    recipe: str
    packs: tuple
    grams: dict                 # food -> batch grams, raw
    scale: float                # batch scale vs the recipe's own amounts
    ratio_deviation: float      # sum over scalable/packaged components of |x - s*g0| / (s*g0)
    deviations: dict            # food -> signed fractional deviation from the recipe ratio
    people: tuple
    cost: float                 # cart cost of the packaged choices
    cost_term: float            # cost minus (1 - leftover_weight) x value of leftovers
    continuous: tuple = ()      # packaged components solved as "any pack size" (no candidates)
    violations: tuple = ()
    alternatives: tuple = ()
    slack: float = 0.0          # total normalized slack (0 for feasible)
    max_deviation: float = 0.0  # the largest single |deviation|

    ok = property(lambda self: not self.violations)
    feasible = ok

    @property
    def leftovers(self) -> dict:
        return {p.component: p.leftover_g for p in self.packs if p.leftover_g > 0.5}

    def format(self) -> str:
        lines = [f"{self.recipe}: scale {self.scale:.2f}x, ratio deviation {self.ratio_deviation:.1%} total, {self.max_deviation:.1%} max"
                 + (f", packs ${self.cost:.2f}" if self.packs else "")]
        for p in self.packs:
            lines.append(f"  buy  {p.describe()}")
        for c in self.continuous:
            lines.append(f"  buy  {c}: any pack size (no candidates given)")
        lines.append("  batch (raw g): " + ", ".join(
            f"{k} {v:.0f}" + (f" ({self.deviations[k]:+.0%})" if abs(self.deviations.get(k, 0)) >= 0.005 else "")
            for k, v in self.grams.items() if v > 0.05))
        for pp in self.people:
            s = pp.serving
            lines.append(f"  {pp.eater}: {pp.servings} x {pp.container_g:.0f} g raw ({pp.share:.1%} of batch each): "
                         f"kcal {s.kcal:.0f}, protein {s.protein_g:.1f}, net carbs {s.net_carbs_g:.1f}, "
                         f"fiber {s.fiber_g:.1f}, added sugar {s.added_sugar_g:.1f}, sat fat {s.sat_fat_g:.1f}, "
                         f"veg {s.veg_g:.0f} g")
        for v in self.violations:
            lines.append(f"  FAILS {v.describe()}")
        for a in self.alternatives:
            lines.append(f"  runner-up: dev {a.ratio_deviation:.1%}, ${a.cost:.2f}: "
                         + "; ".join(p.describe() for p in a.packs))
        return "\n".join(lines)


@dataclass(frozen=True)
class Infeasible:
    recipe: str
    failing: Violation          # the worst violation of the nearest combo
    nearest: Solution           # nearest combo (least total normalized shortfall), with all violations
    combos_tried: int
    ok = False
    feasible = False

    def format(self) -> str:
        return (f"{self.recipe}: INFEASIBLE ({self.combos_tried} combos): {self.failing.describe()}\n"
                f"nearest combo:\n" + self.nearest.format())


class SolveError(ValueError):
    pass


# ---------------------------------------------------------------- building blocks

def _product_row(comp, product, db, cache) -> np.ndarray:
    n = getattr(product, "nutrients_100g", None)
    if n is None:
        fdc = getattr(product, "fdc_id", None)
        if fdc is None:
            n = comp.nutrients_100g
        else:
            if fdc not in cache:
                cache[fdc] = nutrition.nutrients(fdc, db)
            n = cache[fdc]
    return np.array(dataclasses.replace(comp, nutrients_100g=n).row())


def _options(comp, products, ub_g, max_packs, db, cache):
    """[(items, bought_g, cost, row)] for one packaged component; cheapest per (nutrients, grams)."""
    usable = [p for p in products if getattr(p, "in_stock", True) and pack_grams(p)]
    groups: dict = {}
    for p in usable:
        row = _product_row(comp, p, db, cache)
        groups.setdefault(tuple(np.round(row, 9)), (row, []))[1].append(p)
    best: dict = {}
    for key, (row, ps) in groups.items():
        for r in range(1, max_packs + 1):
            for combo in itertools.combinations_with_replacement(range(len(ps)), r):
                distinct = sorted(set(combo))
                if len(distinct) > 2:
                    continue
                items = tuple((ps[i], combo.count(i)) for i in distinct)
                grams = sum(pack_grams(p) * n for p, n in items)
                if grams - max(pack_grams(p) for p, _ in items) >= ub_g:
                    continue        # the last pack would be pure leftover
                cost = sum(float(p.price) * n for p, n in items)
                k = (key, round(grams, 1))
                if k not in best or cost < best[k][2]:
                    best[k] = (items, grams, cost, row)
    opts = sorted(best.values(), key=lambda o: (o[1], o[2]))
    if comp.optional:
        opts.insert(0, ((), 0.0, 0.0, np.array(comp.row())))
    return opts


def _eater_list(eaters, servings):
    out = []
    for e in eaters:
        n = (servings or {}).get(e.name, e.servings_per_week)
        if n and n > 0:
            out.append((e.name, int(n), e.targets))
    if not out:
        raise SolveError("no eater has any servings")
    return out


_LIMITS = (  # (label, Targets attr, sense, per-serving expression on a COLUMNS vector)
    ("kcal min", "kcal_lo", ">=", lambda r: r[_I["kcal"]]),
    ("kcal max", "kcal_hi", "<=", lambda r: r[_I["kcal"]]),
    ("protein min", "protein_min", ">=", lambda r: r[_I["protein_g"]]),
    ("net carbs max", "net_carbs_max", "<=", lambda r: r[_I["carbs_g"]] - r[_I["fiber_g"]]),
    ("fiber min", "fiber_min", ">=", lambda r: r[_I["fiber_g"]]),
    ("added sugar max", "added_sugar_max", "<=", lambda r: r[_I["added_sugar_g"]]),
    ("sat fat max", "sat_fat_max", "<=", lambda r: r[_I["sat_fat_g"]]),
    ("veg min", "veg_min_g", ">=", lambda r: r[_I["veg_g"]]),
)


def _limit(t: config_mod.Targets, attr: str) -> float:
    if attr == "kcal_lo":
        return t.kcal_range()[0]
    if attr == "kcal_hi":
        return t.kcal_range()[1]
    return getattr(t, attr)


class _Problem:
    """Everything about a recipe + eaters that doesn't depend on the packaged choice."""

    def __init__(self, r: Recipe, people, packaged: list[int]):
        self.r, self.people, self.packaged = r, people, packaged
        self.comps = r.components
        self.n = len(self.comps)
        self.g0 = r.grams
        self.P0 = r.per_gram()
        self.K = sum(n * t.kcal for _, n, t in people)              # batch kcal target
        kcal0 = float(self.g0 @ self.P0[:, _I["kcal"]])
        if kcal0 <= 0:
            raise SolveError(f"{r.name}: recipe has no calories")
        self.s0 = self.K / kcal0
        names = r.names
        self.follow = {}                                              # i -> indices it scales with
        for i, c in enumerate(self.comps):
            if c.scales_with:
                ref = [j for j, o in enumerate(self.comps) if o.food == c.scales_with or o.category == c.scales_with]
                self.follow[i] = [j for j in ref if j != i]
        self.names = names
        self.flex = [DEFAULT_FLEX if c.flex is None else c.flex for c in self.comps]

    def solve(self, P, bought: dict):
        """LP for one combo. P: per-gram matrix with the chosen products' rows; bought: i -> grams bought."""
        n, g0, s0, K = self.n, self.g0, self.s0, self.K
        free = [i for i, c in enumerate(self.comps)
                if i not in self.follow and (c.scalable or i in bought)]
        # variables: x[0:n], s, kdev, d[free], slack[rows]
        rows = []   # (coeffs over x (n,), sense, rhs, label, eater, scale for normalizing)
        for name, cnt, t in self.people:
            a = t.kcal / K
            for label, attr, sense, f in _LIMITS:
                lim = _limit(t, attr)
                coef = a * f(P.T)                                    # per-serving value = coef @ x
                rows.append((coef, sense, lim, label, name))
        for i, c in enumerate(self.comps):
            if c.min_g_per_serving > 0:
                coef = np.zeros(n)
                coef[i] = 1.0
                rows.append((coef, ">=", c.min_g_per_serving * K / config_mod.REFERENCE_KCAL,
                             f"{c.food} min g/serving", None))
        nf, m = len(free), len(rows)
        S, KD, D0, SL0 = n, n + 1, n + 2, n + 2 + nf
        nv = SL0 + m
        c_obj = np.zeros(nv)
        c_obj[KD] = KCAL_DEV_WEIGHT
        c_obj[D0:D0 + nf] = 1.0
        c_obj[SL0:] = SLACK_PRICE
        for i in bought:
            c_obj[i] -= USE_UP_CREDIT / (s0 * g0[i])
        A_ub, b_ub, A_eq, b_eq = [], [], [], []
        for k, (coef, sense, lim, *_rest) in enumerate(rows):
            norm = max(abs(lim), 1.0)
            row = np.zeros(nv)
            sign = 1.0 if sense == "<=" else -1.0
            row[:n] = sign * coef / norm
            row[SL0 + k] = -1.0
            A_ub.append(row)
            b_ub.append(sign * lim / norm)
        kc = P[:, _I["kcal"]]
        for sign in (1.0, -1.0):                                      # kdev >= |kcal - K| / K
            row = np.zeros(nv)
            row[:n] = sign * kc / K
            row[KD] = -1.0
            A_ub.append(row)
            b_ub.append(sign)
        for k, i in enumerate(free):                                  # d >= |x - s g0| / (s0 g0)
            for sign in (1.0, -1.0):
                row = np.zeros(nv)
                row[i] = sign / (s0 * g0[i])
                row[S] = -sign / s0
                row[D0 + k] = -1.0
                A_ub.append(row)
                b_ub.append(0.0)
        for i in free:                                                # |x - s g0| <= flex * s g0
            f = self.flex[i]
            lo_f = 0.0 if self.comps[i].optional else 1.0 - f
            for sign, factor in ((1.0, 1.0 + f), (-1.0, lo_f)):      # x <= (1+f) s g0 ; x >= lo_f s g0
                row = np.zeros(nv)
                row[i] = sign / (s0 * g0[i])
                row[S] = -sign * factor / s0 if sign > 0 else factor / s0
                A_ub.append(row)
                b_ub.append(0.0)
        bounds = [(0.0, None)] * nv
        bounds[S] = (SCALE_RANGE[0] * s0, SCALE_RANGE[1] * s0)
        for i, c in enumerate(self.comps):
            if i in self.follow:                                      # x_i = g0_i * sum(x_ref) / sum(g0_ref)
                ref = self.follow[i]
                row = np.zeros(nv)
                row[i] = 1.0
                for j in ref:
                    row[j] = -g0[i] / g0[ref].sum()
                A_eq.append(row)
                b_eq.append(0.0)
            elif i in free:
                bounds[i] = (0.0, bought.get(i))
            else:                                                     # fixed: follows the batch scale
                row = np.zeros(nv)
                row[i] = 1.0
                row[S] = -g0[i]
                A_eq.append(row)
                b_eq.append(0.0)
        res = linprog(c_obj, A_ub=np.array(A_ub), b_ub=np.array(b_ub),
                      A_eq=np.array(A_eq) if A_eq else None, b_eq=np.array(b_eq) if b_eq else None,
                      bounds=bounds, method="highs")
        if res.status != 0:
            return None
        x = np.maximum(res.x[:n], 0.0)
        s = float(res.x[S])
        devs = {self.names[i]: (x[i] - s * g0[i]) / (s * g0[i]) for i in free}   # vs the batch-scaled recipe amount, like flex
        violations = []
        slack = 0.0
        for k, (coef, sense, lim, label, eater) in enumerate(rows):
            val = float(coef @ x)
            margin = (lim - val) if sense == ">=" else (val - lim)
            if margin > FEAS_TOL * max(abs(lim), 1.0):
                violations.append(Violation(label, eater, val, lim, margin))
                slack += margin / max(abs(lim), 1.0)
        return x, s, devs, violations, slack


def _assemble(prob: _Problem, choice, x, s, devs, violations, slack, leftover_weight, continuous) -> Solution:
    packs = []
    for i, (items, grams, cost, _row) in choice.items():
        packs.append(PackChoice(prob.names[i], items, grams, float(min(x[i], grams)), cost))
    cost = sum(p.cost for p in packs)
    cost_term = cost - (1 - leftover_weight) * sum(p.leftover_value for p in packs)
    P = np.array(prob.P0)
    for i, (_items, _g, _c, row) in choice.items():
        P[i] = row
    batch = x @ P
    people = []
    for name, cnt, t in prob.people:
        a = t.kcal / prob.K
        people.append(PersonPlan(name, cnt, a, float(x.sum() * a), Serving(*map(float, batch * a)),
                                 {f: float(g * a) for f, g in zip(prob.names, x)}, t))
    return Solution(recipe=prob.r.name, packs=tuple(packs), grams={f: float(g) for f, g in zip(prob.names, x)},
                    scale=s, ratio_deviation=float(sum(abs(d) for d in devs.values())),
                    max_deviation=float(max((abs(d) for d in devs.values()), default=0.0)),
                    deviations={k: float(v) for k, v in devs.items()}, people=tuple(people), cost=cost,
                    cost_term=cost_term, continuous=tuple(continuous), violations=tuple(violations), slack=slack)


def solve(r: Recipe, eaters: Sequence, candidates: Mapping[str, Sequence] | None = None, *,
          servings: Mapping[str, int] | None = None, max_packs: int = MAX_PACKS,
          leftover_weight: float = LEFTOVER_WEIGHT, db=None) -> Solution | Infeasible:
    """Best packaged combo + continuous amounts for one shared batch of `r`.

    eaters: config.Eater objects (name, servings_per_week, targets). servings: name -> servings of this
    recipe (default each eater's servings_per_week). candidates: packaged component food -> products;
    a packaged component without an entry is solved as "any pack size" (continuous, recipe fdc)."""
    candidates = candidates or {}
    unknown = set(candidates) - set(r.names)
    if unknown:
        raise SolveError(f"candidates for unknown components {sorted(unknown)}")
    people = _eater_list(eaters, servings)
    packaged = [i for i, c in enumerate(r.components) if c.packaged and c.food in candidates]
    continuous = [c.food for c in r.components if c.packaged and c.food not in candidates]
    prob = _Problem(r, people, packaged)
    cache: dict = {}
    per_comp = []
    for i in packaged:
        c = r.components[i]
        ub = SCALE_RANGE[1] * prob.s0 * prob.g0[i] * (1 + prob.flex[i])
        opts = _options(c, candidates[c.food], ub, max_packs, db, cache)
        if not opts:
            raise SolveError(f"{c.food}: no usable candidate (in stock, with a known pack weight)")
        per_comp.append(opts)
    results = []
    for combo in itertools.product(*per_comp):
        choice = dict(zip(packaged, combo))
        P = np.array(prob.P0)
        for i, (_items, _g, _c, row) in choice.items():
            P[i] = row
        out = prob.solve(P, {i: o[1] for i, o in choice.items()})
        if out is None:
            continue
        results.append(_assemble(prob, choice, *out, leftover_weight, continuous))
    if not results:
        raise SolveError(f"{r.name}: the LP failed for every combination (bounds inconsistent?)")
    good = [s for s in results if s.ok]
    if good:
        good.sort(key=lambda s: (round(s.ratio_deviation / DEV_STEP), s.cost_term, s.ratio_deviation, s.cost))
        return dataclasses.replace(good[0], alternatives=tuple(good[1:1 + ALTERNATIVES]))
    results.sort(key=lambda s: (s.slack, s.ratio_deviation, s.cost))
    near = results[0]
    worst = max(near.violations, key=lambda v: v.margin / max(abs(v.limit), 1.0))
    return Infeasible(r.name, worst, near, len(results))


# ---------------------------------------------------------------- CLI

def _cmd(args):
    try:
        cfg = config_mod.load_config()
        recipes = recipe_mod.load_all() if args.recipe == "all" else [recipe_mod.load(args.recipe)]
    except (FileNotFoundError, recipe_mod.RecipeError, config_mod.ConfigError) as e:
        print(f"mealprep solve: {e}", file=sys.stderr)
        return 2
    servings = None
    if args.servings:
        servings = {e.name: args.servings for e in cfg.eaters}
    rc = 0
    for r in recipes:
        try:
            res = solve(r, cfg.eaters, servings=servings)
        except SolveError as e:
            print(f"{r.name}: {e}")
            rc = 1
            continue
        print(res.format())
        print()
        rc = rc or (0 if res.ok else 1)
    return rc


def register(sub):
    p = sub.add_parser("solve", help="check a recipe against the targets (packaged items as any pack size)")
    p.add_argument("recipe", help="name, file stem, path, or 'all'")
    p.add_argument("--servings", type=int, help="servings per eater (default: config servings_per_week)")
    p.set_defaults(func=_cmd)
