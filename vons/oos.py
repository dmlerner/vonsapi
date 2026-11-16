"""Out-of-stock cart items and in-stock substitutes for them, with no app and no AI.

The cart marks a line it can't deliver with isOOS / unavailableReason ("catalog out of stock").
For each one, `candidates` runs the no-app search (vons.direct) a few ways (the name without its
size, the name without its first word, which is usually the brand, and the item's shelf name),
keeps what the delivery channel has in stock, and ranks it:

- same shelf (shelfId, e.g. "Hispanic Appetizers") over same aisle over anything else,
- name word overlap (sizes and filler words left out), same first word (brand),
- size close to the original's, and products bought before.

A substitute that was picked once (`swap`, or `oos --swap`) is remembered in SUBS and ranked
first the next time that item is out. Edit SUBS to pin a different one.
"""
import json
import math
import re

from .client import cart_items
from .direct import search
from .history import _words
from .session import CONF

SUBS = CONF / "subs.json"  # {oos bpn: {"name": ..., "subs": [{"bpn", "name"}, ...]}}, best first
LAST = CONF / "oos_last.json"  # the last `oos` listing, so `swap OLD K` can name candidate K
FILLER = {"oz", "fl", "lb", "count", "ct", "pack", "size", "family", "each", "the", "and", "with", "-"}


def out_of_stock(cart):
    return [it for it in cart_items(cart) if it.get("isOOS") or it.get("isAvailable") is False]


def base_name(name):
    """'Kerrygold Cheese Reserve Cheddar - 7 Oz' -> 'Kerrygold Cheese Reserve Cheddar'."""
    return re.sub(r"\s+-\s+[\d.].*$", "", name).strip()


def _key_words(name):
    return {w for w in _words(base_name(name)) if w not in FILLER and not re.fullmatch(r"[\d.]+", w)}


def _size(x):
    """(amount, unit) from a cart line or a search doc, or None."""
    amt = x.get("itemSizeQty") or x.get("dispItemSizeQty")
    unit = (x.get("unitOfMeasure") or x.get("dispUnitOfMeasure") or "").upper()
    try:
        return (float(amt), unit) if float(amt) > 0 else None
    except (TypeError, ValueError):
        return None


def _in_stock(d):
    return (d.get("channelInventory") or {}).get("delivery", d.get("inventoryAvailable")) == "1"


def load_subs():
    return json.loads(SUBS.read_text()) if SUBS.exists() else {}


def remember(old, new):
    """Record new (a search doc or cart line) as the first-choice substitute for old (a cart line)."""
    subs = load_subs()
    entry = subs.setdefault(str(old["itemId"]), {"name": old["name"], "subs": []})
    bpn = str(new.get("pid") or new.get("itemId"))
    entry["subs"] = [{"bpn": bpn, "name": new["name"]}] + [s for s in entry["subs"] if s["bpn"] != bpn]
    SUBS.write_text(json.dumps(subs, indent=1))


def score(item, d, pinned=()):
    shelf = str(item.get("shelfId") or "")
    s = 0.0
    if d.get("idOfShelf") == shelf:
        s += 1.0
    elif shelf and d.get("idOfAisle") and shelf.startswith(d["idOfAisle"]):
        s += 0.3
    a, b = _key_words(item["name"]), _key_words(d["name"])
    s += 1.5 * len(a & b) / max(1, len(a | b))
    if item["name"].split()[0].lower() == d["name"].split()[0].lower():
        s += 0.3
    sa, sb = _size(item), _size(d)
    if sa and sb and sa[1] == sb[1]:
        s -= 0.3 * min(2, abs(math.log(sb[0] / sa[0])))
    if d.get("pastPurchased"):
        s += 0.2
    if str(d["pid"]) in pinned:
        s += 10 - list(pinned).index(str(d["pid"]))
    return s


def candidates(item, in_cart=(), n=5, log=print):
    """In-stock substitutes for one OOS cart line, best first: [(score, doc)]."""
    pinned = [s["bpn"] for s in load_subs().get(str(item["itemId"]), {}).get("subs", [])]
    pinned_names = [s["name"] for s in load_subs().get(str(item["itemId"]), {}).get("subs", [])]
    base = base_name(item["name"])
    queries = [base_name(p) for p in pinned_names] + [base, " ".join(base.split()[1:]), item.get("shelfName")]
    docs, seen_q = {}, set()
    for q in queries:
        if not q or q.lower() in seen_q:
            continue
        seen_q.add(q.lower())
        for d in search(q, rows=30, log=log):
            docs.setdefault(str(d["pid"]), d)
    skip = {str(item["itemId"])} | {str(b) for b in in_cart}
    ranked = sorted(((score(item, d, pinned), d) for pid, d in docs.items()
                     if pid not in skip and _in_stock(d)), key=lambda t: -t[0])
    return ranked[:n]


def swap_qty(item, d):
    """Same amount of food: scale the quantity by size when both are in the same unit."""
    sa, sb = _size(item), _size(d)
    qty = item.get("qty") or 1
    if sa and sb and sa[1] == sb[1] and item.get("sellByWeight") != "W":
        return max(1, round(qty * sa[0] / sb[0]))
    return qty


def swap(v, item, d, qty=None):
    """Replace OOS cart line `item` with product `d` (search doc), and remember the choice."""
    v.set_qty(d["pid"], qty or swap_qty(item, d))
    v.remove(item["itemId"])
    remember(item, d)


def report(v, n=5, do_swap=False, log=print):
    """Print each OOS cart line with its candidates; with do_swap, take candidate 1 for each."""
    cart = v.cart()
    oos = out_of_stock(cart)
    in_cart = [it["itemId"] for it in cart_items(cart)]
    last = {}
    if not oos:
        log("  nothing in the cart is out of stock")
    for item in oos:
        log(f"  OUT  {item['itemId']:>10}  {item['qty']:g} x {item['name'][:60]}  ({item.get('unavailableReason', 'unavailable')}, {item.get('shelfName')})")
        ranked = candidates(item, in_cart, n, log=log)
        last[str(item["itemId"])] = {"item": item, "docs": [d for _, d in ranked]}
        for k, (sc, d) in enumerate(ranked, 1):
            log(f"    {k}. {d['pid']:>10}  ${d.get('price', 0):>6.2f}  {d['name'][:60]:60s} {d.get('shelfName', '')[:22]:22s} {sc:.2f}")
        if not ranked:
            log("    no in-stock substitute found")
        elif do_swap:
            d = ranked[0][1]
            swap(v, item, d)
            log(f"    swapped in {d['pid']} x{swap_qty(item, d)}")
    LAST.write_text(json.dumps(last))
    return oos


def swap_cli(v, old, new, qty=None):
    """`swap OLD NEW`: NEW is a product id, or K (< 1000) for candidate K of the last `oos` run."""
    last = json.loads(LAST.read_text()) if LAST.exists() else {}
    if str(old) not in last:
        raise SystemExit(f"{old} is not in the last `oos` listing; run `vons oos` first")
    item, docs = last[str(old)]["item"], last[str(old)]["docs"]
    if int(new) < 1000:
        d = docs[int(new) - 1]
    else:
        d = next((x for x in docs if str(x["pid"]) == str(new)), None) or {"pid": str(new), "name": str(new)}
    swap(v, item, d, qty)
    return d
