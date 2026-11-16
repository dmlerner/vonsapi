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
