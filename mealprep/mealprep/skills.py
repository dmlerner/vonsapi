"""Skill progression: what the user has practiced, what is new or rare, and what to stretch into next.

    mealprep skills                         table of every technique: count, last cooked, status; suggestions
    mealprep skills --mark sear             record a cook session practicing a technique (or a recipe name)
    mealprep skills --mark "Korean beef bowls" --week 2026-11-01

Practiced counts come from cooked sessions in the db (`db.record_cooked`; `mealprep cooked` writes them,
`--mark` is the manual way). One session counts once per technique.

Rules (all tunables below; override in ~/.config/mealprep/skills.yaml):
- Baseline: level 1 techniques are never scored; they only show up in the table and the banner.
- A technique is NEW/RARE when level >= 2 and it was practiced fewer than RARE_COUNT (3) times, or
  not for RARE_WEEKS (10) weeks.
- A new/rare technique is a STRETCH for a recipe when every prerequisite is practiced (a level 1
  prerequisite also counts if the same recipe exercises it) and its level is at most one above the
  highest level practiced so far (never below 2). Otherwise it is LOCKED (a level jump).
- Cadence: the plan score rewards recipes with exactly one stretch about every NEW_MIN_WEEKS to
  NEW_MAX_WEEKS (1 to 2) weeks since the last stretch session (bigger reward once past the max). It
  penalizes a second new technique in the same week (within the recipe or across a pair), a stretch
  sooner than NEW_MIN_WEEKS after the last one, and every locked technique.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import yaml

from . import db, history, paths, techniques as tech_mod

DEFAULTS = {"rare_count": 3, "rare_weeks": 10, "new_min_weeks": 1.0, "new_max_weeks": 2.0}


def settings() -> dict:
    s = dict(DEFAULTS)
    p = paths.home() / "skills.yaml"
    if p.exists():
        s.update({k: v for k, v in (yaml.safe_load(p.read_text()) or {}).items() if k in DEFAULTS})
    return s


@dataclass
class SkillState:
    lib: dict
    counts: dict = field(default_factory=dict)       # technique -> sessions practiced
    last: dict = field(default_factory=dict)         # technique -> latest session week (ISO)
    last_stretch: str | None = None                  # latest session that practiced a level 2+ new/rare technique
    max_level: int = 1
    cfg: dict = field(default_factory=lambda: dict(DEFAULTS))

    def count(self, t: str) -> int:
        return self.counts.get(t, 0)

    def weeks_since(self, t: str, week: str):
        return history.weeks_ago(self.last[t], week) if t in self.last else None

    def is_novel(self, t: str, week: str) -> bool:
        if self.lib[t].level < 2:
            return False
        if self.count(t) < self.cfg["rare_count"]:
            return True
        return self.weeks_since(t, week) > self.cfg["rare_weeks"]

    def status(self, t: str, week: str) -> str:
        if self.lib[t].level < 2:
            return "new" if not self.count(t) else "ok"
        if not self.count(t):
            return "new"
        return "rare" if self.is_novel(t, week) else "ok"

    def classify(self, ids, week: str) -> tuple[list, list]:
        """(stretch, locked) among a recipe's technique ids."""
        ids = [i for i in dict.fromkeys(ids) if i in self.lib]
        stretch, locked = [], []
        for t in ids:
            if not self.is_novel(t, week):
                continue
            tc = self.lib[t]
            prereq_ok = all(self.count(p) > 0 or (p in ids and self.lib[p].level == 1) for p in tc.prerequisites)
            (stretch if prereq_ok and tc.level <= max(self.max_level, 1) + 1 else locked).append(t)
        return stretch, locked

    def weeks_since_stretch(self, week: str) -> float:
        return float("inf") if self.last_stretch is None else history.weeks_ago(self.last_stretch, week)


def load(sessions=None, lib=None, cfg=None) -> SkillState:
    lib = lib or tech_mod.load_all()
    st = SkillState(lib=lib, cfg=cfg or settings())
    sessions = db.cook_sessions() if sessions is None else sessions
    for s in sorted(sessions, key=lambda s: (s["week"], s.get("id", 0))):
        stretched = False
        for t in dict.fromkeys(s["techniques"]):
            if t not in lib:
                continue
            if lib[t].level >= 2 and st.counts.get(t, 0) < st.cfg["rare_count"]:
                stretched = True
            st.counts[t] = st.counts.get(t, 0) + 1
            st.last[t] = max(st.last.get(t, ""), s["week"])
            st.max_level = max(st.max_level, lib[t].level)
        if stretched:
            st.last_stretch = max(st.last_stretch or "", s["week"])
    return st


# ------------------------------------------------------------------ score terms (raw values; weights in plan.py)

def new_skill(r, st: SkillState, week: str) -> float:
    """+1 for a recipe with exactly one stretch technique once NEW_MIN_WEEKS have passed since the last
    stretch; +1.5 once past NEW_MAX_WEEKS."""
    stretch, _ = st.classify(r.techniques, week)
    since = st.weeks_since_stretch(week)
    if len(stretch) != 1 or since < st.cfg["new_min_weeks"]:
        return 0.0
    return 1.5 if since > st.cfg["new_max_weeks"] else 1.0


def overload(r, st: SkillState, week: str) -> float:
    """Negative: more than one stretch technique in the recipe, or a stretch sooner than NEW_MIN_WEEKS."""
    stretch, _ = st.classify(r.techniques, week)
    pen = -float(max(len(stretch) - 1, 0))
    if stretch and st.weeks_since_stretch(week) < st.cfg["new_min_weeks"]:
        pen -= 0.5 * len(stretch)
    return pen


def jump(r, st: SkillState, week: str) -> float:
    """Negative: one per locked technique (unpracticed prerequisite or a level jump)."""
    return -float(len(st.classify(r.techniques, week)[1]))


def pair_overload(a, b, st: SkillState, week: str) -> float:
    """Negative when two recipes in one week carry different stretch techniques."""
    sa, sb = st.classify(a.techniques, week)[0], st.classify(b.techniques, week)[0]
    return -float(len(set(sa) | set(sb)) - 1) if sa and sb else 0.0


def banner_ids(recipes, st: SkillState | None = None, week: str | None = None) -> list:
    """Technique ids used by the recipes' steps that are new or rare for the user (level 2+; the site banner default)."""
    st = st or load()
    week = week or history.next_cook_day().isoformat()
    used = list(dict.fromkeys(s.technique for r in recipes for s in r.steps if s.technique))
    return [t for t in used if t in st.lib and st.is_novel(t, week)]


# ------------------------------------------------------------------ cli

def suggest(st: SkillState, week: str, recipes=(), limit=3) -> list:
    """Next techniques to stretch into: novel, prerequisites practiced, level allowed; easiest and least
    practiced first. Each: (id, [recipes that would make it the only stretch])."""
    out = []
    for t, tc in st.lib.items():
        if tc.level < 2 or not st.is_novel(t, week):
            continue
        if all(st.count(p) > 0 or st.lib[p].level == 1 for p in tc.prerequisites) and tc.level <= max(st.max_level, 1) + 1:
            out.append(t)
    having = {t: [r.name for r in recipes if t in r.techniques and st.classify(r.techniques, week) == ([t], [])]
              for t in out}
    out.sort(key=lambda t: (not having[t], st.lib[t].level, st.count(t), t))   # ones a recipe can teach first
    return [(t, having[t]) for t in out[:limit]]


def format_skills(st: SkillState, week: str, recipes=()) -> str:
    L = [f"{'technique':<22}{'lvl':>3} {'category':<8}{'times':>6}  {'last':<11}status"]
    for t, tc in sorted(st.lib.items(), key=lambda kv: (kv[1].level, kv[1].category, kv[0])):
        L.append(f"{t:<22}{tc.level:>3} {tc.category:<8}{st.count(t):>6}  {st.last.get(t, '-'):<11}{st.status(t, week)}")
    since = st.weeks_since_stretch(week)
    L.append("")
    L.append("last stretch: " + ("never" if since == float("inf") else f"{st.last_stretch} ({since:.0f} weeks ago)")
             + f"; aiming for one new technique every {st.cfg['new_min_weeks']:g}-{st.cfg['new_max_weeks']:g} weeks")
    sug = suggest(st, week, recipes)
    L.append("suggested next: " + ("none" if not sug else ""))
    for t, rs in sug:
        L.append(f"  {t} (level {st.lib[t].level}): " + (", ".join(rs) if rs else "no recipe has it as its only new technique yet"))
    return "\n".join(L)


def _resolve_marks(marks, recipes) -> tuple[list, list, list]:
    """(technique ids, recipe names, unknown) from a mix of technique ids and recipe names."""
    from . import plan as plan_mod
    lib = tech_mod.load_all()
    techs, names, bad = [], [], []
    for m in marks:
        if m in lib:
            techs.append(m)
            continue
        r = next((r for r in recipes if r.name.lower() == m.lower() or plan_mod._slug(r.name) == plan_mod._slug(m)), None)
        if r is None:
            bad.append(m)
        else:
            names.append(r.name)
            techs.extend(r.techniques)
    return list(dict.fromkeys(techs)), names, bad


def _cmd(args):
    from . import recipe as recipe_mod
    try:
        recipes = recipe_mod.load_all()
    except (recipe_mod.RecipeError, FileNotFoundError) as e:      # e.g. no FDC db yet: skills still work, minus recipes
        print(f"mealprep skills: recipes unavailable ({e}); recipe suggestions and --mark <recipe> are off")
        recipes = []
    week = args.week or dt.date.today().isoformat()
    if args.mark:
        techs, names, bad = _resolve_marks(args.mark, recipes)
        if bad:
            print(f"mealprep skills: not a technique or recipe: {', '.join(bad)}")
            return 1
        db.record_cooked(week, names, techniques=techs)
        print(f"recorded {week}: {', '.join(techs) or 'no techniques'}")
    print(format_skills(load(), week, recipes))
    return 0


def register(sub):
    p = sub.add_parser("skills", help="techniques practiced, how often, last time, and what to stretch into next")
    p.add_argument("--mark", nargs="+", metavar="TECHNIQUE_OR_RECIPE", help="record a cook session practicing these")
    p.add_argument("--week", help="session date YYYY-MM-DD (default: today)")
    p.set_defaults(func=_cmd)
