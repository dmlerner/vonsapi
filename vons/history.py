"""Everything the account has bought, saved locally, and the "usual" order derived from it.

Sources (all saved under ~/.config/vons/history/ so later runs only fetch what's new):
- API: online orders from the last ~90 days, with product ids (bpn) and quantities.
- Gmail: every vons.com order email ("placed", "confirmation", "ready", "receipt", ...). They all
  carry the same "Order Details" block that receipts.parse_receipt reads. Names and quantities,
  no product ids. Two layouts: 2024 on, "2x / name / $price" on separate lines; 2022-23,
  "name2$price" on one line. Several emails per order (placed, edited, receipt); the last one
  wins, receipts and "delivered" emails over the rest, since they list what actually arrived.
In-store purchases aren't covered: /order-account/api/instore answers 400 for this account.
"""
import json
import re
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .receipts import _gmail, _text, parse_receipt
from .session import CONF

DIR = CONF / "history"
EMAILS = DIR / "emails"          # <message id>.json: raw text lines + parsed order
API_ORDERS = DIR / "api_orders"  # <order number>.json: list entry + detail call
PRODUCTS = DIR / "products.json"  # normalized name -> {bpn, name, how}
ORDER_MAIL = 'in:anywhere from:vons.com (subject:order OR subject:receipt OR subject:substitutions)'  # in:anywhere: Gmail has been filing Vons mail as spam (2026-09 on)


def norm(name):
    return re.sub(r"\s+", " ", name).strip().lower()


# ---- download ----------------------------------------------------------------

def export(v=None, log=print, api=True, since=None):
    """Fetch what's new from Gmail and the order API into DIR. Safe to rerun. api=False: Gmail only
    (no Vons session needed; v=None then does not open one). since: a date; only list emails
    after it (fast incremental refresh; listing the whole mailbox history takes ~90 s). An absolute
    date, because Gmail's relative newer_than: can disagree with this machine's clock."""
    EMAILS.mkdir(parents=True, exist_ok=True)
    API_ORDERS.mkdir(parents=True, exist_ok=True)
    listing = _gmail("search", ORDER_MAIL + (f" after:{since:%Y/%m/%d}" if since else ""), "--all")
    found = re.findall(r"^([0-9a-f]{16})\s+thread \S+\s+(.*)$", listing, re.M)
    new = [(mid, date) for mid, date in found if not (EMAILS / f"{mid}.json").exists()]
    log(f"gmail: {len(found)} order emails, {len(new)} new")

    def fetch(md):
        mid, date = md
        lines = _text(_gmail("show", mid))
        subject = next((ln[len("Subject: "):] for ln in lines[:6] if ln.startswith("Subject: ")), "")
        rec = {"id": mid, "date": date, "subject": subject, "parsed": parse_receipt(lines), "lines": lines}
        (EMAILS / f"{mid}.json").write_text(json.dumps(rec))

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(fetch, new))

    if v is None and not api:
        return
    if v is None:
        from .client import Vons
        v = Vons()
    orders = v.orders()
    for o in orders:
        path = API_ORDERS / f"{o['orderNumber']}.json"
        if path.exists() and json.loads(path.read_text())["list"].get("event") == o.get("event"):
            continue
        try:
            detail = v.order(o["orderNumber"])
        except Exception as e:  # older orders answer 509
            detail = {"error": str(e)}
        path.write_text(json.dumps({"list": o, "detail": detail}))
    log(f"api: {len(orders)} recent orders")


# ---- one list of orders --------------------------------------------------------

def newest_email_date():
    """Date of the newest saved order email, or None if none are saved yet."""
    dates = [parsedate_to_datetime(json.loads(p.read_text())["date"]) for p in EMAILS.glob("*.json")]
    return max(dates).date() if dates else None


def orders():
    """[{order, date, source, items: [{name, qty, bpn|None}]}], one entry per order, oldest first."""
    by_order = {}
    rank = lambda subj: 2 if re.search(r"receipt|delivered", subj, re.I) else 1
    for p in EMAILS.glob("*.json"):
        e = json.loads(p.read_text())
        num, items = e["parsed"]["order"], e["parsed"]["items"]
        if not num or not items:
            continue
        date = parsedate_to_datetime(e["date"])
        key = (rank(e["subject"]), date)
        if num in by_order and by_order[num]["_key"] >= key:
            continue
        merged = {}
        for it in items:
            m = merged.setdefault(norm(it["name"]), {"name": it["name"], "qty": 0, "bpn": None})
            m["qty"] += it["qty"]
        by_order[num] = {"_key": key, "order": num, "date": date, "source": "email: " + e["subject"],
                         "items": list(merged.values())}
    for p in API_ORDERS.glob("*.json"):
        a = json.loads(p.read_text())
        o, d = a["list"], a["detail"]
        if o.get("event") == "CANCELED" or "orderItems" not in d:
            continue
        qty = {it["bpnNum"]: it.get("orderedQuantity") or 1 for it in o.get("items", [])}
        api_items = [{"name": it["itemDescription"], "qty": qty.get(it["bpnNum"], 1), "bpn": it["bpnNum"]}
                     for it in d["orderItems"]]
        prev = by_order.get(o["orderNumber"])
        if prev:  # the email has real quantities for every line; the API has the ids
            ids = {norm(it["name"]): it["bpn"] for it in api_items}
            for it in prev["items"]:
                it["bpn"] = ids.get(norm(it["name"]))
            continue
        date = datetime.fromisoformat(o["deliveryDate"]).replace(tzinfo=timezone.utc)
        by_order[o["orderNumber"]] = {"_key": None, "order": o["orderNumber"], "date": date,
                                      "source": "api", "items": api_items}
    out = sorted(by_order.values(), key=lambda o: o["date"])
    for o in out:
        del o["_key"]
    return out


def usual(days=365, min_share=0.2, history=None):
    """Items bought in at least min_share of the orders in the last `days`, most frequent first.
    qty is the median quantity on the orders that had it."""
    history = orders() if history is None else history
    if not history:
        return [], 0
    cutoff = history[-1]["date"] - timedelta(days=days)
    recent = [o for o in history if o["date"] >= cutoff]
    seen = {}
    for o in recent:
        for it in o["items"]:
            s = seen.setdefault(norm(it["name"]), {"name": it["name"], "orders": set(), "qtys": [], "bpn": None})
            s["orders"].add(o["order"])
            s["qtys"].append(it["qty"])
            s["bpn"] = s["bpn"] or it["bpn"]
    rows = [{"name": s["name"], "bpn": s["bpn"], "share": len(s["orders"]) / len(recent),
             "count": len(s["orders"]), "qty": statistics.median(s["qtys"])} for s in seen.values()]
    rows = [r for r in rows if r["share"] >= min_share]
    return sorted(rows, key=lambda r: -r["share"]), len(recent)


# ---- names -> product ids, and the cart ------------------------------------------

def _words(name):
    return set(re.findall(r"[a-z0-9%]+", norm(name)))


def resolve(name, known=None, log=print):
    """Product id for an item name from an order email. Order API names first, then the no-app
    search: an exact name match, else the closest name (word overlap >= 0.6), preferring products
    the account has bought before. Cached in PRODUCTS, misses too ({"bpn": None})."""
    from .direct import search
    cache = json.loads(PRODUCTS.read_text()) if PRODUCTS.exists() else {}
    key = norm(name)
    if key in cache:
        return cache[key]
    if known and key in known:
        hit = {"bpn": known[key], "name": name, "how": "order api"}
    else:
        docs = search(name, rows=10, log=log)
        exact = [d for d in docs if norm(d["name"]) == key]
        if exact:
            hit = {"bpn": exact[0]["pid"], "name": exact[0]["name"], "how": "search, exact"}
        else:
            w = _words(name)
            score = lambda d: len(w & _words(d["name"])) / len(w | _words(d["name"])) + 0.1 * bool(d.get("pastPurchased"))
            best = max(docs, key=score, default=None)
            hit = ({"bpn": best["pid"], "name": best["name"], "how": f"search, closest ({score(best):.2f})"}
                   if best and score(best) >= 0.6 else {"bpn": None, "name": None, "how": "search, no match"})
    cache[key] = hit
    PRODUCTS.write_text(json.dumps(cache, indent=1))
    return hit


def known_ids(history):
    return {norm(it["name"]): it["bpn"] for o in history for it in o["items"] if it["bpn"]}


def fill_cart(rows, v, log=print):
    """Set each usual row's quantity in the cart. Returns (added, skipped) as lists of rows."""
    added, skipped, seen = [], [], set()
    for r in rows:
        if r.get("bpn") in seen:  # two old names for one product (rows come most frequent first)
            continue
        seen.add(r.get("bpn"))
        if not r.get("bpn"):
            skipped.append(r)
            continue
        try:
            v.set_qty(r["bpn"], max(1, round(r["qty"])))
            added.append(r)
        except Exception as e:
            r["error"] = str(e)[:200]
            skipped.append(r)
    return added, skipped
