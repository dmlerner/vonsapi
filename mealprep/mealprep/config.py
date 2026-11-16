"""Who eats, how many recipes and servings a week, and the per-serving nutrition targets.

    mealprep config             print the resolved targets for every eater (writes the defaults if missing)

From Python (all take an optional `path`, default paths.config_yaml()):
    load_config(path=None) -> Config     read config.yaml; writes the commented defaults if it's missing
    parse_config(data) -> Config         the same from a dict (validates; raises ConfigError)
    Config.recipes                       1 or 2 recipes per week
    Config.eaters -> tuple[Eater]        Eater.name, .servings_per_week, .targets (Targets)
    Targets.kcal_range() -> (lo, hi)     kcal ± kcal_tol

Targets are per serving. The top-level `targets:` block sets the reference values for a
REFERENCE_KCAL (600) serving. Each eater's amounts scale by kcal / 600 (kcal_tol doesn't scale).
Any target key on an eater overrides that eater's value absolutely, without scaling.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import paths

REFERENCE_KCAL = 600
DEFAULT_KCAL_TOL = 0.05
# Reference targets for a REFERENCE_KCAL serving. These scale with the eater's kcal.
REFERENCE = {
    "protein_min": 45.0,
    "protein_aim": 50.0,
    "net_carbs_max": 35.0,
    "fiber_min": 8.0,
    "added_sugar_max": 6.0,
    "sat_fat_max": 10.0,
    "veg_min_g": 150.0,
}
TARGET_KEYS = tuple(REFERENCE) + ("kcal_tol",)
EATER_KEYS = ("name", "kcal", "servings_per_week") + TARGET_KEYS
DEFAULT_TEMPO_PRICE = 12.0       # $ per serving of a meal-kit service like Tempo (stats: money saved)
DEFAULT_TRIAL_EVERY_WEEKS = 2    # every Nth week one recipe is a trial from status: candidate (0 = never)
DEFAULT_PROTEIN_WEIGHTS = {"same_week": 8.0, "last_week": 6.0}   # score penalties, see plan.py protein terms
TOP_KEYS = ("recipes", "eaters", "targets", "equipment", "tempo_price_per_serving", "protein_variety", "trial_every_weeks")

# Kitchen equipment. Recipes name it in step `uses` (oven, stovetop, big skillet, instant_pot, ...).
DEFAULT_EQUIPMENT = ("oven", "stovetop", "rice_cooker", "instant_pot", "grill", "sous_vide")
_ALIASES = {
    "range": "stovetop", "stove": "stovetop", "cooktop": "stovetop", "burner": "stovetop",
    "skillet": "stovetop", "big_skillet": "stovetop", "pan": "stovetop", "big_pan": "stovetop",
    "pot": "stovetop", "big_pot": "stovetop", "saucepan": "stovetop", "stockpot": "stovetop",
    "pressure_cooker": "instant_pot", "multicooker": "instant_pot", "instapot": "instant_pot",
    "ricecooker": "rice_cooker", "bbq": "grill", "barbecue": "grill", "weber": "grill",
    "sousvide": "sous_vide", "circulator": "sous_vide", "immersion_circulator": "sous_vide",
}


def canonical_equipment(name) -> str:
    """'Instant Pot' -> 'instant_pot', 'big skillet' -> 'stovetop', 'sous-vide' -> 'sous_vide'.
    Unknown names come back normalized (lowercase, underscores)."""
    key = "_".join(str(name).strip().lower().replace("-", " ").replace("_", " ").split())
    return _ALIASES.get(key, key)


def missing_equipment(uses, equipment) -> list[str]:
    """Equipment from a step `uses` mapping/iterable that is a known appliance (DEFAULT_EQUIPMENT) and
    not in `equipment`. Cookware we don't track (a blender, ...) never blocks."""
    have = {canonical_equipment(e) for e in equipment}
    need = {canonical_equipment(k) for k in uses}
    return sorted(k for k in need if k in DEFAULT_EQUIPMENT and k not in have)

TEMPLATE = """\
# mealprep config. Targets are per serving.
recipes: 1                  # 1 or 2 recipes per week
eaters:
  - name: Alex
    kcal: 600               # per serving; other amounts scale by kcal / 600
    servings_per_week: 4    # total for the week, across recipes

# Kitchen equipment you have; recipes needing anything else are skipped. Remove what you lack.
equipment: [oven, stovetop, rice_cooker, instant_pot, grill, sous_vide]

# What a meal-kit (e.g. Tempo) prepared serving costs; `mealprep stats` counts savings against it.
# tempo_price_per_serving: 12

# Protein variety: score penalty (per offence) when two recipes in a week share a main protein, and when a
# recipe's main protein was cooked last week. Larger = stricter; 0 = off. (Derived from each recipe's foods.)
# protein_variety:
#   same_week: 8
#   last_week: 6

# Trial slot: every Nth week one recipe is a "trial" drawn from status: candidate recipes (marked NEW in the
# plan, email and phone page). Rate it with `mealprep rate`: it graduates to the library or is retired.
# 0 = never. With recipes: 1 a trial week is the whole week.
# trial_every_weeks: 2

# Optional: change the reference targets (for a 600 kcal serving). Scaled per eater.
# targets:
#   kcal_tol: 0.05
#   protein_min: 45
#   protein_aim: 50
#   net_carbs_max: 35
#   fiber_min: 8
#   added_sugar_max: 6
#   sat_fat_max: 10
#   veg_min_g: 150

# Per-eater overrides are absolute (not scaled), e.g.:
#   - name: Sam
#     kcal: 450
#     servings_per_week: 4
#     protein_min: 35
"""


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Targets:
    kcal: float
    kcal_tol: float
    protein_min: float
    protein_aim: float
    net_carbs_max: float
    fiber_min: float
    added_sugar_max: float
    sat_fat_max: float
    veg_min_g: float

    def kcal_range(self) -> tuple[float, float]:
        return self.kcal * (1 - self.kcal_tol), self.kcal * (1 + self.kcal_tol)


@dataclass(frozen=True)
class Eater:
    name: str
    servings_per_week: int
    targets: Targets


@dataclass(frozen=True)
class Config:
    recipes: int
    eaters: tuple[Eater, ...]
    equipment: tuple[str, ...] = DEFAULT_EQUIPMENT
    tempo_price_per_serving: float = DEFAULT_TEMPO_PRICE
    protein_variety: tuple = tuple(DEFAULT_PROTEIN_WEIGHTS.items())   # (("same_week", w), ("last_week", w))
    trial_every_weeks: int = DEFAULT_TRIAL_EVERY_WEEKS

    @property
    def protein_weights(self) -> dict:
        return dict(self.protein_variety)

    def eater(self, name: str) -> Eater:
        for e in self.eaters:
            if e.name == name:
                return e
        raise KeyError(name)


def _unknown(data: dict, allowed: tuple, where: str) -> None:
    bad = [k for k in data if k not in allowed]
    if bad:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(map(str, bad))}")


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where} must be a number, got {value!r}")
    return float(value)


def _check(t: Targets, where: str) -> Targets:
    if t.kcal <= 0:
        raise ConfigError(f"{where}: kcal must be > 0")
    if not 0 <= t.kcal_tol < 1:
        raise ConfigError(f"{where}: kcal_tol must be in [0, 1)")
    for key in REFERENCE:
        if getattr(t, key) < 0:
            raise ConfigError(f"{where}: {key} must be >= 0")
    if t.protein_aim < t.protein_min:
        raise ConfigError(f"{where}: protein_aim ({t.protein_aim:g}) is below protein_min ({t.protein_min:g})")
    return t


def parse_config(data) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config must be a mapping")
    _unknown(data, TOP_KEYS, "config")

    recipes = data.get("recipes", 1)
    if isinstance(recipes, bool) or recipes not in (1, 2):
        raise ConfigError(f"recipes must be 1 or 2, got {recipes!r}")

    top = data.get("targets") or {}
    if not isinstance(top, dict):
        raise ConfigError("targets must be a mapping")
    _unknown(top, TARGET_KEYS, "targets")
    reference = dict(REFERENCE, kcal_tol=DEFAULT_KCAL_TOL)
    reference.update({k: _number(v, f"targets.{k}") for k, v in top.items()})

    equipment = data.get("equipment", list(DEFAULT_EQUIPMENT))
    if isinstance(equipment, str) or not isinstance(equipment, list) or \
            not all(isinstance(x, str) and x.strip() for x in equipment):
        raise ConfigError("equipment must be a list of names")
    equipment = tuple(dict.fromkeys(canonical_equipment(x) for x in equipment))

    tempo = _number(data.get("tempo_price_per_serving", DEFAULT_TEMPO_PRICE), "tempo_price_per_serving")
    if tempo < 0:
        raise ConfigError("tempo_price_per_serving must be >= 0")

    pv = data.get("protein_variety") or {}
    if not isinstance(pv, dict):
        raise ConfigError("protein_variety must be a mapping")
    _unknown(pv, tuple(DEFAULT_PROTEIN_WEIGHTS), "protein_variety")
    weights = dict(DEFAULT_PROTEIN_WEIGHTS)
    for k, v in pv.items():
        weights[k] = _number(v, f"protein_variety.{k}")
        if weights[k] < 0:
            raise ConfigError(f"protein_variety.{k} must be >= 0")

    trial = data.get("trial_every_weeks", DEFAULT_TRIAL_EVERY_WEEKS)
    if isinstance(trial, bool) or not isinstance(trial, int) or trial < 0:
        raise ConfigError(f"trial_every_weeks must be a whole number >= 0 (0 = no trial slot), got {trial!r}")

    raw = data.get("eaters")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("eaters must be a non-empty list")

    eaters, names = [], set()
    for i, e in enumerate(raw):
        where = f"eaters[{i}]"
        if not isinstance(e, dict):
            raise ConfigError(f"{where} must be a mapping")
        name = e.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{where}: name must be a non-empty string")
        where = f"eater {name!r}"
        if name in names:
            raise ConfigError(f"{where}: duplicate name")
        names.add(name)
        _unknown(e, EATER_KEYS, where)

        kcal = _number(e.get("kcal", REFERENCE_KCAL), f"{where}: kcal")
        servings = e.get("servings_per_week", 4)
        if isinstance(servings, bool) or not isinstance(servings, int) or servings < 1:
            raise ConfigError(f"{where}: servings_per_week must be a whole number >= 1")

        factor = kcal / REFERENCE_KCAL
        values = {k: reference[k] * factor for k in REFERENCE}
        values["kcal_tol"] = reference["kcal_tol"]
        values.update({k: _number(e[k], f"{where}: {k}") for k in TARGET_KEYS if k in e})
        targets = _check(Targets(kcal=kcal, **values), where)
        eaters.append(Eater(name=name, servings_per_week=servings, targets=targets))

    return Config(recipes=recipes, eaters=tuple(eaters), equipment=equipment, tempo_price_per_serving=tempo,
                  protein_variety=tuple(weights.items()), trial_every_weeks=trial)


def load_config(path=None) -> Config:
    p = Path(path) if path else paths.config_yaml()
    if not p.exists():
        paths.ensure(p).write_text(TEMPLATE)
    try:
        data = yaml.safe_load(p.read_text())
    except yaml.YAMLError as e:
        raise ConfigError(f"{p}: {e}") from e
    return parse_config(data)


def _fmt(x: float) -> str:
    return f"{round(x, 1):g}"


def register(subparsers):
    p = subparsers.add_parser("config", help="print the resolved per-serving targets for each eater")
    p.set_defaults(func=_cmd_show)


def _cmd_show(args):
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"mealprep config: {e}", file=sys.stderr)
        return 2
    print(f"{cfg.recipes} recipe(s) per week ({paths.config_yaml()})")
    print("equipment: " + ", ".join(cfg.equipment))
    print(f"trial slot: {'every ' + str(cfg.trial_every_weeks) + ' weeks' if cfg.trial_every_weeks else 'off'}")
    print("protein variety penalties: " + ", ".join(f"{k} {v:g}" for k, v in cfg.protein_variety))
    for e in cfg.eaters:
        t = e.targets
        lo, hi = t.kcal_range()
        print(f"\n{e.name}: {e.servings_per_week} servings/week, scale {_fmt(t.kcal / REFERENCE_KCAL)}x")
        rows = [
            ("kcal", f"{_fmt(t.kcal)} (±{_fmt(t.kcal_tol * 100)}%: {_fmt(lo)}-{_fmt(hi)})"),
            ("protein", f">= {_fmt(t.protein_min)} g, aim {_fmt(t.protein_aim)} g"),
            ("net carbs", f"<= {_fmt(t.net_carbs_max)} g"),
            ("fiber", f">= {_fmt(t.fiber_min)} g"),
            ("added sugar", f"<= {_fmt(t.added_sugar_max)} g"),
            ("sat fat", f"<= {_fmt(t.sat_fat_max)} g"),
            ("veg", f">= {_fmt(t.veg_min_g)} g"),
        ]
        for label, value in rows:
            print(f"  {label:<12} {value}")
    return 0
