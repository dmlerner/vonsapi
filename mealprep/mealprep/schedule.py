"""Cook-day scheduler: interleave the steps of one or two recipes for a single cook.

    mealprep schedule <recipe> [<recipe>]     print the timeline

For the phone page:
    tl = schedule.schedule([recipe_a, recipe_b])    # -> Timeline
    tl.entries     # linear list of Entry, sorted by start (minute from cook start)
    tl.total_minutes, tl.clashes (always empty for a built timeline)

Model: a step needs the cook for its first `hands_on` minutes, then runs unattended for the rest
of `minutes` (passive). One cook, so hands-on phases never overlap. `uses` maps equipment to a
value: `oven` is shared only at the same temperature (two temps at once is a clash); any other
item (big skillet, big pot) is exclusive for the whole step. Heuristic list scheduling: whenever
the cook is free, start the ready step with the most passive time (so long passive steps get
going first and other work fills their gaps), then the longest total. A cleanup entry is added
for each exclusive item after its last use; cleanups only fill otherwise idle cook time.

Equipment (names normalized by config.canonical_equipment):
  grill        outdoors, so the cook is there the whole step (hands_on = minutes); a ~10 min passive
               preheat step (lighting it takes 1 min) comes first.
  sous_vide    a bath preheat step (~25 min, 2 min hands-on) comes first; the step then holds the bath
               for its whole duration, passive after `hands_on`.
  instant_pot  `minutes` is the cook time under pressure only. A step with `release: natural|quick`
               gets ~10 min pressurize plus the release time (natural 15 min, quick 2 min) added as
               passive time (hands_on unchanged). A saute step (no `release`) adds nothing.
"""
from dataclasses import dataclass, field

from . import recipe as recipe_mod
from .config import canonical_equipment

SHARED = {"oven"}          # shareable when the value (temperature) matches
CLEANUP_MINUTES = 3.0
# equipment -> (preheat total minutes, hands-on minutes of the preheat step, preheat wording)
PREHEAT = {"grill": (10.0, 1.0, "Light the grill and preheat it"),
           "sous_vide": (25.0, 2.0, "Fill the sous vide bath and preheat it")}
PRESSURE_UP = 10.0
RELEASE_MINUTES = {"natural": 15.0, "quick": 2.0}


@dataclass(frozen=True)
class Timer:
    label: str
    minutes: float
    start: float           # minute at which to tap "start timer"


@dataclass(frozen=True)
class Entry:
    start: float
    end: float             # when the step is completely finished (hands-on + passive)
    id: str                # "<recipe>:<step id>"
    recipe: str
    do: str
    hands_on: float
    passive: float
    timers: tuple = ()
    equipment: dict = field(default_factory=dict)
    kind: str = "step"     # "step" or "cleanup"

    @property
    def hands_end(self) -> float:
        return self.start + self.hands_on


@dataclass(frozen=True)
class Timeline:
    entries: tuple
    total_minutes: float
    clashes: tuple = ()


class ScheduleError(ValueError):
    pass


def _conflict(uses_a: dict, uses_b: dict) -> bool:
    for k, v in uses_a.items():
        if k in uses_b and not (k in SHARED and uses_b[k] == v):
            return True
    return False


def _expand(r) -> list:
    """Steps of one recipe as item dicts, with equipment effects (preheat, pressure time, grill attention)."""
    out, pre = [], {}
    for s in r.steps:
        uses = {canonical_equipment(k) if canonical_equipment(k) in ("grill", "sous_vide", "instant_pot", "oven",
                                                                      "rice_cooker") else k: v
                for k, v in s.uses.items()}
        minutes, hands, after = s.minutes, s.hands_on, [f"{r.name}:{a}" for a in s.after]
        if "grill" in uses:
            hands = minutes             # outdoors, tending the food
        if "instant_pot" in uses and s.release:
            minutes += PRESSURE_UP + RELEASE_MINUTES[s.release]
        for eq in ("grill", "sous_vide"):
            if eq not in uses:
                continue
            key = (eq, uses[eq])
            if key not in pre:
                total, h, text = PREHEAT[eq]
                pid = f"{r.name}:preheat-{eq.replace('_', '-')}" + ("" if len(pre) == 0 else f"-{len(pre)}")
                label = text + (f" to {uses[eq]}" if uses[eq] not in (1, True, None) else "")
                pre[key] = pid
                out.append(dict(id=pid, recipe=r.name, do=label, minutes=total, hands=h, after=[],
                                uses={eq: uses[eq]}, kind="step", label=f"preheat {eq.replace('_', ' ')}"))
            after.append(pre[key])
        out.append(dict(id=f"{r.name}:{s.id}", recipe=r.name, do=s.do, minutes=minutes, hands=hands,
                        after=after, uses=uses, kind="step", label=s.id))
    return out


def _items(recipes) -> list:
    """Flatten to dicts with namespaced ids."""
    names = [r.name for r in recipes]
    if len(set(names)) != len(names):
        raise ScheduleError(f"recipes must be distinct, got {names}")
    out = []
    for r in recipes:
        out.extend(_expand(r))
    # cleanup per exclusive item, after its last user (in dependency order, approximated by the
    # users of that item in this recipe: cleanup waits for all of them)
    for r in recipes:
        mine = [i for i in out if i["recipe"] == r.name and i["kind"] == "step"]
        items = {k for i in mine for k in i["uses"] if k not in SHARED}
        for item in sorted(items):
            users = [i["id"] for i in mine if item in i["uses"]]
            out.append(dict(id=f"{r.name}:clean-{item}", recipe=r.name, do=f"Wash the {item}",
                            minutes=CLEANUP_MINUTES, hands=CLEANUP_MINUTES, after=users, uses={},
                            kind="cleanup", label=f"clean {item}"))
    return out


def schedule(recipes) -> Timeline:
    recipes = list(recipes)
    if not recipes:
        raise ScheduleError("no recipes")
    todo = {i["id"]: i for i in _items(recipes)}
    if not todo:
        return Timeline((), 0.0)
    ends: dict = {}                 # id -> end minute, for placed items
    placed: list = []               # (start, end, uses)
    entries = []
    cook_free = 0.0
    t = 0.0
    while todo:
        ready = [i for i in todo.values()
                 if all(a in ends and ends[a] <= t + 1e-9 for a in i["after"])]
        ok = []
        if cook_free <= t + 1e-9:
            for i in ready:
                if not any(s < t + i["minutes"] and t < e and _conflict(i["uses"], u)
                           for s, e, u in placed):
                    ok.append(i)
        if ok:
            # real steps before cleanup; then most passive, then longest, then stable order
            ok.sort(key=lambda i: (i["kind"] == "cleanup", -(i["minutes"] - i["hands"]), -i["minutes"], i["id"]))
            i = ok[0]
            passive = i["minutes"] - i["hands"]
            timers = (Timer(f"{i['label']} done", passive, t + i["hands"]),) if passive > 0 else ()
            entries.append(Entry(t, t + i["minutes"], i["id"], i["recipe"], i["do"], i["hands"], passive,
                                 timers, i["uses"], i["kind"]))
            ends[i["id"]] = t + i["minutes"]
            placed.append((t, t + i["minutes"], i["uses"]))
            cook_free = t + i["hands"]
            del todo[i["id"]]
            continue
        # nothing can start now: jump to the next moment something changes
        later = [x for x in [cook_free, *ends.values()] if x > t + 1e-9]
        if not later:
            raise ScheduleError(f"cannot schedule {sorted(todo)}")
        t = min(later)
    entries.sort(key=lambda e: (e.start, e.id))
    return Timeline(tuple(entries), max(e.end for e in entries))


def _fmt(m: float) -> str:
    return f"{int(m) // 60}:{int(m) % 60:02d}"


def format_timeline(tl: Timeline) -> str:
    lines = []
    for e in tl.entries:
        eq = ", ".join(f"{k} {v}" if k in SHARED else k for k, v in e.equipment.items())
        lines.append(f"{_fmt(e.start)}  [{e.recipe}] {e.do}  ({e.hands_on:g} min hands-on"
                     + (f" + {e.passive:g} min passive" if e.passive else "") + ")"
                     + (f"  uses: {eq}" if eq else ""))
        for tm in e.timers:
            lines.append(f"       timer: {tm.label} {tm.minutes:g} min (start {_fmt(tm.start)})")
    lines.append(f"Total: {_fmt(tl.total_minutes)}")
    return "\n".join(lines)


def _cmd_schedule(args):
    try:
        rs = [recipe_mod.load(n) for n in args.recipe]
        print(format_timeline(schedule(rs)))
    except (FileNotFoundError, recipe_mod.RecipeError, ScheduleError) as e:
        print(f"mealprep schedule: {e}")
        return 1


def register(sub):
    p = sub.add_parser("schedule", help="interleaved cook-day timeline for one or two recipes")
    p.add_argument("recipe", nargs="+", help="recipe name or file stem (1 or 2)")
    p.set_defaults(func=_cmd_schedule)
