"""Purchase history older than the API's ~90 days, parsed from Vons emails in Gmail.

"Your receipt" emails carry the final itemized receipt (after substitutions) with prices.
Reads mail through the `mail_command` CLI of config.yaml (search/show subcommands), so no OAuth here.
"""
import html
import re
import subprocess

from . import config

RECEIPT_QUERY = 'in:anywhere from:vons.com subject:"Your receipt"'
MONEY = r"\$(\d+(?:,\d{3})*\.\d\d)"


def _gmail(*args):
    return subprocess.run([str(config.path("mail_command")), *args], capture_output=True, text=True, check=True).stdout


def _text(raw):
    t = re.sub(r"<style.*?</style>", "", raw, flags=re.S)
    t = re.sub(r"<[^>]+>", "\n", t)
    t = html.unescape(t)
    t = re.sub(r"https?://\S+", "", t)
    return [ln.strip() for ln in t.splitlines() if ln.strip()]


def parse_receipt(lines):
    """Lines of one receipt email -> {order, items: [{qty, name, price, dept, detail}], totals}."""
    out = {"order": None, "items": [], "totals": {}}
    for ln in lines:
        m = re.match(r"Order:? #(\d+)", ln)
        if m:
            out["order"] = m.group(1)
            break
    try:
        start = lines.index("Order Details")
    except ValueError:
        return out
    if lines[start + 1].startswith("Item Description"):
        return _parse_old(lines, start + 2, out)
    dept, i = None, start + 1
    while i < len(lines):
        ln = lines[i]
        if re.match(r"Items \(\d+\)$", ln):
            break
        m = re.fullmatch(r"(\d+(?:\.\d+)?)x", ln)
        if m and i + 2 < len(lines) and re.fullmatch(MONEY, lines[i + 2]):
            item = {"qty": float(m.group(1)), "name": lines[i + 1], "price": float(lines[i + 2][1:].replace(",", "")),
                    "dept": dept}
            if i + 3 < len(lines) and lines[i + 3].startswith("Regular Price"):
                item["detail"] = lines[i + 3]
                i += 1
            out["items"].append(item)
            i += 3
            continue
        dept = ln
        i += 1
    # totals: label followed by an amount
    for j in range(i, min(len(lines) - 1, i + 40)):
        if re.fullmatch(MONEY, lines[j + 1]) and not re.fullmatch(MONEY, lines[j]):
            out["totals"].setdefault(re.sub(r" \(\d+\)$", "", lines[j]), float(lines[j + 1][1:].replace(",", "")))
        if lines[j] == "Payment":
            break
    return out


OLD_LINE = re.compile(r"(.*?\D)(\d{1,2})" + MONEY)


def _parse_old(lines, i, out):
    """2022-23 layout: one "Name<qty>$price" line per item, under department headings, followed
    by "Regular Price"/savings lines, until "Order Summary"."""
    dept = None
    for ln in lines[i:]:
        if re.match(r"(Order Summary|Purchase Summary|Items\s+\()", ln):
            break
        m = OLD_LINE.fullmatch(ln)
        if m and ":" not in ln:
            out["items"].append({"qty": float(m.group(2)), "name": m.group(1).strip(),
                                 "price": float(m.group(3).replace(",", "")), "dept": dept})
        elif "$" not in ln and ":" not in ln:
            dept = ln
    return out


def receipts(query=RECEIPT_QUERY, limit=None):
    """Yields parsed receipts (newest first) with the email date attached."""
    args = ["search", query, "--all"] if limit is None else ["search", query, "-n", str(limit)]
    listing = _gmail(*args)
    for mid, date in re.findall(r"^([0-9a-f]{16})\s+thread \S+\s+(.*)$", listing, re.M):
        r = parse_receipt(_text(_gmail("show", mid)))
        r["email_date"], r["email_id"] = date, mid
        yield r


# ---- delivered amounts (the "Your order has been delivered!" email) -----------------------------

G_PER = {"lb": 453.592, "oz": 28.3495, "fl oz": 29.5735, "g": 1.0, "kg": 1000.0, "l": 1000.0, "liter": 1000.0, "ml": 1.0}
_UNIT = r"(fl\.?\s*oz|oz|lbs?|kg|g|ml|liters?|l)"


def _grams(num, unit):
    u = re.sub(r"[.\s]+", " ", unit.lower()).strip()
    u = {"lbs": "lb", "liters": "liter"}.get(u, u)
    return float(num) * G_PER[u] if u in G_PER else None


def order_number(lines):
    """The order number of a delivered/receipt email's lines ("Order Number # 198695927"), or None."""
    for ln in lines:
        m = re.match(r"Order (?:Number )?:? ?#\s*(\d+)", ln)
        if m:
            return m.group(1)
    return None


def delivered_grams(item):
    """Grams of one parsed receipt line, or None: the weighed amount in `detail` ("Pkg. Wt. 3.08 LB @ ..." or
    "(1.62 LB @ $2.49/LB)", the line's total) beats the size in the name ("... - 16 Oz", times qty)."""
    d = item.get("detail") or ""
    m = re.search(r"Pkg\. Wt\. ([\d.]+) ?" + _UNIT + r"\b", d, re.I) or re.search(r"\(([\d.]+) ?" + _UNIT + r" @", d, re.I)
    if m:
        return _grams(m.group(1), m.group(2))
    m = re.search(r"[-–]\s*([\d.]+)\s*" + _UNIT + r"\.?\s*$", item.get("name", ""), re.I)
    if m:
        g = _grams(m.group(1), m.group(2))
        return g * float(item.get("qty") or 1) if g else None
    return None


def parse_substitutions(lines):
    """[{from, from_qty, to, to_qty}] from the "Substitutions" block: "2x / <ordered> / Substituted with / 1x / <delivered>"."""
    try:
        i = lines.index("Substitutions")
    except ValueError:
        return []
    out, qty = [], r"(\d+(?:\.\d+)?)x"
    while i < len(lines) and lines[i] not in ("Out of Stock", "Order Details"):
        m1 = re.fullmatch(qty, lines[i])
        if m1 and i + 4 < len(lines) and lines[i + 2] == "Substituted with" and re.fullmatch(qty, lines[i + 3]):
            out.append({"from": lines[i + 1], "from_qty": float(m1.group(1)), "to": lines[i + 4],
                        "to_qty": float(lines[i + 3][:-1])})
            i += 5
        else:
            i += 1
    return out
