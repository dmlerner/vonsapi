"""`walmart usual`: the Vons usual list mapped to Walmart items; `--add` fills the Walmart cart."""
from . import mapping, vonsside


def map_rows(w, rows, force=False, log=print):
    """Map every row (cached/pinned entries are reused). Returns [(row, entry)]."""
    m = mapping.load_map()
    out = []
    for r in rows:
        ent = mapping.map_item(w, r["bpn"], r["name"], m, force=force, log=log)
        out.append((r, ent))
    return out


def show(pairs, out=print):
    n_ok = 0
    for r, e in pairs:
        if e.get("usItemId"):
            n_ok += 1
            q = mapping.scaled_qty(r["qty"], e.get("factor", 1.0))
            flag = ("pinned " if e.get("pinned") else "") + ("" if e.get("delivery", True) else "NOT DELIVERABLE ")
            out(f"  {r['qty']:>2} x {r['name'][:44]:44s} -> {q:>2} x {e['usItemId']:>11}  ${e['price']:>6.2f}  "
                f"{e['name'][:46]}  [{e['score']:.1f}] {flag}")
        else:
            out(f"  {r['qty']:>2} x {r['name'][:44]:44s} -> NO MATCH (best: {e.get('best_guess') or '-'} [{e.get('score')}])")
    out(f"{n_ok}/{len(pairs)} mapped")


def add_to_cart(w, pairs, log=print):
    added, skipped = [], []
    for r, e in pairs:
        if not e.get("usItemId") or not e.get("delivery", True):
            skipped.append((r, "no deliverable match"))
            continue
        try:
            w.set_qty(e["usItemId"], mapping.scaled_qty(r["qty"], e.get("factor", 1.0)),
                      name=e["name"], offer_id=e["offerId"], fresh=False)
            added.append((r, e))
        except Exception as ex:
            skipped.append((r, str(ex)[:160]))
    return added, skipped
