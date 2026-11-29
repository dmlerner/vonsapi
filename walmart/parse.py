"""Pure parsers for walmart.com responses (no network): cart, search __NEXT_DATA__, slots, orders."""
import json
import re

from .units import parse_size, parse_unit_price


def _val(x):
    return x.get("value") if isinstance(x, dict) else None


def _money(s):
    """'$9.95' -> 9.95, '$0' -> 0.0, anything else -> None."""
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)", s or "")
    return float(m.group(1)) if m else None


# ---- cart --------------------------------------------------------------------------------------------

def parse_cart(resp):
    """getCart / updateItems answer -> {id, items, subtotal, total, fees, threshold, to_threshold, errors}.
    Items: usItemId, offerId, name, qty, price (each), line (qty x price), unit_price, status, available."""
    c = ((resp or {}).get("data") or {}).get("cart")
    if not c:
        raise ValueError("no cart in response")
    oos_lines = set()
    errors = []
    for e in (c.get("checkoutableErrors") or []) + (c.get("errorLineItems") or []):
        errors.append(e.get("code"))
        if e.get("code") == "OUT_OF_STOCK":
            oos_lines.update(e.get("itemIds") or [])
    items = []
    for li in c.get("lineItems") or []:
        p, pi = li.get("product") or {}, li.get("priceInfo") or {}
        status = p.get("availabilityStatus")   # absent in the updateItems answer
        items.append({
            "lineId": li.get("id"), "usItemId": str(p.get("usItemId")), "offerId": p.get("offerId"),
            "name": p.get("name") or "?", "brand": p.get("brand"), "qty": li.get("quantity") or 0,
            "price": _val(pi.get("itemPrice")), "line": _val(pi.get("linePrice")),
            "unit_price": (pi.get("unitPrice") or {}).get("displayValue"),
            "status": status, "department": p.get("departmentName"), "sales_unit": p.get("salesUnit"),
            "available": status in (None, "IN_STOCK") and li.get("id") not in oos_lines,
            "grocery": p.get("fulfillmentType") == "STORE"})
    pd = c.get("priceDetails") or {}
    fees = []
    for f in pd.get("fees") or []:
        if isinstance(f, dict) and f.get("value") is not None:
            fees.append({"label": f.get("label") or "fee", "value": f["value"]})
    return {"id": c.get("id"), "items": items, "subtotal": _val(pd.get("subTotal")) or 0.0,
            "total": _val(pd.get("grandTotal")) or 0.0, "fees": fees,
            "threshold": _val(pd.get("minimumThreshold")), "to_threshold": _val(pd.get("balanceToMinimumThreshold")),
            "count": pd.get("totalItemQuantity") or 0, "errors": errors}


def oos_items(cart):
    return [it for it in cart["items"] if not it["available"]]


# ---- search --------------------------------------------------------------------------------------------

def _price_lines(item):
    out = {}
    for line in ((item.get("priceInfo") or {}).get("priceDetails") or {}).get("priceLines") or []:
        for v in line.get("values") or []:
            out.setdefault(line.get("lineType"), v.get("value"))
    return out


def parse_item(it):
    """One search-result Product -> flat dict, or None for ad / placeholder tiles."""
    if it.get("__typename") != "Product" or not it.get("usItemId"):
        return None
    lines = _price_lines(it)
    price = it.get("price")
    if price is None and lines.get("CURRENT_PRICE"):
        try:
            price = float(lines["CURRENT_PRICE"])
        except ValueError:
            price = None
    unit = parse_unit_price(lines.get("UNIT_PRICE"))
    seller = it.get("sellerName") or ""
    status = it.get("availabilityStatus") or (it.get("availabilityStatusV2") or {}).get("value")
    delivery = any(f.get("fulfillment") == "DELIVERY" and f.get("fulfillmentMethods")
                   for f in it.get("fulfillmentSummary") or [])
    store = seller in ("Walmart.com", "") and it.get("fulfillmentType") == "STORE"
    name = it["name"]
    return {"usItemId": str(it["usItemId"]), "offerId": it.get("offerId"), "name": name,
            "brand": it.get("brand") or it.get("productBrand"), "price": price,
            "unit_price": unit[0] if unit else None, "unit": unit[1] if unit else None,
            "unit_text": lines.get("UNIT_PRICE"), "size": parse_size(name), "seller": seller,
            "status": status, "can_add": bool(it.get("canAddToCart", True)), "store_item": store,
            "in_stock": status == "IN_STOCK", "delivery": bool(store and status == "IN_STOCK" and delivery),
            "sold_by_weight": "WEIGHT" in (it.get("salesUnit") or "") and "EACH" not in (it.get("salesUnit") or ""),
            "sales_unit": it.get("salesUnit"), "rating": it.get("averageRating")}


def parse_search(next_data):
    """__NEXT_DATA__ of /search -> [item dict] in page order (primary stack first), no duplicates."""
    stacks = (((next_data.get("props") or {}).get("pageProps") or {}).get("initialData") or {}) \
        .get("searchResult", {}).get("itemStacks") or []
    out, seen = [], set()
    for st in stacks:
        for raw in st.get("items") or []:
            it = parse_item(raw)
            if it and it["usItemId"] not in seen:
                seen.add(it["usItemId"])
                out.append(it)
    return out


def parse_product_page(next_data):
    """__NEXT_DATA__ of /ip/<id> -> the same flat item dict as a search result, or None."""
    d = (((next_data.get("props") or {}).get("pageProps") or {}).get("initialData") or {}).get("data") or {}
    p = d.get("product")
    if not p:
        return None
    pi = p.get("priceInfo") or {}
    raw = dict(p, __typename="Product", price=(pi.get("currentPrice") or {}).get("price"),
               sellerName=p.get("sellerName") or "")
    it = parse_item(raw)
    if it:
        unit = parse_unit_price((pi.get("unitPrice") or {}).get("priceString"))
        it.update(unit_price=unit[0] if unit else None, unit=unit[1] if unit else None)
    return it


# ---- slots ---------------------------------------------------------------------------------------------

def parse_slots(resp):
    """getSlots answer -> [{day, kind, start, end, available, fee, member_fee, express}], one per slot."""
    days = (((resp or {}).get("data") or {}).get("slots") or {}).get("slotDays") or []
    out = []
    for d in days:
        for s in d.get("eachDaySlots") or []:
            price = s.get("price") or {}
            express = "EXPRESS" in (s.get("fulfillmentType") or "")
            out.append({
                "day": d.get("day"), "kind": "express" if express else "regular",
                "start": s.get("startTime"), "end": s.get("endTime"), "available": bool(s.get("available")),
                "sla": (s.get("sla") or {}).get("displayValue"),
                "fee": _val(price.get("total")) if express else _money((price.get("baseFee") or {}).get("displayValue")),
                "member_fee": _money((price.get("memberBaseFee") or {}).get("displayValue")),
                "total": _val(price.get("total"))})
    return out


def delivery_fee(slots):
    """The non-member fee for a regular 2-hour delivery window: cheapest available regular slot, else any."""
    regular = [s for s in slots if s["kind"] == "regular" and s["fee"] is not None]
    avail = [s for s in regular if s["available"]] or regular
    return min((s["fee"] for s in avail), default=None)


# ---- orders ----------------------------------------------------------------------------------------------

def parse_orders(next_data):
    """__NEXT_DATA__ of /orders -> list of {id, date, total, items}. Empty when the account has no orders.
    Walmart's purchase-history payload hasn't been seen with data yet (the account had no orders on
    2026-11-15), so this walks for 'orderGroups'/'orders' lists and reads what it recognizes."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            for k in ("orderGroups", "orders", "purchaseHistory"):
                v = o.get(k)
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    found.extend(v)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(next_data)
    out = []
    for g in found:
        oid = g.get("orderId") or g.get("id") or g.get("displayId")
        if not oid:
            continue
        items = []
        for it in g.get("items") or g.get("lineItems") or []:
            p = it.get("product") or it
            us = p.get("usItemId") or it.get("usItemId")
            if us:
                items.append({"usItemId": str(us), "name": p.get("name") or "?", "qty": it.get("quantity") or 1,
                              "offerId": p.get("offerId")})
        out.append({"id": str(oid), "date": g.get("orderDate") or g.get("displayDate") or "",
                    "total": _val(g.get("total")) or g.get("total"), "items": items})
    return out


def order_lines(next_data):
    """Items in an order page's __NEXT_DATA__: [{usItemId, offerId, name, qty}] (walks for product dicts)."""
    out, seen = [], set()

    def walk(o, qty=None):
        if isinstance(o, dict):
            p = o.get("product") if isinstance(o.get("product"), dict) else o
            us = p.get("usItemId")
            if us and p.get("name") and str(us) not in seen:
                seen.add(str(us))
                out.append({"usItemId": str(us), "offerId": p.get("offerId"), "name": p["name"],
                            "qty": o.get("quantity") or p.get("quantity") or 1})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(next_data)
    return out


def dumps(x):
    return json.dumps(x, indent=1, default=str)
