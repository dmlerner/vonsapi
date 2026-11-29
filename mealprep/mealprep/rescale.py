"""`mealprep rescale`: compare what Vons delivered with the plan and shrink (or grow) the recipes to fit.

    mealprep rescale [--week W] [--order N] [--email-file F] [--apply] [--use-all] [--max-up 1.5]

Reads the "Your order has been delivered!" email (weights are only there, not in the order API), finds each
planned ShopItem's delivered grams, prints expected / delivered / needed per food, then rescales the recipes
whose main protein food (protein.py) came short. Deterministic, no AI.

Rules (all in `scale_factor` / `rescale`):
  * delivered grams of an email line: weighed amount ("Pkg. Wt. 3.08 LB", "1.62 LB @ ...") > size in the name x qty >
    the plan's ProductPick.unit_g x qty. Lines map to ShopItems by normalized product name; a substituted line maps
    through the "Substituted with" block to the product that was planned.
  * available = delivered_g + have_g (stock). needed = the recipes' planned grams of that food. Within +-5% nothing
    happens. Short: f = available / needed (always). Surplus: no change (the extra is reported as leftover), unless
    --use-all: f = min(available / needed, --max-up).
  * Recipes sharing the food: grams of the food used by recipes where it is NOT the main protein are reserved first;
    the rest is split over the main-protein recipes (one common f).
  * Rescaled recipe: every food's grams x f; servings per eater = max(1, round(servings x f)), container_g and
    per-serving macros adjusted so the total food is f x the original; shopping `grams` follow.
  * --apply keeps `<week>.orig.json` once (never overwritten; later runs rescale from it, so they are idempotent),
    saves the rescaled plan with a note and rewrites the site page. Without --apply nothing is written.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import sys
from types import SimpleNamespace

from . import db, orders as orders_mod, paths, plan as plan_mod, protein as protein_mod
from vons import receipts

TOLERANCE = 0.05          # deviations under 5% are ignored
MAX_UP = 1.5
NOTE_PREFIX = "rescaled: "


class RescaleError(Exception):
    """One actionable line."""


# ---- the delivery email -------------------------------------------------------------------------

def find_email(order: str, emails_dir=None) -> dict | None:
    """The saved email for `order` (the "delivered" one if there are several), or None."""
    from vons import history
    d = emails_dir or history.EMAILS
    best = None
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        e = json.loads(p.read_text())
        if receipts.order_number(e.get("lines", [])) != str(order) and (e.get("parsed") or {}).get("order") != str(order):
            continue
        rank = 2 if re.search(r"delivered|receipt", e.get("subject", ""), re.I) else 1
        if best is None or rank > best[0]:
            best = (rank, e)
    return best[1] if best else None


def load_email(order, emails_dir=None, sync=True) -> dict:
    e = find_email(order, emails_dir)
    if e is None and sync:
        orders_mod.safe_sync()
        e = find_email(order, emails_dir)
    if e is None:
        raise RescaleError(f"no saved email for order {order}; run `mealprep orders sync`")
    return e


# ---- mapping delivered lines onto ShopItems ----------------------------------------------------

def delivered_by_food(plan, email: dict) -> tuple[dict, list]:
    """({food: delivered_g or None}, notes). A food missing from the email has 0; None: arrived, weight unknown."""
    norm = orders_mod.norm_name
    subs = {norm(s["to"]): s for s in receipts.parse_substitutions(email.get("lines", []))}
    by_name, by_bpn = {}, {}
    for item in plan.shopping:
        for pick in item.products:
            by_name.setdefault(norm(pick.name), (item, pick))
            by_bpn.setdefault(str(pick.bpn), (item, pick))
    out, notes = {i.food: 0.0 for i in plan.shopping}, []
    for line in (email.get("parsed") or {}).get("items", []):
        key = norm(line["name"])
        hit = by_name.get(key) or (by_bpn.get(str(line["bpn"])) if line.get("bpn") else None)
        sub = None
        if hit is None and key in subs:
            sub = subs[key]
            hit = by_name.get(norm(sub["from"]))
        if hit is None:
            continue
        item, pick = hit
        g = receipts.delivered_grams(line)
        if g is None and pick.unit_g and not sub:
            g = pick.unit_g * float(line.get("qty") or 1)
        if sub:
            notes.append(f"{item.food}: substituted {sub['to_qty']:g} x {line['name']} for {sub['from_qty']:g} x {pick.name}")
        if g is None:
            out[item.food] = None
        elif out[item.food] is not None:
            out[item.food] += g
    return out, notes


# ---- the arithmetic ----------------------------------------------------------------------------

def scale_factor(available: float, needed: float, use_all=False, max_up=MAX_UP) -> float:
    if needed <= 0 or abs(available / needed - 1) < TOLERANCE:
        return 1.0
    if available < needed:
        return available / needed
    return min(available / needed, max_up) if use_all else 1.0


def main_food(pr, plan) -> str | None:
    """The food of this recipe that supplies its main protein: the biggest shopped food classified as pr.protein."""
    shop = {i.food for i in plan.shopping}
    cands = [(g, f) for f, g in pr.grams.items() if f in shop and protein_mod.classify(f) == pr.protein]
    return max(cands)[1] if cands else None


def scale_recipe(pr, f: float, servings: dict | None = None):
    """PlannedRecipe x f. `servings` {eater: n} (default: round(n x f), at least 1)."""
    new = servings or {e: max(1, round(n * f)) for e, n in pr.servings.items()}
    people = []
    for p in pr.people:
        n = new.get(p.eater, p.servings)
        cont = p.container_g * p.servings * f / n
        k = cont / p.container_g
        people.append(dataclasses.replace(
            p, servings=n, container_g=cont, share=p.share * p.servings / n,
            serving={m: v * k for m, v in p.serving.items()}))
    return dataclasses.replace(
        pr, servings=new, scale=pr.scale * f, people=tuple(people),
        grams={food: round(g * f, 2) for food, g in pr.grams.items()},
        leftovers={food: round(g * f, 1) for food, g in pr.leftovers.items()})


def _reslot(plan, recipes):
    eaters = list(dict.fromkeys(e for r in recipes for e in r.servings))
    cfg = SimpleNamespace(eaters=[SimpleNamespace(name=e) for e in eaters])
    return plan_mod.order_servings(cfg, list(recipes), dt.date.fromisoformat(plan.cook_date))


def rescale(plan, delivered: dict, use_all=False, max_up=MAX_UP, order=None):
    """-> (new Plan, report lines, [(food, f)]). `plan` is the ORIGINAL plan; `delivered` {food: g | None}."""
    report, factors = [], {}
    shop = {i.food: i for i in plan.shopping}
    for food, item in shop.items():
        users = [r for r in plan.recipes if food in r.grams]
        mains = [r for r in users if main_food(r, plan) == food]
        if not mains or delivered.get(food) is None:
            continue
        total = sum(r.grams[food] for r in users)
        reserved = total - sum(r.grams[food] for r in mains)
        need = total - reserved
        avail = delivered[food] + item.have_g - reserved
        if delivered[food] <= 0 and item.have_g <= 0:
            report.append(f"{food}: nothing delivered; not rescaling (decide by hand)")
            continue
        f = scale_factor(max(avail, 0.0), need, use_all, max_up)
        if f != 1.0:
            factors[food] = f
        elif avail > need * (1 + TOLERANCE):
            report.append(f"{food}: {avail - need:.0f} g more than planned arrived; the extra is leftover to stock")
    if not factors:
        return plan, report, []
    f_of = {r.name: factors[m] for r in plan.recipes if (m := main_food(r, plan)) in factors}
    recipes = [scale_recipe(r, f_of[r.name]) if r.name in f_of else r for r in plan.recipes]
    try:
        eating = _reslot(plan, recipes)
    except plan_mod.PlanError as e:        # more servings than the recipe keeps: keep the count, make bigger boxes
        report.append(f"servings kept as planned ({e})")
        recipes = [scale_recipe(r, f_of[r.name], dict(r.servings)) if r.name in f_of else r for r in plan.recipes]
        eating = plan.eating
    new_by = {r.name: r for r in recipes}
    shopping = []
    for item in plan.shopping:
        g = sum(new_by[r.name].grams.get(item.food, 0.0) for r in plan.recipes)
        if any(item.food in r.grams and r.name in f_of for r in plan.recipes):
            d = delivered.get(item.food)
            item = dataclasses.replace(item, grams=round(max(g - item.have_g, 0.0), 1),
                                       bought_g=round(d, 1) if d else item.bought_g)
        shopping.append(item)
    notes = list(plan.notes)
    for r in plan.recipes:
        if r.name not in f_of:
            continue
        food = main_food(r, plan)
        notes.append(f"{NOTE_PREFIX}{r.name}: from delivery of order {order}: {food} {delivered[food]:.0f} g of "
                     f"{sum(x.grams[food] for x in plan.recipes if food in x.grams):.0f} g planned "
                     f"(x{f_of[r.name]:.2f}); {sum(r.servings.values())} -> {sum(new_by[r.name].servings.values())} servings")
    new = dataclasses.replace(plan, recipes=tuple(recipes), eating=tuple(eating), shopping=tuple(shopping), notes=tuple(notes))
    return new, report, sorted(factors.items())


def shortfalls(plan, delivered: dict) -> list[str]:
    """Foods (of the plan to be cooked) that arrived short of what the recipes now use."""
    out = []
    for item in plan.shopping:
        d = delivered.get(item.food)
        used = sum(r.grams.get(item.food, 0.0) for r in plan.recipes) - item.have_g
        if d is None or used <= 0 or d >= used * (1 - TOLERANCE):
            continue
        out.append(f"{item.food}: only {d:.0f} g of {used:.0f} g; use all of it" if d > 0
                   else f"{item.food}: not delivered (needs {used:.0f} g)")
    return out


def table(plan, delivered: dict) -> list[str]:
    rows = [("food", "expected g", "delivered g", "needed g", "diff g", "")]
    for i in plan.shopping:
        d = delivered.get(i.food)
        diff = None if d is None else d - i.grams
        flag = "" if d is None or d >= i.grams * (1 - TOLERANCE) else "SHORT"
        if d is None:
            flag = "weight unknown"
        elif d == 0:
            flag = "NOT DELIVERED"
        rows.append((i.food, f"{i.bought_g:.0f}", "?" if d is None else f"{d:.0f}", f"{i.grams:.0f}",
                     "" if diff is None else f"{diff:+.0f}", flag))
    w = [max(len(r[c]) for r in rows) for c in range(5)]
    return ["  ".join(r[c].ljust(w[c]) if c == 0 else r[c].rjust(w[c]) for c in range(5)) + ("  " + r[5] if r[5] else "")
            for r in rows]


# ---- plan files --------------------------------------------------------------------------------

def load_original(week):
    """(plan, from_backup): the `<week>.orig.json` backup if it exists, else the saved plan."""
    p = paths.plan_orig_json(week)
    if p.exists():
        return plan_mod.Plan.from_dict(json.loads(p.read_text())), True
    return plan_mod.load_plan(week), False


def apply_plan(plan_orig, new):
    """Back up the original once, save the rescaled plan."""
    p = paths.ensure(paths.plan_orig_json(plan_orig.week))
    if not p.exists():
        p.write_text(json.dumps(plan_orig.to_dict(), indent=1))
    return plan_mod.save_plan(new)


# ---- CLI ---------------------------------------------------------------------------------------

def resolve(args):
    """-> (week, order)."""
    if args.order:
        order = args.order.lstrip("#")
        row = next((o for o in db.orders() if o["order_number"] == order), None)
        week = args.week or (row or {}).get("week")
    elif args.week:
        rows = db.orders(week=args.week)
        row = rows[0] if rows else db.latest_meal_prep_order()
        order, week = (row["order_number"] if row else None), args.week
    else:
        row = db.latest_meal_prep_order()
        order, week = (row["order_number"], row["week"]) if row else (None, None)
    return week, order


def _cmd(args):
    try:
        week, order = resolve(args)
        email = None
        if args.email_file:
            email = json.loads(open(args.email_file).read())
            order = order or receipts.order_number(email["lines"])
        if not order:
            raise RescaleError("no meal-prep order found; pass --order N (and --week W), or run `mealprep orders sync`")
        if not week:
            week = plan_mod.load_plan().week
        email = email or load_email(order)
        orig, from_backup = load_original(week)
    except (RescaleError, plan_mod.PlanError, OSError, ValueError) as e:
        print(f"mealprep rescale: {e}", file=sys.stderr)
        return 1
    delivered, subs = delivered_by_food(orig, email)
    print(f"Week {week}, order {order} ({email.get('subject', '')})" + ("; planned amounts from the original plan backup" if from_backup else ""))
    print("\n".join(table(orig, delivered)))
    for s in subs:
        print("  " + s)
    new, report, factors = rescale(orig, delivered, args.use_all, args.max_up, order)
    for line in report:
        print("  " + line)
    if not factors:
        print("No rescale needed: the main ingredients cover the plan.")
    for food, f in factors:
        print(f"Rescale by main ingredient {food}: x{f:.2f}")
    for a, b in zip(orig.recipes, new.recipes):
        if a is not b:
            print(f"  {a.name}: servings {dict(a.servings)} -> {dict(b.servings)}; "
                  + ", ".join(f"{k} {a.grams[k]:.0f}->{b.grams[k]:.0f} g" for k in a.grams if abs(a.grams[k] - b.grams[k]) >= 0.5))
    for line in shortfalls(new, delivered):
        print("  short: " + line)
    if not factors:
        if from_backup and args.apply:      # the delivery now covers the plan again: restore the original
            plan_mod.save_plan(orig)
            print("restored the original plan (nothing to rescale)")
        return 0
    if not args.apply:
        print("Dry run; add --apply to save it (original kept in " + str(paths.plan_orig_json(week)) + ").")
        return 0
    apply_plan(orig, new)
    print(f"Saved the rescaled plan (original: {paths.plan_orig_json(week)}).")
    try:
        from . import site
        print(f"wrote {site.write_site(new)}")
    except Exception as e:
        print(f"site page not regenerated ({e}); run `mealprep site --week {week}`")
    print(f"Re-print the cards: mealprep recipes-pdf --week {week}")
    return 0


def register(sub):
    p = sub.add_parser("rescale", help="rescale a week's recipes to what Vons actually delivered")
    p.add_argument("--week", help="cook date YYYY-MM-DD (default: the latest meal-prep order's week)")
    p.add_argument("--order", help="Vons order number (default: the one linked to the week)")
    p.add_argument("--email-file", help="a saved delivery email json (default: found by order number)")
    p.add_argument("--apply", action="store_true", help="save the rescaled plan and regenerate the site page")
    p.add_argument("--use-all", action="store_true", help="if more arrived than planned, scale up to use it")
    p.add_argument("--max-up", type=float, default=MAX_UP, help="cap for scaling up (default 1.5)")
    p.set_defaults(func=_cmd)
