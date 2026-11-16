"""CLI:  venv/bin/python -m vons <command>

  login                      sign the automation Chrome in (emailed code, read from Gmail)
  orders                     recent online orders (~90 days)
  order N                    items in order N
  receipts [-n K]            itemized receipts from Gmail (older history, with prices)
  cart                       what's in the cart
  add BPN [QTY]              add an item / set its quantity (BPN = product id, see `orders`/`order`)
  remove BPN                 take an item out
  reorder N                  put every item from order N into the cart
  search WORDS [-n K]        product search, through the Vons app in the Android emulator
                             (the web search API is dropped on the home connection; --api tries it anyway)
  pick N [QTY]               add result N of the last search to the cart (taps the app, learns the product id)
  app-login                  sign the emulator's Vons app in (emailed code, read from Gmail)
  export                     download order history (Gmail order emails + the order API) to ~/.config/vons/history
  usual [--days D] [--min S] [--add]
                             items bought in at least S (default 0.2) of the orders in the last D days
                             (default 365), with product ids; --add puts them in the cart
  oos [-n K] [--swap]        out-of-stock cart items, each with K (default 5) in-stock substitutes
                             (no-app search); --swap replaces each with substitute 1
  swap OLD NEW [QTY]         replace out-of-stock item OLD with NEW (a product id, or K = candidate K
                             of the last `oos`); remembered and ranked first next time
  slots --pick [-n K]        ranked 1-hour delivery windows from Google Calendar (calendar_slots.py);
                             first `slots --auth-url`, then `slots --exchange URL`
  doctor                     connectivity check (run it when the site won't load)
  payment list|add|default LAST4
                             saved cards on the account; add the card in config.yaml `card_file`; set the default
  checkout [--slot N] [--place [--yes]]
                             delivery slot, tip, saved card, full review; dry run unless --place
"""
import argparse
import json
import sys

from . import doctor, emu, history, oos, receipts
from .client import Vons, cart_items
from . import config
from .session import login


def show_cart(c):
    items = cart_items(c)
    for it in items:
        price = f"${it['totalPrice']:.2f}" if it.get("isAvailable", True) else "unavailable"
        print(f"  {it['itemId']:>10}  {it['qty']:>3} x {it['name'][:60]:60s} {price}")
    s = c.get("multiCartSummary", {})
    print(f"  {len(items)} items, subtotal ${s.get('transactionTotal', 0):.2f}, est. total ${s.get('finalTransactionTotal', 0):.2f}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["checkout"]:  # own flags (--place, --yes, --slot); see vons/checkout.py
        from . import checkout
        return checkout.main(argv[1:])
    if argv[:1] == ["calendar-sync"]:  # delivery events on Google Calendar; see vons/calendar_events.py
        from . import calendar_events
        return calendar_events.main(argv[1:])
    if argv[:1] == ["payment"]:  # wallet: list / add / default; see vons/wallet.py
        from . import wallet
        return wallet.main(argv[1:])
    p = argparse.ArgumentParser(prog="vons", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd")
    p.add_argument("args", nargs="*")
    p.add_argument("-n", type=int, default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--api", action="store_true", help="search via the web API instead of the app")
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--min", type=float, default=0.2)
    p.add_argument("--add", action="store_true", help="usual: put the items in the cart")
    p.add_argument("--swap", action="store_true", help="oos: replace each out-of-stock item with its best substitute")
    p.add_argument("--pick", action="store_true", help="slots: ranked delivery windows from Google Calendar")
    p.add_argument("--auth-url", action="store_true", help="slots: print the calendar.readonly consent URL")
    p.add_argument("--exchange", help="slots: redirect URL from the consent, saves the token")
    a = p.parse_args(argv)

    if a.cmd == "slots":
        from . import calendar_slots
        calendar_slots.cli(a); return

    if a.cmd == "login":
        login(); print("signed in"); return
    if a.cmd == "app-login":
        print(emu.app_login(config.require("account_email"))); return
    if a.cmd == "search" and not a.api:
        for i, d in enumerate(emu.search(" ".join(a.args), n=a.n or 10), 1):
            flags = " ".join(f for f in ("buy again" if d["buy_again"] else "", "sponsored" if d["sponsored"] else "",
                                         d["deal"] or "") if f)
            price = "" if d["price"] is None else f"${d['price']:.2f}" + ("/lb" if d.get("per_lb") else "")
            print(f"  {i:>2}  {price:>9}  {d['name'][:60]:60s} {d['size'] or '':12s} {flags}")
        return
    if a.cmd == "doctor":
        doctor.report(doctor.run()); return
    if a.cmd == "receipts":
        for r in receipts.receipts(limit=a.n or 10):
            if a.json:
                print(json.dumps(r)); continue
            print(f"#{r['order']}  {r['email_date'][:16]}  total ${r['totals'].get('Total', 0):.2f}")
            for it in r["items"]:
                print(f"    {it['qty']:g} x {it['name'][:60]:60s} ${it['price']:.2f}")
        return

    v = Vons()
    if a.cmd == "orders":
        for o in v.orders():
            print(f"#{o['orderNumber']}  {o['deliveryDate']}  {o['event']:10s} {o['itemCount']:>3} items  ${o['orderTotal']}")
    elif a.cmd == "order":
        if a.json:
            print(json.dumps(v.order(a.args[0]), indent=1)); return
        for bpn, q, desc in v.order_lines(a.args[0]):
            print(f"  {bpn:>10}  {q:g} x {desc}")
    elif a.cmd == "cart":
        show_cart(v.cart())
    elif a.cmd == "add":
        show_cart(v.set_qty(a.args[0], float(a.args[1]) if len(a.args) > 1 else 1))
    elif a.cmd == "remove":
        show_cart(v.remove(a.args[0]))
    elif a.cmd == "reorder":
        c = None
        for bpn, q, desc in v.order_lines(a.args[0]):
            try:
                c = v.set_qty(bpn, q)
            except Exception as e:
                print(f"  could not add {desc}: {e}", file=sys.stderr)
        if c:
            show_cart(c)
    elif a.cmd == "export":
        history.export(v)
    elif a.cmd == "usual":
        hist = history.orders()
        rows, n = history.usual(a.days, a.min, hist)
        known = history.known_ids(hist)
        print(f"{len(rows)} items in >= {a.min:.0%} of {n} orders (last {a.days} days, {len(hist)} orders on file)")
        for r in rows:
            hit = history.resolve(r["name"], known)
            r["bpn"] = hit["bpn"]
            print(f"  {r['share']:4.0%}  {r['qty']:g} x {r['name'][:58]:58s} {r['bpn'] or '-':>10}  {hit['how']}")
        if a.add:
            added, skipped = history.fill_cart(rows, v)
            for r in skipped:
                print(f"  not added: {r['name']}  {r.get('error', 'no product id')}", file=sys.stderr)
            show_cart(v.cart())
            print("out of stock:")
            oos.report(v)
    elif a.cmd == "oos":
        oos.report(v, n=a.n or 5, do_swap=a.swap)
        if a.swap:
            show_cart(v.cart())
    elif a.cmd == "swap":
        d = oos.swap_cli(v, a.args[0], a.args[1], float(a.args[2]) if len(a.args) > 2 else None)
        print(f"  {a.args[0]} -> {d['pid']}  {d['name']}")
        show_cart(v.cart())
    elif a.cmd == "pick":
        bpn, name = emu.pick(int(a.args[0]), v)
        if len(a.args) > 1:
            v.set_qty(bpn, float(a.args[1]))
        print(f"  {bpn}  {name}")
        show_cart(v.cart())
    elif a.cmd == "search":
        for d in v.search(" ".join(a.args), rows=a.n or 20):
            print(f"  {d.get('pid'):>10}  ${d.get('price')}  {d.get('name')}")
    else:
        p.error(f"unknown command {a.cmd}")


if __name__ == "__main__":
    main()
