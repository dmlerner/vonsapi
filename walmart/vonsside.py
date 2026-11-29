"""Read-only Vons helpers for `walmart usual` / `walmart compare`: the usual list, live prices, cart and
order lines. Never changes the Vons cart: only vons.history reads, vons.direct search, vons cart/order GETs.
"""
import re

from vons import history
from vons.direct import search as vons_search
from vons.history import norm


def usual_rows(days=365, min_share=0.2, log=print):
    """The Vons usual list, one row per product id: {name, bpn, qty, share}. Rows with no id are dropped
    (and reported through log). Same list as `vons usual`."""
    hist = history.orders()
    rows, n = history.usual(days, min_share, hist)
    known = history.known_ids(hist)
    out, seen = [], set()
    for r in rows:
        hit = history.resolve(r["name"], known, log=log)
        bpn = hit["bpn"]
        if not bpn:
            log(f"  no Vons product id for {r['name']}")
            continue
        if bpn in seen:      # two old names for one product (rows come most frequent first)
            continue
        seen.add(bpn)
        out.append({"name": hit.get("name") or r["name"], "order_name": r["name"], "bpn": str(bpn),
                    "qty": max(1, round(r["qty"])), "share": r["share"]})
    return out


def _doc_price(d):
    return {"bpn": str(d["pid"]), "name": d["name"], "price": d.get("price"), "base_price": d.get("basePrice"),
            "available": (d.get("channelInventory") or {}).get("delivery", d.get("inventoryAvailable")) == "1"}


def live_price(bpn, name, log=print):
    """{bpn, name, price, available} for a Vons product from the no-app search, or None if the search
    doesn't list that product id (tries the full name, then the name without its size)."""
    for q in dict.fromkeys([name, re.sub(r"\s+-\s+[\d.].*$", "", name)]):
        for d in vons_search(q, rows=20, log=log):
            if str(d["pid"]) == str(bpn):
                return _doc_price(d)
    return None


def cart_rows():
    """The Vons cart as rows with prices from the cart itself."""
    from vons.client import Vons, cart_items
    out = []
    for it in cart_items(Vons().cart()):
        qty = it.get("qty") or 1
        total = it.get("totalPrice")
        out.append({"name": it["name"], "bpn": str(it["itemId"]), "qty": qty,
                    "vons": {"bpn": str(it["itemId"]), "name": it["name"],
                             "price": round(total / qty, 4) if total is not None else None,
                             "available": it.get("isAvailable", True) and not it.get("isOOS")}})
    return out


def order_rows(order_number):
    from vons.client import Vons
    return [{"name": desc, "bpn": str(bpn), "qty": q} for bpn, q, desc in Vons().order_lines(order_number)]
