"""Cook-day phone page: one self-contained HTML file per week.

    mealprep site [--week YYYY-MM-DD]     write ~/.config/mealprep/site/<week>.html (+ index.html)

From Python:
    build_data(plan, recipes) -> dict      everything the page needs (JSON-safe)
    render(plan, recipes) -> str           the full HTML (template + data inlined, no CDN)
    write_site(plan=None, recipes=None) -> Path

The page is a static template (site_template.html) with the data inlined as JSON. Extension points for
later tickets: each step carries `details` (HTML string, shown in a collapsible block when
non-empty: technique how/why notes), the page has a `#banner` slot (today's practice), and
`#after-cook` inside the finish section (the rating form: builds an `MP1:` code for `mealprep rate --paste`, rate.py). Fill them from build_data or
from the template; the page's JS needs no other change.

Amounts: `{soy sauce}` in a step renders as the scaled amount ("80 ml soy sauce"): the recipe's own
unit scaled by the solved grams, grams when the recipe qty is a mass or bare count.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
from pathlib import Path

from . import paths, plan as plan_mod, recipe as recipe_mod, schedule as schedule_mod, skills as skills_mod
from . import techniques as tech_mod

TEMPLATE = Path(__file__).with_name("site_template.html")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
_QTY = re.compile(r"^\s*([\d./ ]+?)\s*([a-zA-Z][a-zA-Z .]*)?\s*$")
MASS = {"g", "gram", "grams", "oz", "ounce", "ounces", "lb", "lbs", "pound", "pounds", "kg"}
VOLUME_UNITS = {"cup", "cups", "tbsp", "tsp", "ml", "l", "tablespoon", "tablespoons", "teaspoon", "teaspoons"}


def _num(x: float, fracs=(0.125, 0.25, 1 / 3, 0.375, 0.5, 0.625, 2 / 3, 0.75, 0.875)) -> str:
    """Kitchen number: whole at 10+, else the nearest whole or listed fraction (never "1.9")."""
    if x >= 10:
        return str(int(round(x)))
    names = {0.125: "1/8", 0.25: "1/4", 1 / 3: "1/3", 0.375: "3/8", 0.5: "1/2",
             0.625: "5/8", 2 / 3: "2/3", 0.75: "3/4", 0.875: "7/8"}
    whole, frac = int(x), x - int(x)
    best = min((0.0, 1.0, *fracs), key=lambda k: abs(k - frac))
    if best == 0.0 and whole == 0 and x > 0:
        return names[min(fracs)]
    if best in (0.0, 1.0):
        return str(whole + int(best))
    return f"{whole or ''} {names[best]}".strip()


def kitchen_g(grams: float) -> int:
    """Grams rounded to what a kitchen scale is worth: 1 g under 10, then 5, 10, 25 g steps."""
    step = 1 if grams < 10 else 5 if grams < 100 else 10 if grams < 300 else 25
    return max(int(round(grams / step)) * step, step)


def amount(comp: recipe_mod.Component, grams: float) -> str:
    """Human amount for `grams` of a component, in the recipe's own unit where that is a volume or count
    (spoons and cups to quarters/thirds, counts like cloves to halves), else rounded grams."""
    m = _QTY.match(str(comp.qty)) if comp.qty and not isinstance(comp.qty, (int, float)) else None
    if m and comp.grams > 0:
        unit = (m.group(2) or "").strip()
        try:
            from fractions import Fraction
            base = float(sum(Fraction(p) for p in m.group(1).split()))
        except (ValueError, ZeroDivisionError):
            base = 0.0
        if base and unit.lower() in VOLUME_UNITS:
            return f"{_num(base * grams / comp.grams)} {unit}".strip()
        if base and unit and unit.lower() not in MASS:          # a bare number is grams
            return f"{_num(base * grams / comp.grams, fracs=(0.5,))} {unit}".strip()
    if grams >= 900:
        return f"{_num(round(grams / 453.6 * 4) / 4)} lb ({kitchen_g(grams)} g)"
    return f"{kitchen_g(grams)} g"


def _render_step(text: str, amounts: dict) -> str:
    return _PLACEHOLDER.sub(lambda m: f"{amounts[m.group(1)]} {m.group(1)}" if m.group(1) in amounts else m.group(1), text)


def _equipment(tl) -> list:
    seen = {}
    for e in tl.entries:
        for k, v in e.equipment.items():
            seen.setdefault(k, set()).add(v)
    out = []
    for k, vs in seen.items():
        out.append(f"{k} {', '.join(str(v) + ' °F' for v in sorted(vs))}" if k == "oven" else k)
    return sorted(out)


def _is_pack(entry) -> bool:
    return entry.kind == "step" and (entry.id.endswith(":pack") or entry.do.lower().startswith("portion"))


def choose_practicing(recipes: list, override=None, lib=None) -> list:
    """Technique ids to feature in today's banner. `override`: list of ids, or ["all"] for every technique
    used by a step; default: the techniques used by a step that are new or rare for the user
    (skills.py, from cooked sessions)."""
    lib = lib or tech_mod.load_all()
    used = list(dict.fromkeys(s.technique for r in recipes for s in r.steps if s.technique))
    if override:
        if list(override) == ["all"]:
            return used
        tech_mod.ensure_known(override, "--practicing", None)
        return list(override)
    return [t for t in skills_mod.banner_ids(recipes, skills_mod.load(lib=lib)) if t in used]


def _trial_banner(plan) -> str:
    names = [p.name for p in plan.recipes if p.trial]
    if not names:
        return ""
    return ("<p><strong>NEW, rate it:</strong> " + html.escape(", ".join(names)) + " is this week's trial. "
            "Rate it at the end (taste, cook it again?): a good rating adds it to the library, a bad one retires it.</p>")


def _rescale_banner(plan) -> str:
    notes = [n[len("rescaled: "):] for n in plan.notes if n.startswith("rescaled: ")]
    return "".join(f"<p><strong>Rescaled to the delivery:</strong> {html.escape(n)}</p>" for n in notes)


def build_data(plan: plan_mod.Plan, recipes: list, practicing=None) -> dict:
    by_name = {r.name: r for r in recipes}
    planned = {p.name: p for p in plan.recipes}
    tl = schedule_mod.schedule([by_name[p.name] for p in plan.recipes])
    shop_foods = {i.food for i in plan.shopping}

    amounts, getout = {}, []
    for pr in plan.recipes:
        r = by_name[pr.name]
        amounts[r.name] = {}
        items = []
        for c in r.components:
            g = pr.grams.get(c.food, c.grams)
            if g <= 0:
                continue
            amounts[r.name][c.food] = amount(c, g)
            items.append({"id": f"{r.name}:{c.food}", "food": c.food, "amount": amounts[r.name][c.food],
                          "grams": round(g), "shop": c.food in shop_foods, "category": c.category,
                          "optional": c.optional})
        getout.append({"recipe": r.name, "items": items})

    lib = tech_mod.load_all()
    featured = choose_practicing(recipes, practicing, lib)
    step_tech = {f"{r.name}:{s.id}": s.technique for r in recipes for s in r.steps if s.technique}
    steps = []
    for e in tl.entries:
        pr = planned[e.recipe]
        step = {"id": e.id, "recipe": e.recipe, "kind": e.kind,
                "text": _render_step(e.do, amounts[e.recipe]) if e.kind == "step" else e.do,
                "start": e.start, "end": e.end, "hands": e.hands_on, "passive": e.passive,
                "uses": [f"{k} {v}" if k == "oven" else k for k, v in e.equipment.items()],
                "timers": [{"label": t.label, "minutes": t.minutes, "after": t.start - e.start} for t in e.timers],
                "details": "", "technique": "", "practicing": False, "portion": None}
        if tid := step_tech.get(e.id):
            step.update(technique=lib[tid].name, details=tech_mod.details_html(lib[tid]), practicing=tid in featured)
        if _is_pack(e):
            r = by_name[e.recipe]
            people = [{"eater": p.eater, "n": p.servings, "share": p.share} for p in pr.people]
            sauces = [c.food for c in r.components if c.category == "sauce" and pr.grams.get(c.food, 0) > 0]
            step["portion"] = {"people": people, "sauce": sauces}
        steps.append(step)

    eating = [{"day": s.day, "date": s.date, "weekday": dt.date.fromisoformat(s.date).strftime("%a"),
               "eater": s.eater, "recipe": s.recipe, "container": s.container, "freeze": s.freeze}
              for s in plan.eating]
    recs = [{"name": p.name, "keeps_days": p.keeps_days, "freezes": p.freezes, "trial": p.trial} for p in plan.recipes]
    return {"week": plan.week, "cook_date": plan.cook_date, "total_minutes": tl.total_minutes,
            "equipment": _equipment(tl), "getout": getout, "staples": list(plan.staples_needed),
            "steps": steps, "eating": eating, "recipes": recs,
            "finish": ["Shallow containers (about 2 inches deep), lids off until steam stops.",
                       "In the fridge within about an hour; fridge at 37 °F or colder.",
                       "Pack sauces and crunchy toppings separately.",
                       "Label each container with the recipe and the day to eat it by."],
            "banner": _rescale_banner(plan) + _trial_banner(plan) + tech_mod.banner_html([lib[t] for t in featured])}


def render(plan: plan_mod.Plan, recipes: list, practicing=None) -> str:
    data = json.dumps(build_data(plan, recipes, practicing), separators=(",", ":")).replace("</", "<\\/")
    return TEMPLATE.read_text().replace("__DATA__", data).replace("__TITLE__", f"Cook {plan.cook_date}")


def write_site(plan: plan_mod.Plan | None = None, recipes: list | None = None, practicing=None) -> Path:
    plan = plan or plan_mod.load_plan()
    recipes = recipes or [recipe_mod.load(p.name) for p in plan.recipes]
    html = render(plan, recipes, practicing)
    out = paths.ensure(paths.site_dir() / f"{plan.week}.html")
    out.write_text(html)
    (paths.site_dir() / "index.html").write_text(html)      # the bookmarked URL always shows the latest
    return out


def _cmd(args):
    try:
        p = plan_mod.load_plan(args.week)
        out = write_site(p, practicing=[x for x in args.practicing.split(",") if x] if args.practicing else None)
    except (tech_mod.TechniqueError, plan_mod.PlanError, FileNotFoundError, recipe_mod.RecipeError, schedule_mod.ScheduleError) as e:
        print(f"mealprep site: {e}")
        return 1
    print(f"wrote {out} (and index.html); serve with: tailscale serve --bg {paths.site_dir()}")


def register(sub):
    p = sub.add_parser("site", help="write the phone cook-day page for a week's plan")
    p.add_argument("--week", help="cook date YYYY-MM-DD (default: latest saved plan)")
    p.add_argument("--practicing", help="comma-separated technique ids for the 'today you're practicing' banner, or 'all' "
                                        "(default: the level 2+ techniques in today's steps)")
    p.set_defaults(func=_cmd)
