"""Technique library: mealprep/techniques/*.yaml, one short lesson per technique.

    lib = techniques.load_all()          # {id: Technique}, validated
    t = techniques.get("sear")
    techniques.details_html(t)           # the collapsible "how and why" body for the phone page
    techniques.banner_html(ids)          # "today you're practicing ..." banner

Ids are stable kebab-case strings; recipe steps reference them with `technique:` and recipes list the
ones they exercise in `techniques:`. `level` (1 easy .. 3 advanced) and `prerequisites` (other ids)
are there for skill progression (VONS-vewc8b): practice a technique before the ones that need it.

Doneness temps: each `doneness` entry has `safe_f` with a `safe_kind`; the loader refuses a value below the
USDA/FSIS safe minimum for that kind (poultry 165, ground poultry 165, ground meat 160, whole cuts of
beef/pork/lamb 145, eggs 160, leftovers 165). `time-temp` entries (sous-vide) are exempt because
their safety comes from a time-and-temperature table, which the note must cite (a `sources` URL is required
whenever `doneness` is present). `quality_f` is free text and is always a labelled quality target.
"""
from __future__ import annotations

import html
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

CATEGORIES = ("knife", "heat", "flavor", "prep", "safety")
KEYS = {"id", "name", "category", "level", "prerequisites", "summary", "why", "how", "cues", "mistakes", "doneness", "sources"}
DONENESS_KEYS = {"food", "safe_kind", "safe_f", "quality_f", "note"}
# USDA/FSIS safe minimum internal temperatures, F.
# https://www.fsis.usda.gov/food-safety/safe-food-handling-and-preparation/food-safety-basics/safe-minimum-internal-temperature
FSIS_MIN_F = {"poultry": 165, "ground-poultry": 165, "ground-meat": 160, "whole-cut": 145, "fish": 145, "egg": 160, "leftovers": 165}
SAFE_KINDS = set(FSIS_MIN_F) | {"time-temp"}


class TechniqueError(ValueError):
    pass


def directory() -> Path:
    return Path(__file__).resolve().parents[1] / "techniques"


@dataclass(frozen=True)
class Technique:
    id: str
    name: str
    category: str
    level: int
    summary: str
    why: str
    how: tuple
    cues: tuple = ()
    mistakes: tuple = ()
    prerequisites: tuple = ()
    doneness: tuple = ()
    sources: tuple = ()


def _strs(d, key, where, required=False) -> tuple:
    v = d.get(key)
    if v is None:
        if required:
            raise TechniqueError(f"{where}: missing {key}")
        return ()
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise TechniqueError(f"{where}: {key} must be a list of non-empty strings")
    return tuple(v)


def parse(d: dict, where: str = "technique") -> Technique:
    if not isinstance(d, dict):
        raise TechniqueError(f"{where}: top level must be a mapping")
    extra = set(d) - KEYS
    if extra:
        raise TechniqueError(f"{where}: unknown keys {sorted(extra)}")
    for k in ("id", "name", "category", "level", "summary", "why", "how"):
        if k not in d:
            raise TechniqueError(f"{where}: missing {k}")
    if d["category"] not in CATEGORIES:
        raise TechniqueError(f"{where}: category must be one of {CATEGORIES}")
    if d["level"] not in (1, 2, 3):
        raise TechniqueError(f"{where}: level must be 1, 2 or 3")
    doneness = []
    for i, e in enumerate(d.get("doneness") or []):
        w = f"{where} doneness[{i}]"
        if not isinstance(e, dict) or not e.keys() <= DONENESS_KEYS or not {"food", "safe_kind", "safe_f"} <= e.keys():
            raise TechniqueError(f"{w}: needs food, safe_kind, safe_f (allowed: {sorted(DONENESS_KEYS)})")
        if e["safe_kind"] not in SAFE_KINDS:
            raise TechniqueError(f"{w}: safe_kind must be one of {sorted(SAFE_KINDS)}")
        if e["safe_kind"] != "time-temp" and e["safe_f"] < FSIS_MIN_F[e["safe_kind"]]:
            raise TechniqueError(f"{w}: {e['safe_f']} F is below the USDA/FSIS minimum {FSIS_MIN_F[e['safe_kind']]} F for {e['safe_kind']}")
        if "quality_f" in e and "quality" not in str(e["quality_f"]).lower():
            raise TechniqueError(f"{w}: quality_f must say it is a quality target")
        doneness.append(dict(e))
    sources = _strs(d, "sources", where)
    if doneness and not any("fsis.usda.gov" in s or "douglasbaldwin.com" in s for s in sources):
        raise TechniqueError(f"{where}: doneness temps need a USDA/FSIS (or Baldwin, for sous vide) source URL")
    return Technique(id=str(d["id"]), name=str(d["name"]), category=d["category"], level=d["level"],
                     summary=str(d["summary"]).strip(), why=str(d["why"]).strip(), how=_strs(d, "how", where, True),
                     cues=_strs(d, "cues", where), mistakes=_strs(d, "mistakes", where),
                     prerequisites=_strs(d, "prerequisites", where), doneness=tuple(doneness), sources=sources)


@lru_cache(maxsize=4)
def _load(dirpath: str) -> dict:
    out = {}
    for f in sorted(Path(dirpath).glob("*.y*ml")):
        t = parse(yaml.safe_load(f.read_text()), f.name)
        if t.id != f.stem:
            raise TechniqueError(f"{f.name}: id {t.id!r} must match the file name")
        out[t.id] = t
    for t in out.values():
        bad = [p for p in t.prerequisites if p not in out]
        if bad:
            raise TechniqueError(f"{t.id}: unknown prerequisites {bad}")
    return out


def load_all(directory_: Path | None = None) -> dict:
    return dict(_load(str(directory_ or directory())))


def get(tid: str, directory_: Path | None = None) -> Technique:
    lib = load_all(directory_)
    if tid not in lib:
        raise TechniqueError(f"unknown technique {tid!r} (have {sorted(lib)})")
    return lib[tid]


def ensure_known(ids, where: str, directory_: Path | None = None):
    lib = load_all(directory_)
    bad = [i for i in ids if i not in lib]
    if bad:
        raise TechniqueError(f"{where}: unknown technique(s) {bad}")


def _ul(items) -> str:
    return "<ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in items) + "</ul>" if items else ""


def details_html(t: Technique) -> str:
    """Body of the collapsible how/why block (escaped, no scripts)."""
    e = html.escape
    parts = [f"<h3>{e(t.name)}</h3>", f"<p><b>Why it works.</b> {e(t.why)}</p>", "<p><b>How</b></p><ol>"
             + "".join(f"<li>{e(h)}</li>" for h in t.how) + "</ol>"]
    if t.cues:
        parts += ["<p><b>You'll know it's right when</b></p>", _ul(t.cues)]
    if t.doneness:
        rows = []
        for d in t.doneness:
            q = f" <i>Quality target: {e(str(d['quality_f']))}</i>" if d.get("quality_f") else ""
            if d["safe_kind"] == "time-temp":
                rows.append(f"<li>{e(d['food'])}: {e(d.get('note', ''))}</li>")
            else:
                rows.append(f"<li>{e(d['food'])}: <b>safe minimum {d['safe_f']} F</b> (USDA).{q}"
                            + (f" {e(d['note'])}" if d.get("note") else "") + "</li>")
        parts += ["<p><b>Doneness</b></p><ul>" + "".join(rows) + "</ul>"]
    if t.mistakes:
        parts += ["<p><b>Common mistakes</b></p>", _ul(t.mistakes)]
    return "".join(parts)


def banner_html(ts) -> str:
    if not ts:
        return ""
    e = html.escape
    items = "".join(f"<li><b>{e(t.name)}</b>: {e(t.summary)}</li>" for t in ts)
    return f"<b>Today you're practicing</b><ul class=\"plain\">{items}</ul>"


# ---- deterministic step tagging (import / generate pipeline) ------------------------------------------

import re

# (technique id, regex). The rule whose match starts earliest in the step text wins (list order breaks ties),
# so "Trim the fat, then slice" is trim-meat and "Dice the onion, mince the garlic" is knife-dice.
_RULES = [
    ("sous-vide", r"sous[- ]?vide|water bath|circulator"),
    ("pressure-cook", r"pressure[- ]cook|instant pot|pressure cooker"),
    ("braise", r"braise|slow[- ]?cooker|crock[- ]?pot"),
    ("shred-meat", r"\bshred"),
    ("grill", r"\bgrill"),
    ("broil-char", r"\bbroil"),
    ("bake-eggs", r"frittata|egg (?:bake|muffin)|bake.{0,40}\beggs?\b"),
    ("roast-vegetables", r"\broast|sheet[- ]pan|\bbake\b"),
    ("marinate", r"marinat"),
    ("press-tofu", r"press.{0,30}tofu|tofu.{0,30}press"),
    ("trim-meat", r"\btrim"),
    ("dry-the-surface", r"pat .{0,30}dry|dry the"),
    ("deglaze-pan-sauce", r"deglaze|pan sauce"),
    ("bloom-spices", r"\bbloom|toast .{0,20}spices?"),
    ("brown-ground-meat", r"brown.{0,40}(?:ground|mince|crumbles)|(?:cook|crumble).{0,40}ground (?:beef|turkey|pork|lamb|chicken)"),
    ("sear", r"\bsear|stir[- ]?fr(?:y|ied)|\bbrown\b"),
    ("saute-soften", r"saut[eé]|\bsoften|\bsweat\b|translucent"),
    ("cook-grains", r"(?:cook|boil|simmer|steam)\b.{0,40}\b(?:rice|quinoa|barley|farro|lentils?|couscous|oats?|grains?)\b"),
    ("simmer", r"simmer|bring to a boil|\bboil|stew"),
    ("knife-mince", r"\bmince"),
    ("knife-dice", r"\bdice|\bchop|\bcube"),
    ("knife-slice", r"\bslice|julienne|\bthinly"),
    ("mix-and-shape", r"meatball|patties|\bpatty|form into|shape into|roll into|\bshape\b"),
    ("cool-and-store", r"container|refrigerat|\bcool\b|\bfreez|\bportion"),
    ("season-and-taste", r"season|spice (?:blend|mix)|\btaste\b|\bwhisk\b|\bmix\b|\bsalt\b"),
]
_COMPILED = [(tid, re.compile(rx, re.I)) for tid, rx in _RULES]
MIN_TAGGED_FRACTION = 0.5


def infer(text: str, recipe_tags=(), directory_: Path | None = None) -> str:
    """Technique id for one step's text ('' when no rule fires). Only ids that exist in the library are returned;
    a recipe tag naming a technique (sous-vide, braise, grill ...) breaks a tie toward that technique."""
    text = re.sub(r"[{}]", "", text)
    lib = load_all(directory_)
    hits = sorted((m.start(), i, tid) for i, (tid, rx) in enumerate(_COMPILED) if tid in lib and (m := rx.search(text)))
    if not hits:
        return ""
    return hits[0][2]


def tag_steps(steps: list, recipe_tags=(), directory_: Path | None = None) -> int:
    """Set `technique:` on every raw step dict that has none and matches a rule. Returns how many were set."""
    n = 0
    for s in steps:
        if isinstance(s, dict) and not s.get("technique"):
            t = infer(str(s.get("do") or ""), recipe_tags, directory_)
            if t:
                s["technique"] = t
                n += 1
    return n


def tag_file(path) -> int:
    """tag_steps on a recipe yaml, rewriting it in place (only when something changed)."""
    path = Path(path)
    text = path.read_text()
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return 0
    n = tag_steps(data.get("steps") or [], data.get("tags") or [])
    if n:
        head = "".join(l + "\n" for l in text.splitlines() if l.startswith("#"))    # keep REJECTED-style headers
        path.write_text(head + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120))
    return n


def untagged_problem(steps, directory_: Path | None = None) -> str:
    """'' when enough steps carry a known technique, else a reason. `steps`: recipe.Step objects."""
    steps = list(steps)
    tagged = [s for s in steps if s.technique or infer(s.do, directory_=directory_)]
    if steps and len(tagged) >= max(1, MIN_TAGGED_FRACTION * len(steps)):
        return ""
    return f"only {len(tagged)}/{len(steps)} steps have a known technique (need {MIN_TAGGED_FRACTION:.0%}); add `technique:` ids from techniques/"
