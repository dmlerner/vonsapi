"""Paper recipe cards for a week's plan, as one PDF (one recipe per page).

    mealprep recipes-pdf [--week YYYY-MM-DD] [--out PATH]   write ~/.config/mealprep/print/<week>.pdf

From Python:
    render_html(plan, recipes) -> str     printable HTML (Letter, no CDN)
    write_pdf(plan=None, recipes=None, out=None) -> Path

Amounts are the plan's solved grams, rendered like the phone page (site.amount), so the card matches what
was bought. The PDF is made with headless Chrome/Chromium (--print-to-pdf). Print it with the print skill.
"""
from __future__ import annotations

import html
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import paths, plan as plan_mod, recipe as recipe_mod, site

CATEGORY_ORDER = ("protein", "carb", "veg", "other", "sauce")
BROWSERS = ("google-chrome", "chromium", "chromium-browser")

CSS = """
@page { size: Letter; margin: 0.4in; }
body { font: 10.5pt/1.25 Georgia, serif; color: #000; background: #fff; }
.recipe { page-break-after: always; }
.recipe:last-child { page-break-after: auto; }
h1 { font-size: 18pt; margin: 0 0 2pt; }
.meta { font-size: 10pt; color: #333; margin: 0 0 2pt; }
h2 { font-size: 12.5pt; margin: 10pt 0 3pt; border-bottom: 1px solid #999; }
.ing { columns: 2; column-gap: 24pt; }
.ing div { break-inside: avoid; }
.amt { display: inline-block; min-width: 4.5em; font-weight: bold; }
.cat { font-size: 8.5pt; text-transform: uppercase; letter-spacing: .05em; color: #555; margin-top: 2pt; }
table.steps { width: 100%; border-collapse: collapse; }
.steps td { vertical-align: top; padding: 3pt 6pt; border-top: 1px solid #ccc; }
.steps tr.phase td { border-top: none; padding: 7pt 0 1pt; font-weight: bold; font-size: 11.5pt; }
.steps tr.phase .note { font-weight: normal; font-size: 9.5pt; color: #444; }
.steps .n { width: 1.4em; font-weight: bold; font-size: 13pt; padding-left: 0; }
.steps .use { width: 2.1in; font-size: 9.5pt; background: #f2f2f2; }
.steps .use div { margin: 0; line-height: 1.2; }
.steps .use b { display: inline-block; min-width: 4em; }
.steps .min { width: 3.2em; text-align: right; font-size: 9.5pt; color: #444; white-space: nowrap; padding-right: 0; }
"""

# "half the {oil}" -> half the batch amount in that step's ingredient column; "1 clove of the {garlic}" or
# "0.25 tsp of the {black pepper}" -> that explicit quantity's fraction of the batch; "rest of the {oil}" /
# "remaining {oil}" / "last clove of {garlic}" (and a repeat mention with no qualifier) -> whatever earlier steps didn't use.
_SHARE = re.compile(
    r"(?:(?P<frac>half|a third|a quarter|two thirds|three quarters)(?: of)? the"
    r"|(?P<qty>\d+(?:\.\d+)?(?:\s+\d+/\d+)?|\d+/\d+)\s+(?P<unit>[a-zA-Z]+)(?:\s+of)?(?:\s+the)?"
    r"|(?P<rest>(?:the )?rest of the|remaining|(?:the )?last(?:\s+[a-zA-Z]+)?\s+of(?:\s+the)?))\s+\{(?P<food>[^{}]+)\}",
    re.I,
)
FRACTIONS = {"half": 1 / 2, "a third": 1 / 3, "a quarter": 1 / 4, "two thirds": 2 / 3, "three quarters": 3 / 4}
_VOL_TSP = {"tsp": 1.0, "teaspoon": 1.0, "tbsp": 3.0, "tablespoon": 3.0, "cup": 48.0, "ml": 1.0 / 4.92892, "l": 1000.0 / 4.92892}
_MASS_G = {"g": 1.0, "gram": 1.0, "kg": 1000.0, "oz": 28.3495, "lb": 453.592, "pound": 453.592}


def _norm_unit(u: str) -> str:
    u = u.strip().lower().rstrip(".")
    if u in ("lbs",):
        return "lb"
    return u[:-1] if len(u) > 2 and u.endswith("s") and u not in ("tsp", "tbsp") else u


def _parse_num(s: str) -> float:
    from fractions import Fraction
    try:
        return float(sum(Fraction(p) for p in s.split()))
    except (ValueError, ZeroDivisionError):
        return 0.0


def _qty_share(qty_str: str, unit_str: str, comp) -> float | None:
    """Convert an explicit step quantity (e.g. '1 clove', '0.25 tsp') to a fraction of `comp`."""
    q = _parse_num(qty_str)
    if q <= 0:
        return None
    u = _norm_unit(unit_str)
    m = site._QTY.match(str(comp.qty)) if comp.qty and not isinstance(comp.qty, (int, float)) else None
    if m:
        base = _parse_num(m.group(1))
        bu = _norm_unit(m.group(2) or "")
        if base > 0:
            if u == bu:
                return q / base
            if u in _VOL_TSP and bu in _VOL_TSP:
                return (q * _VOL_TSP[u]) / (base * _VOL_TSP[bu])
            if u in _MASS_G and bu in _MASS_G:
                return (q * _MASS_G[u]) / (base * _MASS_G[bu])
    if u in _MASS_G and comp.grams > 0:
        return (q * _MASS_G[u]) / comp.grams
    return None


def label(food: str) -> str:
    """Display name for a component food ('celery raw' -> 'celery')."""
    return re.sub(r"\s+raw\b", "", food).strip()


def _ingredients(pr: plan_mod.PlannedRecipe, r: recipe_mod.Recipe) -> tuple[list, dict]:
    """[(category, food label, amount)] in CATEGORY_ORDER, and {food: (component, grams)} for the steps."""
    rows, comps = [], {}
    order = {c: i for i, c in enumerate(CATEGORY_ORDER)}
    for c in sorted(r.components, key=lambda c: order.get(c.category, len(order))):
        g = pr.grams.get(c.food, c.grams)
        if g <= 0:
            continue
        comps[c.food] = (c, g)
        rows.append((c.category, label(c.food) + (" (optional)" if c.optional else ""), site.amount(c, g)))
    return rows, comps


def step_uses(steps, comps: dict) -> list[list[tuple[str, str]]]:
    """Per step, [(amount, food label)] for the components it brings in, in the order the text names them.
    A component is listed in full at its first mention unless the text takes a share ("half the {x}") or
    an explicit quantity ("1 clove of the {garlic}"); later mentions list what is left, and nothing once used up."""
    used = {f: 0.0 for f in comps}
    out = []
    for st in steps:
        shares = {}
        for m in _SHARE.finditer(st.do):
            food = m["food"]
            if m["frac"]:
                shares[food] = FRACTIONS[m["frac"].lower()]
            elif m["qty"] and food in comps:
                shares[food] = _qty_share(m["qty"], m["unit"], comps[food][0])
            else:
                shares[food] = None
        rows = []
        for food in dict.fromkeys(site._PLACEHOLDER.findall(st.do)):
            if food not in comps:
                continue
            c, g = comps[food]
            left = 1.0 - used[food]
            frac = shares.get(food)
            take = min(frac, left) if frac is not None else left
            if take <= 1e-6:
                continue
            used[food] += take
            amt = site.amount(c, g * take)
            rows.append((("rest: " if take < 1 and frac is None else "") + amt, label(food)))
        out.append(rows)
    return out


def _step_text(text: str) -> str:
    """Step text with {food} as the bold display name (its amount is in the step's ingredient column)."""
    parts, pos = [], 0
    for m in site._PLACEHOLDER.finditer(text):
        parts += [html.escape(text[pos:m.start()]), f"<b>{html.escape(label(m.group(1)))}</b>"]
        pos = m.end()
    return "".join(parts) + html.escape(text[pos:])


def _oven_note(st) -> str:
    """' (oven 450 °F)' for a step that uses the oven, unless its text already gives that temperature."""
    temp = st.uses.get("oven")
    if temp is None or str(temp) in st.do:
        return ""
    return f" <b>(oven {html.escape(str(temp))} &deg;F)</b>"


def _steps_table(r: recipe_mod.Recipe, comps: dict) -> str:
    e = html.escape
    rows, phase = [], None
    for i, (st, uses) in enumerate(zip(r.steps, step_uses(r.steps, comps)), 1):
        if st.phase and st.phase != phase:
            group = [s for s in r.steps if s.phase == st.phase]
            mins = round(sum(s.minutes for s in group))
            rows.append(f'<tr class="phase"><td colspan="4">{e(st.phase)} '
                        f'<span class="note">&middot; ~{mins} min</span></td></tr>')
            phase = st.phase
        use = "".join(f"<div><b>{e(a)}</b> {e(f)}</div>" for a, f in uses)
        rows.append(f'<tr><td class="n">{i}</td><td class="use">{use}</td><td>{_step_text(st.do)}{_oven_note(st)}</td>'
                    f'<td class="min">{round(st.minutes)} min</td></tr>')
    return f'<table class="steps">{"".join(rows)}</table>'


def _card(pr: plan_mod.PlannedRecipe, r: recipe_mod.Recipe, cook_date: str, plan_notes=()) -> str:
    e = html.escape
    rows, comps = _ingredients(pr, r)
    n = sum(pr.servings.values())
    total = sum(s.minutes for s in r.steps)
    hands = sum(s.hands_on for s in r.steps)
    meta = (f"{n} servings &middot; cook {e(cook_date)} &middot; keeps {pr.keeps_days} days"
            f"{' &middot; freezes' if pr.freezes else ''} &middot; about {round(total)} min "
            f"({round(hands)} hands-on)")
    macros = ""
    if pr.people:
        s = pr.people[0].serving
        macros = (f'<div class="meta">Per serving ({e(pr.people[0].eater)}, ~{round(pr.people[0].container_g)} g): '
                  f"{round(s.get('kcal', 0))} kcal &middot; {round(s.get('protein_g', 0))} g protein &middot; "
                  f"{round(s.get('net_carbs_g', 0))} g net carbs &middot; {round(s.get('fat_g', 0))} g fat</div>")
    notes = "".join(f'<div class="meta"><b>Rescaled to the delivery:</b> {e(n[len("rescaled: "):])}</div>'
                    for n in plan_notes if n.startswith("rescaled: ") and n[len("rescaled: "):].startswith(r.name + ":"))
    ing, last = [], None
    for cat, food, amt in rows:
        if cat != last:
            ing.append(f'<div class="cat">{e(cat)}</div>')
            last = cat
        ing.append(f'<div><span class="amt">{e(amt)}</span> {e(food)}</div>')
    return (f'<section class="recipe"><h1>{e(r.name)}</h1><div class="meta">{meta}</div>{macros}{notes}'
            f'<h2>Ingredients</h2><div class="ing">{"".join(ing)}</div>'
            f'<h2>Steps</h2>{_steps_table(r, comps)}</section>')


def render_html(plan: plan_mod.Plan, recipes: list) -> str:
    by_name = {r.name: r for r in recipes}
    cards = "".join(_card(pr, by_name[pr.name], plan.cook_date, plan.notes) for pr in plan.recipes)
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>Recipes {html.escape(plan.week)}</title>'
            f"<style>{CSS}</style></head><body>{cards}</body></html>")


def _browser() -> str:
    for b in BROWSERS:
        if p := shutil.which(b):
            return p
    raise FileNotFoundError(f"no headless browser found (tried {', '.join(BROWSERS)})")


def html_to_pdf(html_text: str, out: Path) -> Path:
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "recipes.html"
        src.write_text(html_text)
        subprocess.run([_browser(), "--headless", "--disable-gpu", "--no-pdf-header-footer",
                        f"--user-data-dir={d}/profile", f"--print-to-pdf={out}", src.as_uri()],
                       check=True, capture_output=True, timeout=120)
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError(f"browser wrote no PDF at {out}")
    return out


def write_pdf(plan: plan_mod.Plan | None = None, recipes: list | None = None, out: Path | None = None) -> Path:
    plan = plan or plan_mod.load_plan()
    recipes = recipes or [recipe_mod.load(p.name) for p in plan.recipes]
    out = paths.ensure(Path(out) if out else paths.home() / "print" / f"{plan.week}.pdf")
    return html_to_pdf(render_html(plan, recipes), out.resolve())


def _cmd(args):
    try:
        week = args.week
        if args.last_order:
            from . import db, orders
            orders.safe_sync()      # a failed sync still leaves the recorded orders usable
            last = db.latest_meal_prep_order()
            if not last:
                print("mealprep recipes-pdf: no meal-prep order recorded (`mealprep orders` / `orders link ORDER WEEK`)")
                return 1
            week = last["week"]
            print(f"latest meal-prep order: #{last['order_number']} ({str(last['ordered_at'])[:10]}) -> week {week}")
        out = write_pdf(plan_mod.load_plan(week), out=args.out)
    except (plan_mod.PlanError, FileNotFoundError, recipe_mod.RecipeError, RuntimeError,
            subprocess.SubprocessError) as e:
        print(f"mealprep recipes-pdf: {e}")
        return 1
    print(f"wrote {out}")


def register(sub):
    p = sub.add_parser("recipes-pdf", help="write printable recipe cards (one per page) for a week's plan as a PDF")
    p.add_argument("--week", help="cook date YYYY-MM-DD (default: latest saved plan)")
    p.add_argument("--last-order", action="store_true",
                   help="sync Vons orders, then print the week of the most recent meal-prep order (ignores --week)")
    p.add_argument("--out", help="output PDF path (default: ~/.config/mealprep/print/<week>.pdf)")
    p.set_defaults(func=_cmd)
