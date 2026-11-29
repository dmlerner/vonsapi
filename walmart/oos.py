"""Unavailable cart lines and in-stock substitutes, deterministic, same idea as vons/oos.py.

For each cart line Walmart can't deliver (availability not IN_STOCK, or the cart's OUT_OF_STOCK error) search
walmart.com (the name without its size, the name without its first word) and rank the deliverable store items by
walmart.mapping.score (key-word overlap, brand, size, delivery, rank). A substitute picked once (`swap`,
`oos --swap`) is remembered in ~/.config/walmart/subs.json and ranked first next time; edit it to pin.
`oos --swap` and `swap` change the cart; plain `oos` only reads.
"""
import json

from . import mapping, parse
from .transport import CONF

SUBS = CONF / "subs.json"       # {usItemId: {"name", "subs": [{"usItemId", "name"}]}}, best first
LAST = CONF / "oos_last.json"   # the last `oos` listing, so `swap OLD K` can name candidate K


def _load(p):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def candidates(w, item, in_cart=(), n=5, log=print):
    """[(score, item dict)] deliverable substitutes for one unavailable cart line, best first."""
    subs = _load(SUBS).get(item["usItemId"], {}).get("subs", [])
    pinned = [s["usItemId"] for s in subs]
    qs = [mapping.base_name(s["name"]) for s in subs] + mapping.queries(item["name"])
    docs = {}
    for q in dict.fromkeys(q for q in qs if q):
        for d in w.search(q, n=30):
            docs.setdefault(d["usItemId"], d)
    skip = {item["usItemId"]} | {str(x) for x in in_cart}
    vsize = None
    ranked = []
    for rank, (us, d) in enumerate(docs.items()):
        if us in skip or not d.get("delivery") or d.get("price") is None or not d.get("store_item"):
            continue
        s = mapping.score(item["name"], d, rank, vsize)
        if us in pinned:
            s += 10 - pinned.index(us)
        ranked.append((s, d))
    ranked.sort(key=lambda t: -t[0])
    return ranked[:n]


def swap_qty(item, d):
    """Same amount of food: scale the quantity by package size when both sizes are known."""
    from . import units
    f = mapping.qty_factor(units.parse_size(item["name"]), d.get("size") or {})
    return mapping.scaled_qty(item["qty"] or 1, f)


def remember(old, new):
    subs = _load(SUBS)
    e = subs.setdefault(old["usItemId"], {"name": old["name"], "subs": []})
    e["subs"] = [{"usItemId": new["usItemId"], "name": new["name"]}] + [s for s in e["subs"] if s["usItemId"] != new["usItemId"]]
    CONF.mkdir(parents=True, exist_ok=True)
    SUBS.write_text(json.dumps(subs, indent=1))


def swap(w, item, d, qty=None):
    w.set_qty(d["usItemId"], qty or swap_qty(item, d), name=d["name"], offer_id=d["offerId"], fresh=False)
    w.remove(item["usItemId"], fresh=False)
    remember(item, d)


def report(w, n=5, do_swap=False, log=print):
    cart = w.cart()
    bad = parse.oos_items(cart)
    in_cart = [it["usItemId"] for it in cart["items"]]
    last = {}
    if not bad:
        log("  nothing in the cart is out of stock")
    for item in bad:
        log(f"  OUT  {item['usItemId']:>11}  {item['qty']:g} x {item['name'][:60]}  ({item['status']})")
        ranked = candidates(w, item, in_cart, n, log=log)
        last[item["usItemId"]] = {"item": item, "docs": [d for _, d in ranked]}
        for k, (sc, d) in enumerate(ranked, 1):
            log(f"    {k}. {d['usItemId']:>11}  ${d['price']:>7.2f}  {d['name'][:60]:60s} {sc:.2f}")
        if not ranked:
            log("    no deliverable substitute found")
        elif do_swap:
            d = ranked[0][1]
            swap(w, item, d)
            log(f"    swapped in {d['usItemId']} x{swap_qty(item, d)}")
    CONF.mkdir(parents=True, exist_ok=True)
    LAST.write_text(json.dumps(last))
    return bad


def swap_cli(w, old, new, qty=None):
    """`swap OLD NEW`: NEW is a usItemId, or K (< 1000) for candidate K of the last `oos` run."""
    last = _load(LAST)
    if str(old) not in last:
        raise SystemExit(f"{old} is not in the last `oos` listing; run `walmart oos` first")
    item, docs = last[str(old)]["item"], last[str(old)]["docs"]
    if int(new) < 1000:
        d = docs[int(new) - 1]
    else:
        d = next((x for x in docs if x["usItemId"] == str(new)), None) or w.lookup(str(new))
    swap(w, item, d, qty)
    return d
