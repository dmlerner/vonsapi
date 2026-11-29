"""`mealprep received` and `mealprep cooked`: keep pantry.yaml in step with what was bought and cooked.

    mealprep received ORDER [--week W] [--lines FILE] [--record-fixture FILE]
        Reads the placed Vons order (read-only: the `vons order N` path, `Vons.order_lines`), matches
        each line to the plan's ShopItems by product id (bpn), falling back to the product name, and adds
        what was bought to stock: perishables to the fridge, shelf-stable to the pantry, frozen to the
        freezer, each dated. Staples marked low/out whose name appears in an order line go back to ok.
    mealprep cooked [--week W] [--minutes N] [--planned-minutes N] [--recipes A,B] [--notes TEXT] [--again]
        Subtracts the plan's use from stock (grams + have_g per ShopItem), adds pack leftovers for
        items `received` never saw (bought_g - grams), and records the cook session in the db
        (db.record_cooked): recipes, the techniques of their steps as (technique, recipe) pairs, minutes.

Accounting: a ShopItem uses `grams` from the purchase plus `have_g` from existing stock. `received`
adds the whole bought amount, so the leftover of a pack is simply what remains after `cooked`. If
`received` was skipped for an item, `cooked` adds the bought amount first so the leftover still lands.
State of what was received per week is kept in `<MEALPREP_HOME>/inventory_state.json`.
Tests inject lines / recipes; nothing here touches the cart.
"""
from __future__ import annotations

import datetime as dt
import json
import re

from . import db, pantry, paths, plan as plan_mod


class InventoryError(Exception):
    pass


FROZEN_WORDS = ("frozen",)
SHELF_WORDS = ("canned", "can ", "dried", "dry ", "rice", "pasta", "beans", "lentil", "flour", "sugar", "oil",
               "oats", "quinoa", "barley", "broth", "stock", "sauce", "salsa", "tomatoes", "peanut butter",
               "nuts", "almonds", "cereal", "tuna")


def where_for(*names: str) -> str:
    """'freezer' | 'pantry' | 'fridge' from the product/food names. Fresh is the safe default."""
    text = " " + " ".join(n.lower() for n in names if n) + " "
    if any(w in text for w in FROZEN_WORDS):
        return "freezer"
    if any(w in text for w in SHELF_WORDS):
        return "pantry"
    return "fridge"


# ---- state
def _state_path():
    return paths.home() / "inventory_state.json"


def _load_state() -> dict:
    p = _state_path()
    return json.loads(p.read_text()) if p.exists() else {}


def _save_state(s: dict) -> None:
    paths.ensure(_state_path()).write_text(json.dumps(s, indent=1))


# ---- received
def _name_key(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9% ]", " ", s.lower()).split())


def match_lines(plan, lines):
    """[(bpn, qty, desc)] -> (matches, unmatched). A match is (ShopItem, ProductPick, qty)."""
    by_bpn, by_name = {}, {}
    for item in plan.shopping:
        for p in item.products:
            by_bpn.setdefault(str(p.bpn), (item, p))
            by_name.setdefault(_name_key(p.name), (item, p))
    matches, unmatched = [], []
    for bpn, qty, desc in lines:
        hit = by_bpn.get(str(bpn)) or by_name.get(_name_key(desc))
        if hit:
            matches.append((hit[0], hit[1], qty))
        else:
            unmatched.append((bpn, qty, desc))
    return matches, unmatched


def pick_grams(item, pick, qty) -> float:
    """Grams of `qty` units of this pick: unit_g when known, else the item's bought_g by pack share."""
    qty = min(float(qty), float(pick.count))
    if pick.unit_g:
        return qty * pick.unit_g
    total = sum(p.count for p in item.products) or 1
    return item.bought_g * qty / total


def staples_restocked(lines, staples: dict) -> list[str]:
    """Staples marked low/out whose words all appear in an order line's description."""
    out = []
    for f, s in staples.items():
        if s == "ok":
            continue
        want = set(_name_key(f).split())
        if any(want <= set(_name_key(d).split()) for _, _, d in lines):
            out.append(f)
    return out


def receive(plan, lines, order=None, today: dt.date | None = None, log=print) -> int:
    today = today or dt.date.today()
    state = _load_state()
    wk = state.setdefault(plan.week, {"orders": [], "received": {}})
    if order and str(order) in wk["orders"]:
        log(f"Order {order} was already received for {plan.week}; nothing changed.")
        return 0
    matches, unmatched = match_lines(plan, lines)
    for item, pick, qty in matches:
        g = pick_grams(item, pick, qty)
        where = where_for(pick.name, item.key)
        pantry.add_stock(item.food, g, where=where, added=today)
        wk["received"][item.food] = wk["received"].get(item.food, 0) + g
        log(f"  + {g:.0f} g {item.food} -> {where}  ({qty:g} x {pick.name})")
    for f in staples_restocked(lines, pantry.load()["staples"]):
        pantry.set_staple(f, "ok")
        log(f"  staple {f}: back to ok")
    for bpn, qty, desc in unmatched:
        log(f"  not in the plan: {qty:g} x {desc}")
    if order:
        wk["orders"].append(str(order))
    _save_state(state)
    log(f"Received {len(matches)} planned lines, {len(unmatched)} others ignored.")
    log(f"Weights differ from the plan? `mealprep rescale --week {plan.week} --order {order or 'N'}` rescales the recipes to the delivery.")
    return 0


# ---- cooked
def techniques_for(recipe) -> list[tuple[str, str]]:
    seen, out = set(), []
    for t in [*(s.technique for s in recipe.steps if s.technique), *recipe.techniques]:
        if t not in seen:
            seen.add(t)
            out.append((t, recipe.name))
    return out


def cook(plan, recipe_loader, minutes=None, planned_minutes=None, names=None, notes=None, again=False,
         log=print) -> int:
    if db.cook_sessions(plan.week) and not again:
        log(f"A cook session for {plan.week} is already recorded; use --again to apply it a second time.")
        return 1
    state = _load_state()
    wk = state.setdefault(plan.week, {"orders": [], "received": {}})
    today = dt.date.today()
    leftovers = []
    for item in plan.shopping:                                   # items never received: assume bought
        if item.food not in wk["received"]:
            pantry.add_stock(item.food, item.bought_g, where=where_for(*(p.name for p in item.products), item.key),
                             added=today)
    for item in plan.shopping:
        use = item.grams + item.have_g
        short = pantry.subtract(item.food, use)
        if short > 0.5 and item.key != item.food:
            short = pantry.subtract(item.key, short)
        if short > 0.5:
            log(f"  {item.food}: {short:.0f} g more used than was in stock")
        left = pantry.in_stock(item.food)
        if left > 0.5:
            leftovers.append((item.food, left))
    _save_state(state)
    cooked = list(names) if names else [r.name for r in plan.recipes]
    techs = []
    for n in cooked:
        try:
            techs += techniques_for(recipe_loader(n))
        except Exception as e:
            log(f"  could not read techniques for {n}: {e}")
    sid = db.record_cooked(plan.week, cooked, planned_minutes=planned_minutes, actual_minutes=minutes,
                           techniques=techs, notes=notes)
    for food, g in leftovers:
        log(f"  leftover {food}: {g:.0f} g in stock")
    log(f"Recorded cook session {sid} for {plan.week}: {len(cooked)} recipes, {len(techs)} technique uses"
        + (f", {minutes:g} min" if minutes else "") + ".")
    return 0


# ---- CLI
def _plan(week):
    try:
        return plan_mod.load_plan(week)
    except plan_mod.PlanError as e:
        raise InventoryError(str(e))


def _received_cmd(args):
    try:
        plan = _plan(args.week)
        if args.lines:
            raw = json.loads(open(args.lines).read())
            lines = [tuple(l) for l in (raw["lines"] if isinstance(raw, dict) else raw)]
        else:
            from vons.client import Vons
            lines = Vons().order_lines(args.order)
            if args.record_fixture:
                paths.ensure(__import__("pathlib").Path(args.record_fixture)).write_text(
                    json.dumps({"order": args.order, "lines": [list(l) for l in lines]}, indent=1))
        return receive(plan, lines, order=args.order)
    except InventoryError as e:
        print(f"mealprep received: {e}")
        return 1


def _cooked_cmd(args):
    from . import recipe as recipe_mod
    try:
        plan = _plan(args.week)
    except InventoryError as e:
        print(f"mealprep cooked: {e}")
        return 1
    names = [n.strip() for n in args.recipes.split(",") if n.strip()] if args.recipes else None
    return cook(plan, recipe_mod.load, minutes=args.minutes, planned_minutes=args.planned_minutes,
                names=names, notes=args.notes, again=args.again)


def register(sub):
    p = sub.add_parser("received", help="mark a placed Vons order's items as in stock (read-only order fetch)")
    p.add_argument("order", help="Vons order number (see `vons orders`)")
    p.add_argument("--week", help="cook date of the plan (default: latest saved)")
    p.add_argument("--lines", help="read [[bpn, qty, name], ...] from this JSON file instead of Vons")
    p.add_argument("--record-fixture", help="also save the fetched order lines to this JSON file")
    p.set_defaults(func=_received_cmd)
    p = sub.add_parser("cooked", help="subtract the plan's use from stock, add leftovers, record the cook session")
    p.add_argument("--week", help="cook date of the plan (default: latest saved)")
    p.add_argument("--minutes", type=float, help="actual cooking time")
    p.add_argument("--planned-minutes", type=float)
    p.add_argument("--recipes", help="comma-separated names actually cooked (default: all in the plan)")
    p.add_argument("--notes")
    p.add_argument("--again", action="store_true", help="apply even if a session is already recorded")
    p.set_defaults(func=_cooked_cmd)
