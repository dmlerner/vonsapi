"""Which Vons order belongs to which meal-prep week (db table `orders`).

    mealprep orders                       list recorded orders, newest first
    mealprep orders sync                  download new order emails (+ API orders if a Vons session is live),
                                          match each unrecorded order to a week, record it
    mealprep orders link ORDER WEEK       manual override (WEEK "none": not a meal-prep order)

Orders placed by `mealprep weekly` (checkout: place) are recorded at placement (record_placed). Hand-placed ones
are matched by match_order(): the week whose cart products (net adds from cart_changes, so `cart --undone
weeks still count) the order contains best. Matching is by bpn when the order has them, else by normalized name.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import sys

from . import db

log = logging.getLogger("mealprep.orders")

NO_MATCH = "no matching week"
MIN_MATCHED = 2          # an order must contain at least this many of a week's cart products ...
MIN_COVERAGE = 0.5       # ... and at least this share of them
SLACK_BEFORE = 1         # days before the first plan of a week an order may still belong to it
SLACK_AFTER = 1          # days after the cook date (delivery receipts)


def norm_name(s) -> str:
    return " ".join(re.sub(r"[^a-z0-9.]+", " ", str(s or "").lower()).split())


def _same(a: dict, b: dict) -> bool:
    if a.get("bpn") and b.get("bpn"):
        return str(a["bpn"]) == str(b["bpn"])
    na, nb = norm_name(a.get("name")), norm_name(b.get("name"))
    return bool(na) and na == nb


def match_order(order: dict, weeks: dict) -> tuple[str | None, str]:
    """(week | None, matched_by) for one order.

    order: {"ordered_at": "YYYY-MM-DD...", "items": [{"name", "bpn"|None, ...}]}
    weeks: {week: {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "products": [{"bpn", "name"}],
           "ever": [...] optional}}; the order must
           fall in [start, end]. A week scores by how many of its products the order contains; the best
           coverage wins (ties: most matched, then the later week)."""
    day = str(order.get("ordered_at") or "")[:10]
    best = None
    for week, w in weeks.items():
        if not (w["start"] <= day <= w["end"]):
            continue
        for prods in (w.get("products") or [], w.get("ever") or []):     # net adds, then everything ever added
            if not prods:
                continue
            hit = sum(1 for p in prods if any(_same(p, it) for it in order.get("items", [])))
            if hit < MIN_MATCHED or hit / len(prods) < MIN_COVERAGE:
                continue
            key = (hit / len(prods), hit, week)
            if best is None or key > best[0]:
                best = (key, week, f"cart-match {hit}/{len(prods)} items")
    return (best[1], best[2]) if best else (None, NO_MATCH)


def _net_products(changes: list[dict]) -> tuple[list[dict], list[dict]]:
    """(net, ever) cart products of a week: adds/swaps not later undone, and everything ever added (an order
    placed before a later `cart --undo` still matches the latter)."""
    ever, live = {}, {}
    for c in changes:                                    # ordered by id
        if c["action"] in ("add", "swap"):
            ever[c["bpn"]] = live[c["bpn"]] = {"bpn": c["bpn"], "name": c["name"]}
        elif c["action"] == "undo":
            live.pop(c["bpn"], None)
    return list(live.values()), list(ever.values())


def week_windows(conn=None) -> dict:
    out = {}
    plans = db.plans(conn=conn)
    for week in sorted({p["week"] for p in plans}):
        first = min(p["created_at"] for p in plans if p["week"] == week)[:10]
        start = (dt.date.fromisoformat(first) - dt.timedelta(days=SLACK_BEFORE)).isoformat()
        end = (dt.date.fromisoformat(week) + dt.timedelta(days=SLACK_AFTER)).isoformat()
        prods, ever = _net_products(db.cart_changes(week, conn=conn))
        rec = db.cart_record(week, conn=conn) or {}
        have = {p["bpn"] for p in prods}
        for bpn, name in (rec.get("names") or {}).items():
            if bpn not in have and bpn in (rec.get("added") or {}):
                prods.append({"bpn": bpn, "name": name})
        out[week] = {"start": start, "end": end, "products": prods, "ever": ever}
    return out


def _stamp(o: dict) -> str:
    d = o["date"]
    if o.get("source") == "api":
        return d.date().isoformat()                      # delivery date, midnight UTC
    return d.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")


def record_placed(week, resp, items=None, conn=None):
    """Record an order `mealprep weekly` just placed (resp: the placeOrder response)."""
    o = (resp or {}).get("order") or resp or {}
    num = o.get("orderNumber") or o.get("orderId")
    if not num:
        log.warning("placed order has no order number in the response; not recorded")
        return None
    db.record_order(str(num), week, dt.datetime.now().isoformat(timespec="seconds"), "mealprep",
                    items, "placed-by-mealprep", conn=conn)
    return str(num)


def _history_orders(log_fn=print) -> list[dict]:
    from vons import history as vh
    v = None
    try:
        from vons.client import Vons
        v = Vons(login_if_needed=False)
    except Exception as e:
        log_fn(f"orders: no live Vons session ({type(e).__name__}); using Gmail only")
    newest = vh.newest_email_date()  # full history only on the first run
    since = newest - dt.timedelta(days=7) if newest else None
    try:
        vh.export(v, log=log_fn, api=v is not None, since=since)
    except Exception as e:
        if v is None:
            raise
        log_fn(f"orders: API download failed ({e}); using Gmail only")
        vh.export(None, log=log_fn, api=False, since=since)
    return vh.orders()


def sync(orders_fn=None, log_fn=print, conn=None) -> list[dict]:
    """Record every Vons order not yet in the table; returns the new rows. `orders_fn() -> vons.history.orders()`."""
    rows = db.orders(conn=conn)
    known = {o["order_number"] for o in rows}
    found = (orders_fn or (lambda: _history_orders(log_fn)))()
    windows = week_windows(conn)
    new = []
    for r in rows:             # earlier misses may match now (a new plan, a fixed matcher); manual links never change
        if r["week"] is None and r["matched_by"] == NO_MATCH:
            week, how = match_order(r, windows)
            if week:
                db.record_order(r["order_number"], week, r["ordered_at"], r["source"], r["items"], how, conn=conn)
                new.append({"order_number": r["order_number"], "week": week, "matched_by": how})
    for o in found:
        num = str(o["order"])
        if num in known:
            continue
        items = [{"name": i["name"], "qty": i.get("qty"), "bpn": i.get("bpn")} for i in o["items"]]
        at = _stamp(o)
        week, how = match_order({"ordered_at": at, "items": items}, windows)
        db.record_order(num, week, at, o.get("source"), items, how, conn=conn)
        new.append({"order_number": num, "week": week, "matched_by": how})
    return new


def safe_sync(log_fn=lambda *a: None):
    """sync() for automatic runs: never raises."""
    try:
        return sync(log_fn=log_fn)
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        log.warning("orders sync failed: %s", e)
        return []


# ---- CLI ---------------------------------------------------------------------------------------

def _recipes(week) -> str:
    p = db.latest_plan(week) if week else None
    return " + ".join(p["recipes"]) if p else ""


def format_orders(rows) -> list[str]:
    return [f"#{o['order_number']:<10} {str(o['ordered_at'] or '')[:10]:<10}  {o['week'] or '-':<10}  "
            f"{_recipes(o['week']) or '(not a meal-prep order)':<60}  {o['matched_by'] or ''}" for o in rows]


def _cmd(args):
    sub = getattr(args, "orders_cmd", None)
    if sub == "sync":
        try:
            new = sync()
        except Exception as e:
            print(f"mealprep orders sync: {e}", file=sys.stderr)
            return 1
        print(f"{len(new)} new order(s) recorded" + "".join(
            f"\n  #{n['order_number']} -> {n['week'] or '-'} ({n['matched_by']})" for n in new))
        return 0
    if sub == "link":
        week = None if args.week.lower() in ("none", "-") else args.week
        if week and not db.plans(week):
            print(f"mealprep orders link: no plan for week {week}", file=sys.stderr)
            return 1
        old = next((o for o in db.orders() if o["order_number"] == args.order.lstrip("#")), None)
        if not old:
            print(f"mealprep orders link: order {args.order} is not recorded; run `mealprep orders sync`", file=sys.stderr)
            return 1
        db.record_order(old["order_number"], week, old["ordered_at"], old["source"], old["items"], "manual")
        print(f"#{old['order_number']} -> {week or 'not a meal-prep order'}")
        return 0
    rows = db.orders(week=getattr(args, "week_filter", None))
    if not rows:
        print("no orders recorded; run `mealprep orders sync`")
        return 0
    print("\n".join(format_orders(rows[:args.n] if args.n else rows)))
    return 0


def register(sub):
    p = sub.add_parser("orders", help="Vons orders and the meal-prep week each belongs to (list / sync / link)")
    p.add_argument("-n", type=int, default=15, help="how many to list (0: all; default 15)")
    p.add_argument("--week", dest="week_filter", help="only this week's orders")
    p.set_defaults(func=_cmd)
    s = p.add_subparsers(dest="orders_cmd")
    sp = s.add_parser("sync", help="download new Vons order emails and link each order to its week")
    sp.set_defaults(func=_cmd)
    lp = s.add_parser("link", help="manually set an order's week (WEEK none: not a meal-prep order)")
    lp.add_argument("order")
    lp.add_argument("week")
    lp.set_defaults(func=_cmd)
