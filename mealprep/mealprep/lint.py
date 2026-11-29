"""Quality lint for recipes (candidates and library): reheat/keep rules, hands-on time, equipment, step coverage.

    mealprep lint [recipe ...] [--dir D] [--all]     lint recipes (default: every recipe in recipes/, incl. candidates)

Called by generate.evaluate through the hook `checks(recipe, library, cfg) -> list[str]`: returns only the
rules whose severity is "reject". Rules set to "warn" come from `warnings(recipe, library, cfg)` (printed by
the CLI and not blocking). `lint(recipe, cfg) -> Findings(rejects, warns)` gives both.

Rules (name: what it flags; default severity):
    fish_keeps       fish/shrimp main protein with keeps_days > max_fish_keeps_days (2).         reject
                     (the planner eats shortest-keeping recipes first, so a 2-day fish recipe is cooked-last/eaten-first)
    crisp            steps that rely on staying crisp (fried, breaded, battered, crispy, crunchy) unless the
                     recipe is tagged `crisp-ok` (it has been checked to reheat well).               reject
    hands_on         total hands-on minutes over max_hands_on_minutes (75).                          reject
    equipment        a step `uses:` key, or an appliance named in step text, that the cook lacks
                     (config `equipment`; untracked cookware like a blender never blocks).          reject
    unused_component a component no step mentions as {food}.                                         reject
    no_steps         no steps at all (nothing to check or cook from).                                warn
    unlisted_food    a step names a common food/seasoning that is not a component (bare word).       warn
    unseasoned_veg   a vegetable (category veg) or starchy carb (potato, sweet potato, rice, quinoa, barley)
                     that no step seasons: some step must mention it (as {food}, or as a group phrase such as
                     "the vegetables"/"everything") AND name a real seasoning component (spice, herb, garlic/
                     ginger/shallot/scallion/chili, lemon/lime/vinegar, or a sauce/condiment). Salt, pepper, oil,
                     butter, sugar, stock and water do not count. Aromatic/herb/tomato-product/legume "veg"
                     (onion, garlic, cilantro, canned tomatoes, salsa, beans, lentils) are exempt.   reject

Settings (defaults in DEFAULTS), merged in this order: DEFAULTS < `~/.config/mealprep/lint.yaml` (under
MEALPREP_HOME) < `lint:` on cfg (a `cfg.lint` mapping, or `cfg["lint"]` if cfg is a dict; config.py does not
carry one yet). Keys:
    max_hands_on_minutes: 75          max_fish_keeps_days: 2
    severity: {rule: reject|warn|off}   e.g. severity: {crisp: warn, unlisted_food: off}
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import config as config_mod, paths, protein as protein_mod

DEFAULTS = {
    "max_hands_on_minutes": 75,
    "max_fish_keeps_days": 2,
    "severity": {"fish_keeps": "reject", "crisp": "reject", "hands_on": "reject", "equipment": "reject",
                 "unused_component": "reject", "no_steps": "warn", "unlisted_food": "warn",
                 "unseasoned_veg": "reject"},
}
SEVERITIES = ("reject", "warn", "off")
CRISP_TAG = "crisp-ok"
CRISP_RE = re.compile(r"\b(deep[- ]fr(?:y|ied|ying)|(?<!stir-)(?<!stir )fried|breaded|battered|tempura|crispy|crunchy)\b", re.I)
# Appliances named in text -> canonical equipment name (None = something we never track, always unavailable).
APPLIANCE_TEXT = (
    (r"\bair[- ]fr(?:yer|y)\b", "air_fryer"), (r"\bslow[- ]cooker\b|\bcrock[- ]?pot\b", "slow_cooker"),
    (r"\bsmoker\b", "smoker"), (r"\bdeep[- ]fryer\b", "deep_fryer"), (r"\bdehydrator\b", "dehydrator"),
    (r"\bsous[- ]vide\b", "sous_vide"), (r"\binstant pot\b|\bpressure cooker\b", "instant_pot"),
    (r"\brice cooker\b", "rice_cooker"), (r"\bgrill(?:ed|ing)?\b(?! pan)", "grill"),
    (r"\boven\b|\bbroil(?:er)?\b", "oven"),
)
# Bare-word foods checked by unlisted_food (kept short and unambiguous; salt, pepper and water never count).
COMMON_FOODS = ("garlic", "onion", "ginger", "cumin", "paprika", "oregano", "cilantro", "parsley", "soy sauce",
                "lemon", "lime", "honey", "vinegar", "butter", "cheese", "tomato", "chili powder", "cinnamon",
                "coriander", "turmeric", "thyme", "rosemary", "basil", "mustard", "sesame", "coconut milk")
_FISH = ("fish", "shrimp")

# unseasoned_veg: what counts as a seasoning component (matched on the food name; salt/pepper/oil never match).
SEASONING_RE = re.compile(
    r"\b(cumin|paprika|chili powder|chile powder|chili-garlic|chili sauce|cayenne|turmeric|curry|cinnamon|cloves?|allspice|"
    r"coriander|cardamom|nutmeg|pepper flakes|chipotle|dried chili|hot chili|hot pepper|oregano|thyme|rosemary|sage|"
    r"basil|parsley|cilantro|dill|mint|tarragon|marjoram|bay leaf|italian seasoning|adobo|sazon|taco seasoning|"
    r"seasoning|za'?atar|garam|caraway|fennel|mustard|garlic|ginger|shallots?|scallions?|green onions?|jalapeno|"
    r"serrano|poblano|lemon|lime|vinegar|soy sauce|tamari|fish sauce|hoisin|oyster sauce|sriracha|hot sauce|"
    r"worcestershire|salsa|tahini|miso|harissa|pesto|chimichurri|tomato paste|ketchup|bbq|barbecue|teriyaki|"
    r"gochujang|sambal|curry paste|sesame)\b", re.I)
NOT_SEASONING_RE = re.compile(r"\b(oil|butter|broth|stock)\b", re.I)   # sesame oil, vegetable stock: not seasonings
# Checked "veg" are skipped when they are themselves aromatics/herbs/tomato products (they season, or are sauce).
EXEMPT_VEG_RE = re.compile(r"\b(onions?|garlic|ginger|shallots?|scallions?|green onions?|jalapeno|poblano|chili|chile|"
                           r"peppers? (?:hot|dried)|basil|cilantro|coriander|parsley|dill|mint|tomato(?:es)?|marinara|"
                           r"salsa|olives?|avocado)\b", re.I)
STARCH_RE = re.compile(r"\b(potato(?:es)?|sweet potato(?:es)?|yams?|rice|quinoa|barley|farro|couscous|pasta)\b", re.I)
GROUP_VEG_RE = re.compile(r"\b(veg|vegs|veggies?|vegetables?|greens)\b", re.I)
GROUP_ALL_RE = re.compile(r"\b(everything|all (?:of )?the (?:ingredients|above)|the (?:mixture|rest))\b", re.I)


def is_seasoning(food: str) -> bool:
    return bool(SEASONING_RE.search(food)) and not NOT_SEASONING_RE.search(food)


def needs_seasoning(c) -> bool:
    """A veg or starchy-carb component that must be seasoned by some step."""
    if c.category == "veg":
        return not EXEMPT_VEG_RE.search(c.food) and not is_seasoning(c.food)
    return c.category == "carb" and bool(STARCH_RE.search(c.food))


def unseasoned(r) -> list:
    """Foods (needs_seasoning components) that no step both mentions and seasons."""
    seasonings = {c.food for c in r.components if is_seasoning(c.food) and not needs_seasoning(c)}
    out = []
    for c in r.components:
        if not needs_seasoning(c):
            continue
        ok = False
        for st in r.steps:
            refs = _refs(st.do)
            plain = _strip_refs(st.do)
            mentioned = c.food in refs or (c.category == "veg" and GROUP_VEG_RE.search(plain)) or GROUP_ALL_RE.search(plain)
            if mentioned and (refs & seasonings):
                ok = True
                break
        if not ok:
            out.append(c.food)
    return out


@dataclass
class Findings:
    rejects: list = field(default_factory=list)
    warns: list = field(default_factory=list)

    def add(self, severity: str, msg: str):
        if severity == "reject":
            self.rejects.append(msg)
        elif severity == "warn":
            self.warns.append(msg)


def settings(cfg=None) -> dict:
    out = {**DEFAULTS, "severity": dict(DEFAULTS["severity"])}

    def merge(extra):
        if not isinstance(extra, dict):
            return
        for k, v in extra.items():
            if k == "severity" and isinstance(v, dict):
                for rule, sev in v.items():
                    if sev not in SEVERITIES:
                        raise ValueError(f"lint severity for {rule!r} must be one of {SEVERITIES} (got {sev!r})")
                    out["severity"][rule] = sev
            elif k in DEFAULTS:
                out[k] = v
            else:
                raise ValueError(f"unknown lint setting {k!r} (have {sorted(DEFAULTS)})")

    f = paths.home() / "lint.yaml"
    if f.exists():
        merge(yaml.safe_load(f.read_text()) or {})
    merge(cfg.get("lint") if isinstance(cfg, dict) else getattr(cfg, "lint", None))
    return out


def _equipment(cfg) -> set:
    eq = cfg.get("equipment") if isinstance(cfg, dict) else getattr(cfg, "equipment", None)
    return {config_mod.canonical_equipment(e) for e in (eq or config_mod.DEFAULT_EQUIPMENT)}


def _refs(text: str) -> set:
    return set(re.findall(r"\{([^{}]*)\}", text))


def _strip_refs(text: str) -> str:
    return re.sub(r"\{[^{}]*\}", " ", text)


def lint(r, cfg=None) -> Findings:
    s, sev, out = settings(cfg), None, Findings()
    sev = s["severity"]

    def emit(rule, msg):
        out.add(sev.get(rule, "reject"), f"lint/{rule}: {msg}")

    main = protein_mod.main_protein(r)
    if main in _FISH and r.keeps_days > s["max_fish_keeps_days"]:
        emit("fish_keeps", f"{main} recipe has keeps_days {r.keeps_days}; fish/shrimp keep at most "
                           f"{s['max_fish_keeps_days']} days (set keeps_days accordingly; the plan eats it first)")

    if not r.steps:
        emit("no_steps", "recipe has no steps")
        return out

    if CRISP_TAG not in r.tags:
        for st in r.steps:
            m = CRISP_RE.search(_strip_refs(st.do))
            if m:
                emit("crisp", f"step {st.id!r} relies on '{m.group(0)}', which won't survive reheating "
                              f"(tag the recipe '{CRISP_TAG}' if it does)")

    hands = sum(st.hands_on for st in r.steps)
    if hands > s["max_hands_on_minutes"]:
        emit("hands_on", f"{hands:g} hands-on minutes exceeds {s['max_hands_on_minutes']}")

    have = _equipment(cfg)
    for st in r.steps:
        missing = {config_mod.canonical_equipment(k) for k in st.uses} - have
        text = _strip_refs(st.do)
        for pat, eq in APPLIANCE_TEXT:
            if re.search(pat, text, re.I) and eq not in have:
                missing.add(eq)
        if missing:
            emit("equipment", f"step {st.id!r} needs {sorted(missing)}, which isn't in your equipment {sorted(have)}")

    referenced = set().union(*(_refs(st.do) for st in r.steps))
    for c in r.components:
        if c.food not in referenced:
            emit("unused_component", f"component '{c.food}' is not referenced by any step as {{{c.food}}}")

    bare = unseasoned(r)
    if bare:
        emit("unseasoned_veg", f"no step seasons {', '.join(bare)} (name spices/herbs/aromatics/acid with amounts as "
                               f"components and in the step that seasons it; salt, pepper and oil alone don't count)")

    names = " ".join(c.food.lower() for c in r.components)
    for st in r.steps:
        text = _strip_refs(st.do).lower()
        for food in COMMON_FOODS:
            if re.search(rf"\b{re.escape(food)}s?\b", text) and food not in names and food.split()[0] not in names:
                emit("unlisted_food", f"step {st.id!r} mentions '{food}' but no component has it")
    return out


def checks(recipe, library, cfg) -> list:
    """generate.evaluate hook: reject-severity findings only."""
    return lint(recipe, cfg).rejects


def warnings(recipe, library, cfg) -> list:
    return lint(recipe, cfg).warns


def register(subparsers):
    p = subparsers.add_parser("lint", help="quality-lint recipes (keeps, crispness, hands-on time, equipment)")
    p.add_argument("recipes", nargs="*", help="recipe names or paths (default: all, including candidates)")
    p.set_defaults(func=_cmd)


def _cmd(args) -> int:
    from . import recipe as recipe_mod
    cfg = config_mod.load_config()
    rs = [recipe_mod.load(n) for n in args.recipes] if args.recipes else recipe_mod.load_all(include_unplanned=True)
    bad = 0
    for r in rs:
        f = lint(r, cfg)
        bad += bool(f.rejects)
        for m in f.rejects:
            print(f"{r.name}: REJECT {m}")
        for m in f.warns:
            print(f"{r.name}: warn {m}")
    print(f"{len(rs)} recipes, {bad} with rejects")
    return 1 if bad else 0
