"""CLI:  venv/bin/python -m walmart <command>

Everything runs as fetch() inside our own walmart.com tab of the automation Chrome (CDP :9333); see
walmart/transport.py. Calls are paced (>= 2 s apart); on a PerimeterX block the CLI stops and refuses calls
for 30 minutes (~/.config/walmart/cooldown).

  doctor                     tab, signed-in state, delivery store, cooldown, persisted-query hashes
  refresh-ops                re-learn the persisted-query hashes after a walmart.com deploy
  cart                       what's in the cart
  add ID [QTY]               add an item / set its quantity (ID = usItemId, shown by search/cart)
  remove ID                  take an item out
  search WORDS [-n K]        product search (delivery availability, price, unit price)
  pick N [QTY]               add result N of the last search to the cart
  orders                     past orders (none on this account yet)
  order N                    items in order N
  reorder N                  every item of a past order into the cart
  oos [-n K] [--swap]        unavailable cart lines, each with K (default 5) deliverable substitutes;
                             --swap replaces each with substitute 1
  swap OLD NEW [QTY]         replace unavailable item OLD with NEW (a usItemId, or K = candidate K of the last `oos`)
  usual [--refresh] [--add]  the Vons usual list mapped to Walmart items (cached/pinnable in map.json);
                             --add puts them in the cart
  map [BPN USITEMID|none]    show the Vons -> Walmart map; with two arguments, pin one
                             (none: no Walmart equivalent, e.g. a wrong-flavor match)
  compare [usual | vons-cart | vons-order N] [--json] [--refresh]
                             price the same lines at Vons and Walmart (live), with fees and the cheaper store;
                             --refresh re-maps every unpinned line
  checkout                   not yet
"""
import argparse
import json
import sys

from . import mapping, parse
from .client import Walmart, WalmartError
from .transport import CONF, Blocked, cooldown_remaining

LAST_SEARCH = CONF / "last_search.json"


def show_cart(c, out=print):
    for it in c["items"]:
        price = "unavailable" if not it["available"] else (f"${it['line']:.2f}" if it["line"] is not None else "?")
        out(f"  {it['usItemId']:>11}  {it['qty']:>3g} x {it['name'][:60]:60s} {price}")
    fee = "".join(f" + {f['label']} ${f['value']:.2f}" for f in c["fees"])
    thr = f", ${c['to_threshold']:.2f} to the ${c['threshold']:.0f} delivery minimum" if c.get("to_threshold") else ""
    out(f"  {len(c['items'])} items, subtotal ${c['subtotal']:.2f}{fee}, est. total ${c['total']:.2f}{thr}")


def cmd_doctor(w):
    import time
    left = cooldown_remaining()
    print(f"cooldown: {'none' if not left else f'{left / 60:.0f} min left'}")
    if left:
        return 1
    t0 = time.time()
    info = json.loads(w.t.tab.info())
    print(f"tab: {info['href'][:60]} ({info['title'][:40]})")
    c = w.cart()
    print(f"getCart ok in {time.time() - t0:.1f}s: {len(c['items'])} lines, cart id {c['id'][:8]}...")
    from .client import load_ops
    ops, ver = load_ops()
    print(f"platform version {ver[:24]}...; {len(ops)} ops known")
    s = w.slots()
    fee = parse.delivery_fee(s)
    print(f"slots ok: {sum(1 for x in s if x['available'])} of {len(s)} available, regular delivery fee {fee}")
    nd = w.orders_page("/orders")
    ok = bool(nd and "phRedesignInitialData" in json.dumps(nd)[:200000])
    print("signed in" if ok else "orders page did not load as signed in")
    return 0


def parse_args(argv):
    p = argparse.ArgumentParser(prog="walmart", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd")
    p.add_argument("args", nargs="*")
    p.add_argument("-n", type=int, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--add", action="store_true", help="usual: put the items in the cart")
    p.add_argument("--refresh", action="store_true", help="usual/compare: re-map even cached items")
    p.add_argument("--swap", action="store_true", help="oos: replace each unavailable item with its best substitute")
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--min", type=float, default=0.2)
    return p, p.parse_args(argv)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    p, a = parse_args(argv)
    if a.cmd == "checkout":
        print("walmart checkout: not yet (a later pass). Cart, compare and friends work; place orders on walmart.com.")
        return 2
    w = Walmart()
    try:
        return run(a, w, p) or 0
    except Blocked as e:
        print(f"STOPPED: {e}", file=sys.stderr)
        return 3
    except WalmartError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def run(a, w, p):
    arg = a.args
    if a.cmd == "doctor":
        return cmd_doctor(w)
    if a.cmd == "refresh-ops":
        from . import ops
        t = ops.refresh(w)
        print(f"{len(t)} operations learned; saved to {CONF / 'ops.json'}")
    elif a.cmd == "cart":
        show_cart(w.cart())
    elif a.cmd == "add":
        show_cart(w.set_qty(arg[0], float(arg[1]) if len(arg) > 1 else 1))
    elif a.cmd == "remove":
        show_cart(w.remove(arg[0]))
    elif a.cmd == "search":
        items = w.search(" ".join(arg), n=a.n or 10)
        CONF.mkdir(parents=True, exist_ok=True)
        LAST_SEARCH.write_text(json.dumps(items))
        for i, d in enumerate(items, 1):
            price = "?" if d["price"] is None else f"${d['price']:.2f}"
            flags = "" if d["delivery"] else ("out of stock" if not d["in_stock"] else "no delivery")
            if not d["store_item"]:
                flags = "marketplace " + flags
            print(f"  {i:>2}  {d['usItemId']:>11}  {price:>8}  {d['unit_text'] or '':>10}  {d['name'][:62]:62s} {flags}")
    elif a.cmd == "pick":
        try:
            items = json.loads(LAST_SEARCH.read_text())
        except (OSError, ValueError):
            raise SystemExit("no last search; run `walmart search WORDS` first")
        d = items[int(arg[0]) - 1]
        c = w.set_qty(d["usItemId"], float(arg[1]) if len(arg) > 1 else 1, name=d["name"], offer_id=d["offerId"])
        print(f"  {d['usItemId']}  {d['name']}")
        show_cart(c)
    elif a.cmd == "orders":
        nd = w.orders_page("/orders")
        orders = parse.parse_orders(nd) if nd else []
        if not orders:
            print("no orders on this account")
        for o in orders:
            print(f"  #{o['id']}  {o['date']}  {len(o['items'])} items  {o['total']}")
    elif a.cmd in ("order", "reorder"):
        nd = w.orders_page(f"/orders/{arg[0]}")
        lines = parse.order_lines(nd) if nd else []
        if not lines:
            raise WalmartError(f"order {arg[0]}: no items found (the account has no orders, or the page changed)")
        if a.cmd == "order":
            for l in lines:
                print(f"  {l['usItemId']:>11}  {l['qty']:g} x {l['name']}")
        else:
            c = None
            for l in lines:
                try:
                    c = w.set_qty(l["usItemId"], l["qty"], name=l["name"], offer_id=l.get("offerId"), fresh=False)
                except Exception as e:
                    print(f"  could not add {l['name']}: {e}", file=sys.stderr)
            if c:
                show_cart(w.cart())
    elif a.cmd == "oos":
        from . import oos
        oos.report(w, n=a.n or 5, do_swap=a.swap)
        if a.swap:
            show_cart(w.cart())
    elif a.cmd == "swap":
        from . import oos
        d = oos.swap_cli(w, arg[0], arg[1], float(arg[2]) if len(arg) > 2 else None)
        print(f"  {arg[0]} -> {d['usItemId']}  {d['name']}")
        show_cart(w.cart())
    elif a.cmd == "usual":
        from . import usual, vonsside
        rows = vonsside.usual_rows(a.days, a.min)
        print(f"{len(rows)} Vons usual items (>= {a.min:.0%} of orders in the last {a.days} days)")
        pairs = usual.map_rows(w, rows, force=a.refresh)
        usual.show(pairs)
        if a.add:
            added, skipped = usual.add_to_cart(w, pairs)
            for r, why in skipped:
                print(f"  not added: {r['name']}  {why}", file=sys.stderr)
            show_cart(w.cart())
            print("out of stock:")
            from . import oos
            oos.report(w)
    elif a.cmd == "map":
        if len(arg) >= 2:
            e = mapping.pin(w, arg[0], arg[1])
            if not e["usItemId"]:
                print(f"pinned {arg[0]} ({e['vons_name']}) as having no Walmart equivalent")
                return 0
            print(f"pinned {arg[0]} -> {e['usItemId']}  {e['name']}  ${e['price']:.2f}  factor {e['factor']}")
        else:
            m = mapping.load_map()
            for bpn, e in sorted(m.items(), key=lambda kv: kv[1].get("vons_name", "")):
                tgt = f"{e['usItemId']:>11}  ${e['price']:>6.2f}  {e['name'][:50]}" if e.get("usItemId") else "NO MATCH"
                print(f"  {bpn:>10}  {e['vons_name'][:40]:40s} -> {tgt}  {'pinned' if e.get('pinned') else ''}")
            print(f"{sum(1 for e in m.values() if e.get('usItemId'))}/{len(m)} mapped ({mapping.MAP})")
    elif a.cmd == "compare":
        from . import compare, vonsside
        what = arg[0] if arg else "usual"
        if what == "usual":
            rows, title = vonsside.usual_rows(a.days, a.min), "Vons usual list"
        elif what == "vons-cart":
            rows, title = vonsside.cart_rows(), "Vons cart"
        elif what == "vons-order" and len(arg) > 1:
            rows, title = vonsside.order_rows(arg[1]), f"Vons order {arg[1]}"
        else:
            p.error("compare [usual | vons-cart | vons-order N]")
        if not rows:
            print(f"{title}: nothing to compare (empty)")
            return 1
        res = compare.run(w, rows, force=a.refresh)
        if a.json:
            print(json.dumps(res, indent=1))
        else:
            compare.format_report(res, title)
    else:
        p.error(f"unknown command {a.cmd}")


if __name__ == "__main__":
    sys.exit(main())
