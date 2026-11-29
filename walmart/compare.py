"""`walmart compare [usual | vons-cart | vons-order N]`: price the same lines at both stores.

Per line: the Vons item with its live price and delivery availability (no-app search, or the Vons cart's own
price), the mapped Walmart item (walmart/mapping.py) with its live price and delivery availability, quantity
scaled by package size. Totals are item prices before tax. Fees: Walmart's delivery fee is read live from
getSlots (non-member $9.95 for a regular 2-hour window; Walmart+ waives it from $35); Vons delivery is $0 with
FreshPass and its service fee isn't read (the Vons cart is empty, so the checkout summary can't be asked):
both come from ~/.config/walmart/fees.json, which you can edit.
"""
import json

from . import mapping, parse, vonsside
from .transport import CONF

FEES = CONF / "fees.json"
DEFAULT_FEES = {"vons_delivery": 0.0, "vons_service": 0.0, "walmart_plus": False,
                "walmart_plus_free_over": 35.0, "walmart_delivery_fallback": 9.95}


def load_fees():
    f = dict(DEFAULT_FEES)
    try:
        f.update(json.loads(FEES.read_text()))
    except (OSError, ValueError):
        pass
    return f


def walmart_fee(subtotal, slots_fee, fees):
    """Delivery fee for a Walmart order of `subtotal`: $0 for a Walmart+ member over the threshold."""
    fee = slots_fee if slots_fee is not None else fees["walmart_delivery_fallback"]
    if fees.get("walmart_plus") and subtotal >= fees["walmart_plus_free_over"]:
        return 0.0
    return fee


def build_line(row, vons, ent, wal):
    """One compare line. vons: {price, available} or None; ent: map entry; wal: live Walmart item or None."""
    line = {"name": row["name"], "bpn": row["bpn"], "qty": row["qty"], "vons_price": None, "vons_total": None,
            "vons_ok": False, "walmart": None}
    if vons and vons.get("price") is not None:
        line.update(vons_price=vons["price"], vons_total=round(vons["price"] * row["qty"], 2),
                    vons_ok=bool(vons.get("available", True)))
    if ent and ent.get("usItemId") and wal:
        q = mapping.scaled_qty(row["qty"], ent.get("factor", 1.0))
        line["walmart"] = {"usItemId": ent["usItemId"], "name": wal["name"], "qty": q, "price": wal["price"],
                           "total": round(wal["price"] * q, 2) if wal.get("price") is not None else None,
                           "ok": bool(wal.get("delivery")), "pinned": ent.get("pinned", False),
                           "score": ent.get("score")}
    return line


def summarize(lines, fees, slots_fee):
    """Totals over the lines both stores can deliver ('common'), plus everything each store can deliver."""
    both = [l for l in lines if l["vons_ok"] and l["walmart"] and l["walmart"]["ok"] and l["walmart"]["total"] is not None]
    v_all = [l for l in lines if l["vons_ok"] and l["vons_total"] is not None]
    w_all = [l for l in lines if l["walmart"] and l["walmart"]["ok"] and l["walmart"]["total"] is not None]
    t = lambda xs, k: round(sum(k(x) for x in xs), 2)
    vons_common, wal_common = t(both, lambda l: l["vons_total"]), t(both, lambda l: l["walmart"]["total"])
    v_fee = round(fees["vons_delivery"] + fees["vons_service"], 2)
    w_fee = round(walmart_fee(wal_common, slots_fee, fees), 2)
    vt, wt = round(vons_common + v_fee, 2), round(wal_common + w_fee, 2)
    w_plus = round(wal_common + walmart_fee(wal_common, slots_fee, dict(fees, walmart_plus=True)), 2)
    cheaper = "walmart" if wt < vt else "vons" if vt < wt else "tie"
    return {"lines": len(lines), "common_lines": len(both),
            "vons_items_all": t(v_all, lambda l: l["vons_total"]), "walmart_items_all": t(w_all, lambda l: l["walmart"]["total"]),
            "vons_items": vons_common, "walmart_items": wal_common, "vons_fee": v_fee, "walmart_fee": w_fee,
            "vons_total": vt, "walmart_total": wt, "walmart_total_plus": w_plus, "cheaper": cheaper, "by": round(abs(vt - wt), 2),
            "by_pct": round(100 * abs(vt - wt) / max(vt, wt, 0.01), 1),
            "walmart_unmatched": [l["name"] for l in lines if not l["walmart"]],
            "walmart_undeliverable": [l["name"] for l in lines if l["walmart"] and not l["walmart"]["ok"]],
            "vons_unavailable": [l["name"] for l in lines if not l["vons_ok"]]}


def run(w, rows, log=print, force=False):
    """Price rows at both stores (live). Returns {'lines': [...], 'summary': {...}}. force: re-map
    every unpinned line instead of using map.json."""
    fees = load_fees()
    m = mapping.load_map()
    live = {}
    lines = []
    for r in rows:
        vons = r.get("vons") or vonsside.live_price(r["bpn"], r["name"], log=log)
        ent = mapping.map_item(w, r["bpn"], r["name"], m, force=force, log=log)
        wal = None
        if ent.get("usItemId"):
            us = ent["usItemId"]
            if us not in live:
                try:
                    live[us] = w.lookup(us)
                except Exception as e:
                    log(f"  walmart lookup {us} failed: {e}")
                    live[us] = None
            wal = live[us]
        lines.append(build_line(r, vons, ent, wal))
    slots_fee = None
    try:
        slots_fee = parse.delivery_fee(w.slots())
    except Exception as e:
        log(f"  could not read Walmart delivery fee ({e}); using the fallback")
    return {"lines": lines, "summary": summarize(lines, fees, slots_fee), "fees": fees, "slots_fee": slots_fee}


def format_report(res, title="compare", out=print):
    lines, s = res["lines"], res["summary"]
    out(f"{title}: {s['lines']} lines")
    out(f"  {'item':44s} {'qty':>3} {'Vons':>9}   {'Walmart':>9}  item")
    for l in lines:
        v = f"${l['vons_total']:.2f}" if l["vons_total"] is not None else "?"
        v += "" if l["vons_ok"] else "*"
        w = l["walmart"]
        if w:
            wt = f"${w['total']:.2f}" if w["total"] is not None else "?"
            wt += "" if w["ok"] else "*"
            out(f"  {l['name'][:44]:44s} {l['qty']:>3} {v:>9}   {wt:>9}  {w['qty']}x {w['name'][:46]}")
        else:
            out(f"  {l['name'][:44]:44s} {l['qty']:>3} {v:>9}   {'-':>9}  (no Walmart match)")
    out("  (* = not deliverable / out of stock there)")
    out(f"Both stores can deliver {s['common_lines']} of {s['lines']} lines; totals compare those lines (before tax):")
    out(f"  items     Vons ${s['vons_items']:.2f}   Walmart ${s['walmart_items']:.2f}")
    out(f"  delivery  Vons ${s['vons_fee']:.2f}   Walmart ${s['walmart_fee']:.2f}"
        + ("" if res["fees"].get("walmart_plus") else "  (no Walmart+; free from $35 with it)"))
    out(f"  TOTAL     Vons ${s['vons_total']:.2f}   Walmart ${s['walmart_total']:.2f}"
        + ("" if res["fees"].get("walmart_plus") else f"   (Walmart ${s['walmart_total_plus']:.2f} with Walmart+, $98/yr)"))
    if s["cheaper"] == "tie":
        out("  tie")
    else:
        out(f"  {s['cheaper'].upper()} is cheaper by ${s['by']:.2f} ({s['by_pct']:.0f}%)")
    out(f"  without any fee: Walmart items ${s['walmart_items']:.2f} vs Vons items ${s['vons_items']:.2f}")
    for key, label in (("walmart_unmatched", "no Walmart match"), ("walmart_undeliverable", "Walmart can't deliver"),
                       ("vons_unavailable", "Vons can't deliver / unpriced")):
        if s[key]:
            out(f"  {label} ({len(s[key])}): " + "; ".join(n[:40] for n in s[key]))
