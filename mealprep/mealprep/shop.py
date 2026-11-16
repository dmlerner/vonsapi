"""`mealprep cart`: fill the Vons cart from a saved plan, idempotently, and take it back out.

    mealprep cart [--week W] --dry-run   choice per food with runner-up and savings; writes nothing
    mealprep cart [--week W]             CHANGES THE LIVE CART; says so first. Never checks out.
    mealprep cart [--week W] --undo      remove exactly what this module added for that week

Flow (design.md 'Vons integration'): read the cart, `set_qty(bpn, existing + n)` per product (set_qty
sets, it does not add), after every product is resolved and the cart read succeeded. What was added
is kept in mealprep.sqlite (db.cart_record / db.record_cart_change; was history.json "cart"):

    cart: {week: {"added": {bpn: n}, "expected": {bpn: qty in cart after the fill}, "names": {bpn: name},
                  "swapped": {oos bpn: new bpn}, "filled_at": iso}}

so a second run changes nothing, `--undo` subtracts `added`, and a later `mealprep check` can compare the
live cart with `expected`. Pinned products that turn out out of stock go through the `vons oos` substitute
ranking (`vons.oos.candidates`), keeping only that one swap, not every OOS line in the cart. Winning bpns are
recorded in the prices table (db.record_price) on a real fill. Tests inject `vons` and `search_fn`; nothing here checks out.
"""
from __future__ import annotations

import datetime as dt
import json
import sys

from . import db, foods as foods_mod, plan as plan_mod

LIVE_WARNING = "This changes your live Vons cart (quantities are added to what is already in it). No checkout."


class ShopError(Exception):
    """Stops before anything is written; str(e) is one actionable line."""


def cart_qtys(cart_json) -> dict[str, float]:
    from vons.client import cart_items
    out: dict[str, float] = {}
    for it in cart_items(cart_json):
        out[str(it["itemId"])] = out.get(str(it["itemId"]), 0) + float(it.get("qty") or 0)
    return out


def wanted(plan) -> dict[str, dict]:
    """{bpn: {"n", "name", "keys", "price"}} merged over the plan's ShopItems."""
    out: dict[str, dict] = {}
    for item in plan.shopping:
        if not item.products:
            raise ShopError(f"{item.food}: the plan has no product for it; re-run `mealprep plan`")
        for p in item.products:
            if p.count < 1 or not p.bpn:
                raise ShopError(f"{item.food}: bad product entry {p.bpn!r} x{p.count} in the plan")
            e = out.setdefault(str(p.bpn), {"n": 0, "name": p.name, "keys": [], "price": p.price})
            e["n"] += int(p.count)
            if item.key not in e["keys"]:
                e["keys"].append(item.key)
    return out


# ---- resolving (search only) ---------------------------------------------------------------

def resolve(plan, search_fn, pause=0.0, strict=True):
    """Check each food against live search. Returns {key: {"cands", "pinned", "oos": {bpn}, "error"}}.
    strict: a commodity whose planned product is no longer in stock, or a search that fails, raises."""
    foods = foods_mod.load_foods()
    info = {}
    for i, item in enumerate(plan.shopping):
        if item.key in info:
            continue
        spec = foods_mod.lookup(item.key, foods)[1]
        pinned = bool(spec.get("pinned"))
        try:
            cands = foods_mod.candidates(item.key, search_fn=search_fn, foods=foods, pause=pause,
                                         in_stock_only=not pinned)
        except Exception as e:
            if strict:
                raise ShopError(f"{item.key}: Vons search failed ({e}); nothing was written. "
                                "Try again later or run `vons login`.") from e
            info[item.key] = {"cands": [], "pinned": pinned, "oos": set(), "error": str(e)}
            continue
        by = {c.bpn: c for c in cands}
        oos = {p.bpn for p in item.products if p.bpn in by and not by[p.bpn].in_stock}
        if not pinned:
            gone = [p.bpn for p in item.products if p.bpn not in by]
            if gone and strict:
                raise ShopError(f"{item.key}: planned product {gone[0]} is no longer in stock for delivery; "
                                "re-run `mealprep plan` (nothing was written)")
        info[item.key] = {"cands": cands, "pinned": pinned, "oos": oos, "error": None}
        if pause and i < len(plan.shopping) - 1:
            pass  # pacing is inside foods.candidates between a spec's own queries
    return info


def runner_up(item, cands):
    """(candidate, cost) of the cheapest in-stock alternative not already picked, for the grams needed."""
    picked = {p.bpn for p in item.products}
    return foods_mod.cheapest_for([c for c in cands if c.bpn not in picked and c.in_stock], item.grams)


def dry_run_lines(plan, info) -> list[str]:
    L = [f"Cart plan for {plan.week} (dry run, nothing written):"]
    total = 0.0
    for item in plan.shopping:
        total += item.cost
        what = " + ".join(f"{p.count} x {p.name} ${p.price:.2f}" for p in item.products)
        inf = info.get(item.key, {})
        by = {c.bpn: c for c in inf.get("cands", [])}
        top = by.get(item.products[0].bpn)
        extra = ""
        if top and top.price_per_lb:
            extra = f" (${top.price_per_lb:.2f}/lb{', sale' if top.on_sale else ''})"
        if inf.get("pinned"):
            line = f"{item.key}: {what} = ${item.cost:.2f}{extra}, pinned"
            if inf["oos"]:
                line += "  OUT OF STOCK -> will swap via the `vons oos` ranking"
        else:
            line = f"{item.key}: {what} = ${item.cost:.2f}{extra}"
            ru = runner_up(item, inf.get("cands", []))
            if ru:
                c, n, cost = ru
                diff = cost - item.cost
                line += (f" vs {n} x {c.name} ${cost:.2f} (${c.price_per_lb:.2f}/lb"
                         f"{', sale' if c.on_sale else ''}); " +
                         (f"saves ${diff:.2f}" if diff >= 0 else f"runner-up is ${-diff:.2f} cheaper now; re-plan"))
            elif inf.get("error"):
                line += f"  [no live check: {inf['error']}]"
            else:
                line += "  (no alternative)"
        L.append("  " + line)
    L.append(f"Total about ${total:.2f}")
    if plan.staples_needed:
        L.append("Staples low/out (add by hand): " + ", ".join(plan.staples_needed))
    return L


# ---- price log -----------------------------------------------------------------------------

def log_prices(plan, info, now=None):
    at = (now or dt.datetime.now()).isoformat(timespec="seconds")
    for item in plan.shopping:
        by = {c.bpn: c for c in info.get(item.key, {}).get("cands", [])}
        for pick in item.products:
            c = by.get(pick.bpn)
            db.record_price(plan.week, item.key, pick.bpn, pick.price, name=pick.name,
                            base_price=c.base_price if c else None,
                            price_per_lb=c.price_per_lb if c else None, on_sale=bool(c and c.on_sale),
                            count=pick.count, pinned=bool(info.get(item.key, {}).get("pinned")), at=at)


# ---- fill / undo ---------------------------------------------------------------------------

def _record(week):
    return db.cart_record(week)


def _set_record(week, rec):
    db.set_cart_record(week, rec)


def fill(plan, vons, search_fn, pause=0.0, log=print, now=None) -> int:
    rec = _record(plan.week)
    if rec and rec.get("added"):
        cur = cart_qtys(vons.cart())
        if rec["added"] and not any(cur.get(b, 0) > 0 for b in rec["added"]):
            # The record says filled but the live cart holds none of it (emptied, expired, checked out):
            # the record is stale. Drop it and fill for real; `before` is read from the live cart below.
            log(f"Cart record for {plan.week} lists {len(rec['added'])} products but the cart holds none of "
                "them; treating the record as stale and refilling.")
            _set_record(plan.week, None)
            rec = None
    if rec and rec.get("added"):
        short = {b: (cur.get(b, 0), q) for b, q in rec["expected"].items() if cur.get(b, 0) < q}
        log(f"Cart for {plan.week} was already filled ({len(rec['added'])} products); nothing changed.")
        for b, (have, want) in short.items():
            log(f"  differs: {rec['names'].get(b, b)} has {have:g}, expected {want:g}")
        return 0
    want = wanted(plan)
    info = resolve(plan, search_fn, pause=pause, strict=True)   # everything resolved before any write
    before = cart_qtys(vons.cart())
    log(LIVE_WARNING)
    rec = {"added": {}, "expected": {}, "names": {b: e["name"] for b, e in want.items()}, "swapped": {},
           "filled_at": (now or dt.datetime.now()).isoformat(timespec="seconds")}
    _set_record(plan.week, rec)                                   # written first so a crash can be undone
    try:
        for bpn, e in want.items():
            vons.set_qty(bpn, before.get(bpn, 0) + e["n"])
            rec["added"][bpn] = e["n"]
            _set_record(plan.week, rec)
    except Exception as ex:
        if not rec["added"]:
            _set_record(plan.week, None)
        log(f"Cart write failed at {bpn} ({ex}). {len(rec['added'])} products were added; "
            f"`mealprep cart --undo --week {plan.week}` takes them back out.")
        return 1
    _swap_oos(plan, vons, want, before, rec, log)
    after = cart_qtys(vons.cart())
    rec["expected"] = {b: after.get(b, 0) for b in rec["added"]}
    _set_record(plan.week, rec)
    log_prices(plan, info, now)
    for b, n in rec["added"].items():
        db.record_cart_change(plan.week, "add", b, qty_delta=n, qty_after=rec["expected"].get(b),
                              name=rec["names"].get(b))
    log(f"Added {sum(rec['added'].values())} items ({len(rec['added'])} products) to the cart for {plan.week}.")
    return 0


def _swap_oos(plan, vons, want, before, rec, log):
    """Any product just added that the cart reports unavailable (pinned, or a commodity that went OOS
    between search and add): replace by the `vons oos` top candidate."""
    from vons import oos
    from vons.client import cart_items
    cart = vons.cart()
    lines = cart_items(cart)
    in_cart = [str(i["itemId"]) for i in lines]
    for item in oos.out_of_stock(cart):
        old = str(item["itemId"])
        if old not in rec["added"]:
            continue
        try:
            ranked = oos.candidates(item, in_cart, 5, log=lambda *a: None)
        except Exception as e:                       # a failed search must not abort the fill bookkeeping
            log(f"  {item['name']} is out of stock and the substitute search failed ({e}); left in the cart")
            continue
        if not ranked:
            log(f"  {item['name']} is out of stock and no substitute was found; left in the cart")
            continue
        d = ranked[0][1]
        new = str(d["pid"])
        q = oos.swap_qty({**item, "qty": rec["added"][old]}, d)
        vons.set_qty(new, before.get(new, 0) + q)
        if before.get(old, 0) > 0:
            vons.set_qty(old, before[old])
        else:
            vons.remove(old)
        oos.remember(item, d)
        rec["added"].pop(old)
        rec["added"][new] = rec["added"].get(new, 0) + q
        rec["names"][new] = d["name"]
        rec["swapped"][old] = new
        log(f"  out of stock: {item['name']} -> {d['name']} x{q}")
        _set_record(plan.week, rec)
        db.record_cart_change(plan.week, "swap", new, qty_delta=q, name=d["name"], note=f"replaces out-of-stock {old}")


def undo(week, vons, log=print) -> int:
    rec = _record(week)
    if not rec:
        log(f"Nothing to undo for {week}: no cart fill recorded.")
        return 0
    log(LIVE_WARNING.replace("changes", "changes (removing what was added)"))
    cur = cart_qtys(vons.cart())
    for bpn, n in rec["added"].items():
        left = cur.get(bpn, 0) - n
        if left > 0:
            vons.set_qty(bpn, left)
        else:
            vons.remove(bpn)
        db.record_cart_change(week, "undo", bpn, qty_delta=-n, qty_after=max(left, 0), name=rec["names"].get(bpn))
    _set_record(week, None)
    log(f"Removed {sum(rec['added'].values())} items ({len(rec['added'])} products) that were added for {week}.")
    return 0


# ---- CLI -----------------------------------------------------------------------------------

def _cmd(args):
    try:
        plan = plan_mod.load_plan(args.week)
    except plan_mod.PlanError as e:
        print(f"mealprep cart: {e}")
        return 1
    try:
        if args.dry_run:
            info = resolve(plan, foods_mod.live_search, pause=args.pause, strict=False)
            print("\n".join(dry_run_lines(plan, info)))
            return 0
        from vons.client import Vons
        v = Vons()
        if args.undo:
            return undo(plan.week, v)
        return fill(plan, v, foods_mod.live_search, pause=args.pause)
    except (ShopError, foods_mod.FoodsError) as e:
        print(f"mealprep cart: {e}")
        return 1


def register(sub):
    p = sub.add_parser("cart", help="fill the Vons cart from the saved plan (--dry-run, --undo); never checks out")
    p.add_argument("--week", help="cook date of the plan (default: latest saved)")
    p.add_argument("--dry-run", action="store_true", help="show the choice per food, write nothing")
    p.add_argument("--undo", action="store_true", help="take back out exactly what was added for that week")
    p.add_argument("--pause", type=float, default=4.0, help="seconds between a spec's searches")
    p.set_defaults(func=_cmd)
