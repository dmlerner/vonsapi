"""`mealprep check`: read-only sanity check of the live Vons cart against the saved plan.

    mealprep check [--week W] [--no-ai] [--model haiku|sonnet] [--ai-timeout 120]

Reads the cart (GET only; never writes it, never checks out), then runs deterministic checks, each with
status pass / warn / fail and a one-line reason. Exit code 1 if any check fails, else 0.

    cart_read    the cart could be read                      fill_recorded  `mealprep cart` filled it for that week
    quantities   every product it added is in, qty >= expected; more than expected is a warn (jump)
    plan_items   every plan product (or its recorded swap) is in the cart with at least the planned count
    out_of_stock no plan product is flagged out of stock / unavailable
    duplicates   no product on two cart lines; no two plan foods resolved to the same product
    total_cost   cart cost of the plan items vs plan.cost and vs earlier weeks (db.price_history)
    unit_price   per-item $/lb vs that product's price history (and vs the plan's price)
    macros       plan per-serving numbers still meet each eater's targets; a swapped product warns, since
                 the solver computed macros for the original

Then an optional AI review (`claude -p`, model haiku by default, 120 s timeout) of a compact summary: product
names, quantities, prices and per-serving macros; no account, address or payment data. It is advisory and
non-blocking: any error, timeout or quota message logs "AI review skipped: <reason>" and the exit code
stays that of the deterministic checks. Results go to db.record_check.
"""
from __future__ import annotations

import json
import statistics
import subprocess
from dataclasses import dataclass

from . import config as config_mod, db, plan as plan_mod
from .solve import FEAS_TOL

PASS, WARN, FAIL = "pass", "warn", "fail"
COST_WARN, COST_FAIL = 1.25, 1.6          # cart total / reference total
UNIT_WARN, UNIT_FAIL = 1.3, 2.0           # $/lb vs history median
PRICE_WARN = 1.25                         # cart price vs plan price
AI_TIMEOUT = 120
AI_MODEL = "haiku"
QUOTA_WORDS = ("usage limit", "rate limit", "quota", "limit reached", "credit balance", "overloaded", "429")


@dataclass(frozen=True)
class Result:
    name: str
    status: str
    reason: str


def _lines(cart_json):
    return [it for c in (cart_json or {}).get("carts", []) for it in c.get("cartItemsList", [])]


def _qtys(lines) -> dict[str, float]:
    out: dict[str, float] = {}
    for it in lines:
        out[str(it["itemId"])] = out.get(str(it["itemId"]), 0) + float(it.get("qty") or 0)
    return out


def _by_id(lines) -> dict[str, dict]:
    return {str(it["itemId"]): it for it in lines}


def _per_lb(line):
    """$/lb of a cart line from pricePer + unitOfMeasure, or None."""
    p, u = line.get("pricePer"), (line.get("unitOfMeasure") or "").upper()
    if not p:
        return None
    return float(p) * 16 if u == "OZ" else float(p) if u == "LB" else None


def plan_wants(plan, rec) -> dict[str, dict]:
    """{bpn in cart: {"n", "name", "price", "key", "planned_bpn"}} from the plan, following recorded swaps."""
    swapped = (rec or {}).get("swapped") or {}
    out: dict[str, dict] = {}
    for item in plan.shopping:
        for p in item.products:
            bpn = str(swapped.get(str(p.bpn), p.bpn))
            e = out.setdefault(bpn, {"n": 0, "name": p.name, "price": p.price, "key": item.key,
                                     "planned_bpn": str(p.bpn), "keys": []})
            e["n"] += int(p.count)
            e["keys"].append(item.key)
    return out


# ---- the checks -------------------------------------------------------------------------------

def check_quantities(rec, qty, names) -> Result:
    if not rec:
        return Result("quantities", FAIL, "no cart fill recorded for this week; run `mealprep cart`")
    short = [f"{names.get(b, b)} has {qty.get(b, 0):g}, expected {e:g}"
             for b, e in rec.get("expected", {}).items() if qty.get(b, 0) < e]
    if short:
        return Result("quantities", FAIL, "; ".join(short[:3]) + (f" (+{len(short) - 3} more)" if len(short) > 3 else ""))
    jumps = [f"{names.get(b, b)} has {qty[b]:g}, expected {e:g}"
             for b, e in rec.get("expected", {}).items() if qty.get(b, 0) > e]
    if jumps:
        return Result("quantities", WARN, "more than expected (changed since the fill?): " + "; ".join(jumps[:3]))
    return Result("quantities", PASS, f"all {len(rec.get('expected', {}))} added products at expected qty")


def check_plan_items(wants, qty, names) -> Result:
    miss = [f"{e['name']} (need {e['n']})" if qty.get(b, 0) == 0 else f"{e['name']} {qty[b]:g} < {e['n']}"
            for b, e in wants.items() if qty.get(b, 0) < e["n"]]
    if miss:
        return Result("plan_items", FAIL, f"{len(miss)} plan items missing or short: " + "; ".join(miss[:3]))
    return Result("plan_items", PASS, f"all {len(wants)} plan products in the cart")


def check_oos(wants, lines) -> Result:
    by = _by_id(lines)
    bad = [e["name"] for b, e in wants.items()
           if b in by and (by[b].get("isOOS") or by[b].get("isAvailable") is False)]
    if bad:
        return Result("out_of_stock", FAIL, "out of stock: " + "; ".join(bad[:3]))
    return Result("out_of_stock", PASS, "no plan product is out of stock")


def check_duplicates(wants, lines) -> Result:
    ids = [str(it["itemId"]) for it in lines]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        return Result("duplicates", FAIL, f"product on several cart lines: {', '.join(dup[:3])}")
    shared = [f"{e['name']} for {' + '.join(dict.fromkeys(e['keys']))}" for e in wants.values()
              if len(set(e["keys"])) > 1]
    if shared:
        return Result("duplicates", WARN, "one product fills several foods: " + "; ".join(shared[:3]))
    return Result("duplicates", PASS, "no duplicate products")


def _week_totals(exclude_week, conn=None) -> list[float]:
    tot: dict[str, float] = {}
    for r in db.price_history(conn=conn):
        if r["week"] and r["week"] != exclude_week and r["price"] is not None:
            tot[r["week"]] = tot.get(r["week"], 0) + r["price"] * (r["count"] or 1)
    return list(tot.values())


def check_total(plan, wants, by, rec) -> Result:
    cost = sum((by[b].get("price") or e["price"]) * e["n"] for b, e in wants.items() if b in by)
    ref = plan.cost
    if ref and cost > ref * COST_FAIL:
        return Result("total_cost", FAIL, f"cart cost ${cost:.2f} is {cost / ref:.1f}x the planned ${ref:.2f}")
    hist = _week_totals(plan.week)
    note = ""
    if len(hist) >= 2:
        med = statistics.median(hist)
        if med and cost > med * 2:
            return Result("total_cost", FAIL, f"cart cost ${cost:.2f} is {cost / med:.1f}x the usual ${med:.2f}")
        if med and cost > med * COST_WARN:
            return Result("total_cost", WARN, f"cart cost ${cost:.2f} vs usual ${med:.2f}")
        note = f", usual ${med:.2f}"
    if ref and cost > ref * COST_WARN:
        return Result("total_cost", WARN, f"cart cost ${cost:.2f} vs planned ${ref:.2f}")
    return Result("total_cost", PASS, f"cart ${cost:.2f} vs planned ${ref:.2f}{note}")


def check_unit_price(wants, by, plan) -> Result:
    warn, fail = [], []
    for b, e in wants.items():
        line = by.get(b)
        if not line:
            continue
        hist = [r["price_per_lb"] for r in db.price_history(bpn=b)
                if r["price_per_lb"] and r["week"] != plan.week]
        now = _per_lb(line)
        if now and len(hist) >= 2:
            med = statistics.median(hist)
            r = now / med
            msg = f"{e['name']} ${now:.2f}/lb vs usual ${med:.2f}"
            (fail if r > UNIT_FAIL else warn if r > UNIT_WARN else []).append(msg)
        elif line.get("price") and e["price"] and line["price"] > e["price"] * PRICE_WARN:
            warn.append(f"{e['name']} ${line['price']:.2f} vs planned ${e['price']:.2f}")
    if fail:
        return Result("unit_price", FAIL, "; ".join(fail[:3]))
    if warn:
        return Result("unit_price", WARN, "; ".join(warn[:3]))
    return Result("unit_price", PASS, "prices in line with history and the plan")


def _serving_problems(serv: dict, t) -> list[str]:
    """Targets violated by one serving. Same tolerance as the solver (solve.FEAS_TOL, relative to
    max(|limit|, 1)): the LP lands exactly on a limit, and float noise (35.00000000000001 > 35) must
    not turn that into a FAIL. Real violations print with 1 decimal so they never read '35 g > 35'."""
    lo, hi = t.kcal_range()

    def over(v, lim):
        return v - lim > FEAS_TOL * max(abs(lim), 1.0)

    def under(v, lim):
        return lim - v > FEAS_TOL * max(abs(lim), 1.0)

    g = lambda k: serv.get(k, 0)
    rules = [(under(g("kcal"), lo) or over(g("kcal"), hi), f"kcal {g('kcal'):.0f} outside {lo:.0f}-{hi:.0f}"),
             (under(g("protein_g"), t.protein_min), f"protein {g('protein_g'):.1f} g < {t.protein_min:.1f}"),
             (over(g("net_carbs_g"), t.net_carbs_max), f"net carbs {g('net_carbs_g'):.1f} g > {t.net_carbs_max:.1f}"),
             (under(g("fiber_g"), t.fiber_min), f"fiber {g('fiber_g'):.1f} g < {t.fiber_min:.1f}"),
             (over(g("added_sugar_g"), t.added_sugar_max), f"added sugar {g('added_sugar_g'):.1f} g > {t.added_sugar_max:.1f}"),
             (over(g("sat_fat_g"), t.sat_fat_max), f"sat fat {g('sat_fat_g'):.1f} g > {t.sat_fat_max:.1f}"),
             (under(g("veg_g"), t.veg_min_g), f"veg {g('veg_g'):.0f} g < {t.veg_min_g:.0f}")]
    return [msg for bad, msg in rules if bad]


def check_macros(plan, cfg, rec) -> Result:
    targets = {e.name: e.targets for e in cfg.eaters} if cfg else {}
    probs = []
    for r in plan.recipes:
        for p in r.people:
            t = targets.get(p.eater)
            if t is None:
                continue
            probs += [f"{r.name}/{p.eater}: {m}" for m in _serving_problems(p.serving, t)]
    if probs:
        return Result("macros", FAIL, "; ".join(probs[:3]) + (f" (+{len(probs) - 3} more)" if len(probs) > 3 else ""))
    swaps = (rec or {}).get("swapped") or {}
    if swaps:
        return Result("macros", WARN, f"{len(swaps)} product(s) swapped for out-of-stock; macros were computed "
                                      "for the originals, re-run `mealprep plan` to verify")
    return Result("macros", PASS, "per-serving macros meet every eater's targets")


def run_checks(plan, cart_json, rec, cfg=None) -> list[Result]:
    lines = _lines(cart_json)
    qty, by = _qtys(lines), _by_id(lines)
    wants = plan_wants(plan, rec)
    names = {**{b: e["name"] for b, e in wants.items()}, **((rec or {}).get("names") or {})}
    return [Result("cart_read", PASS, f"cart has {len(lines)} lines"),
            check_quantities(rec, qty, names),
            check_plan_items(wants, qty, names),
            check_oos(wants, lines),
            check_duplicates(wants, lines),
            check_total(plan, wants, by, rec),
            check_unit_price(wants, by, plan),
            check_macros(plan, cfg, rec)]


# ---- optional AI review -----------------------------------------------------------------------

def summarize(plan, cart_json, results) -> str:
    """Compact, secret-free text: product names/qty/price and macros only."""
    by = _by_id(_lines(cart_json))
    out = [f"Weekly meal-prep plan {plan.week}; planned cost ${plan.cost:.2f}.", "Recipes:"]
    for r in plan.recipes:
        for p in r.people:
            s = p.serving
            out.append(f"- {r.name} ({p.eater}, {p.servings} servings): {s.get('kcal', 0):.0f} kcal, "
                       f"protein {s.get('protein_g', 0):.0f} g, net carbs {s.get('net_carbs_g', 0):.0f} g, "
                       f"fiber {s.get('fiber_g', 0):.0f} g")
    out.append("Shopping (food: product x planned count -> qty in cart, price):")
    for item in plan.shopping:
        for p in item.products:
            line = by.get(str(p.bpn))
            out.append(f"- {item.food}: {p.name} x{p.count} -> in cart "
                       f"{(line or {}).get('qty', 0):g}, ${(line or {}).get('price', p.price)}")
    out.append("Automated checks: " + "; ".join(f"{r.name}={r.status} ({r.reason})" for r in results))
    return "\n".join(out)


PROMPT = ("You are sanity-checking a grocery cart for a weekly meal-prep plan before the person orders it. "
          "Below is a compact summary. Look for anything odd: a quantity far too large or small for the recipes, "
          "a wrong kind of product for its food, a suspicious price, a missing obvious ingredient. "
          "Reply with 'OK' if nothing is wrong, or at most 5 short bullet lines, each starting with '- '. "
          "Do not use tools.\n\n")


def ai_review(summary, model=AI_MODEL, timeout=AI_TIMEOUT, runner=subprocess.run) -> tuple[str | None, str | None]:
    """(review text, None) or (None, reason it was skipped). Never raises."""
    try:
        p = runner(["claude", "-p", "--model", model, "--tools", ""], input=PROMPT + summary,
                   capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {timeout}s"
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    out = ((getattr(p, "stdout", "") or "")).strip()
    err = ((getattr(p, "stderr", "") or "")).strip()
    text = out or err
    if p.returncode != 0:
        return None, f"claude exited {p.returncode}: {(err or out)[:120]}"
    if not out:
        return None, "empty reply"
    if any(w in out.lower() for w in QUOTA_WORDS) and len(out) < 300:
        return None, f"quota or rate limit: {out[:120]}"
    return text, None


# ---- CLI --------------------------------------------------------------------------------------

def run(plan, vons, cfg=None, ai=True, model=AI_MODEL, timeout=AI_TIMEOUT, runner=subprocess.run,
        log=print) -> int:
    rec = db.cart_record(plan.week)
    try:
        cart_json = vons.cart()
    except Exception as e:
        results = [Result("cart_read", FAIL, f"could not read the cart ({e}); run `vons login`")]
        cart_json = None
    else:
        results = run_checks(plan, cart_json, rec, cfg)
    log(f"Cart check for {plan.week}:")
    for r in results:
        log(f"  [{r.status.upper():4}] {r.name}: {r.reason}")
    failed = any(r.status == FAIL for r in results)
    details = {"results": [r.__dict__ for r in results], "ai": None}
    if ai and cart_json is not None:
        text, why = ai_review(summarize(plan, cart_json, results), model, timeout, runner)
        if why:
            log(f"AI review skipped: {why}")
            details["ai"] = {"skipped": why}
        else:
            log("AI review (advisory):\n" + "\n".join("  " + ln for ln in text.splitlines()))
            details["ai"] = {"model": model, "review": text}
    n = {s: sum(r.status == s for r in results) for s in (PASS, WARN, FAIL)}
    summary = f"{n[PASS]} pass, {n[WARN]} warn, {n[FAIL]} fail"
    try:
        db.record_check(plan.week, not failed, summary, details)
    except Exception as e:
        log(f"(could not record the check: {e})")
    log(("FAILED: " if failed else "OK: ") + summary)
    return 1 if failed else 0


def _cmd(args):
    try:
        plan = plan_mod.load_plan(args.week)
    except plan_mod.PlanError as e:
        print(f"mealprep check: {e}")
        return 1
    try:
        cfg = config_mod.load_config()
    except Exception as e:
        print(f"(config unreadable, skipping per-eater macro targets: {e})")
        cfg = None
    from vons.client import Vons
    return run(plan, Vons(), cfg, ai=not args.no_ai, model=args.model, timeout=args.ai_timeout)


def register(sub):
    p = sub.add_parser("check", help="read-only sanity check of the live cart vs the plan (+ optional claude -p review)")
    p.add_argument("--week", help="cook date of the plan (default: latest saved)")
    p.add_argument("--no-ai", action="store_true", help="skip the claude -p review")
    p.add_argument("--model", default=AI_MODEL, help="model for the AI review (default haiku; sonnet also fine)")
    p.add_argument("--ai-timeout", type=int, default=AI_TIMEOUT, help="seconds before the AI review is abandoned")
    p.set_defaults(func=_cmd)
