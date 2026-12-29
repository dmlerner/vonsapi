"""check.py: deterministic cart checks and the (mocked) AI review. No network, no live cart."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mealprep import check, config as config_mod, db, plan as plan_mod
from test_shop import BEEF, beef_item, cheese_item, make_plan, FakeVons, CHEESE

BEEF_NAME = "Signature SELECT 91% Lean 9% Fat Ground Beef - 40 Oz"


def cart(*lines):
    return {"carts": [{"cartItemsList": list(lines)}]}


def line(bpn, qty, price=15.99, **kw):
    return {"itemId": int(bpn), "name": "x", "qty": qty, "price": price, "isOOS": False, "isAvailable": True, **kw}


def setup(count=1, expected=None, swapped=None):
    plan = make_plan([beef_item(count=count)])
    db.set_cart_record(plan.week, {"added": {BEEF: count}, "expected": {BEEF: expected or count},
                                   "names": {BEEF: BEEF_NAME}, "swapped": swapped or {}})
    return plan


def statuses(results):
    return {r.name: r.status for r in results}


def test_all_pass():
    plan = setup()
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1)), db.cart_record(plan.week)))
    assert set(s.values()) == {"pass"}, s


def test_missing_and_short():
    plan = setup(count=2)
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1)), db.cart_record(plan.week)))
    assert s["quantities"] == "fail" and s["plan_items"] == "fail"
    s = statuses(check.run_checks(plan, cart(), db.cart_record(plan.week)))
    assert s["plan_items"] == "fail"


def test_qty_jump_warns():
    plan = setup()
    s = statuses(check.run_checks(plan, cart(line(BEEF, 3)), db.cart_record(plan.week)))
    assert s["quantities"] == "warn"


def test_no_fill_record_fails():
    plan = make_plan([beef_item()])
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1)), None))
    assert s["quantities"] == "fail"


def test_oos_and_duplicates():
    plan = setup()
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1, isOOS=True)), db.cart_record(plan.week)))
    assert s["out_of_stock"] == "fail"
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1), line(BEEF, 1)), db.cart_record(plan.week)))
    assert s["duplicates"] == "fail"


def test_swap_followed_and_macro_warn():
    plan = setup(swapped={BEEF: "111"})
    db.set_cart_record(plan.week, {"added": {"111": 1}, "expected": {"111": 1}, "names": {"111": "alt"},
                                   "swapped": {BEEF: "111"}})
    s = statuses(check.run_checks(plan, cart(line("111", 1)), db.cart_record(plan.week)))
    assert s["plan_items"] == "pass" and s["macros"] == "warn"


def test_total_cost_vs_plan_and_history():
    plan = setup()
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1, price=40)), db.cart_record(plan.week)))
    assert s["total_cost"] == "fail"
    for wk in ("2026-10-11", "2026-10-18"):
        db.record_price(wk, "ground beef lean", BEEF, 10.0, count=1, price_per_lb=4.0)
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1, price=15.99)), db.cart_record(plan.week)))
    assert s["total_cost"] == "warn"           # 15.99 vs usual 10 (> 1.25x)


def test_unit_price_vs_history():
    plan = setup()
    for wk in ("2026-10-11", "2026-10-18"):
        db.record_price(wk, "ground beef lean", BEEF, 15.99, count=1, price_per_lb=4.0)
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1, pricePer=0.5, unitOfMeasure="OZ")), db.cart_record(plan.week)))
    assert s["unit_price"] == "warn"           # $8/lb vs $4: 2.0x is not over the fail bound
    s = statuses(check.run_checks(plan, cart(line(BEEF, 1, pricePer=0.7, unitOfMeasure="OZ")), db.cart_record(plan.week)))
    assert s["unit_price"] == "fail"           # $11.2/lb vs $4


def _bad_serving_plan(plan):
    cfg = config_mod.parse_config({"recipes": 1, "eaters": [{"name": "Alex", "kcal": 600, "servings_per_week": 4}]})
    serv = {"kcal": 600, "protein_g": 20, "fiber_g": 10, "net_carbs_g": 10, "added_sugar_g": 0,
            "sat_fat_g": 3, "veg_g": 200}
    pr = plan_mod.PlannedRecipe("chili", 4, False, {"Alex": 4}, {}, 1.0, 0.0, 10.0, {},
                                (plan_mod.PersonServing("Alex", 4, 400.0, 1.0, serv),))
    return cfg, plan_mod.Plan(plan.week, plan.cook_date, (pr,), (), plan.shopping)


def test_macros_fail_when_below_target():
    plan = setup()
    cfg, p2 = _bad_serving_plan(plan)
    r = check.check_macros(p2, cfg, db.cart_record(plan.week))
    assert r.status == "fail" and "protein" in r.reason


class FakeProc(SimpleNamespace):
    pass


def J(text):
    return json.dumps({"result": text})


def test_ai_ok_and_skips():
    ok = lambda *a, **k: FakeProc(returncode=0, stdout=J("OK"), stderr="")
    assert check.ai_review("s", runner=ok) == ("OK", None)
    cmd = {}
    def spy(c, **k):
        cmd.update(c=c, k=k)
        return FakeProc(returncode=0, stdout=J("- hi"), stderr="")
    check.ai_review("summary", model="sonnet", timeout=7, runner=spy)
    assert cmd["c"][1:4] == ["-p", "--model", "sonnet"] and cmd["k"]["timeout"] == 7
    assert "summary" in cmd["k"]["input"]

    def to(*a, **k):
        raise subprocess.TimeoutExpired("claude", 1)
    assert "timed out" in check.ai_review("s", runner=to)[1]
    assert "FileNotFoundError" in check.ai_review("s", runner=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("claude")))[1]
    assert "boom" in check.ai_review("s", runner=lambda *a, **k: FakeProc(returncode=1, stdout="", stderr="boom"))[1]
    assert "quota" in check.ai_review("s", runner=lambda *a, **k: FakeProc(returncode=0, stdout=J("You've hit your usage limit"), stderr=""))[1]


def test_run_exit_codes_logging_and_ai_never_blocks(mealprep_home):
    plan = setup()
    v = FakeVons()
    v.lines = {BEEF: line(BEEF, 1)}
    out = []
    boom = lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("claude", 1))
    assert check.run(plan, v, ai=True, runner=boom, log=out.append) == 0
    assert any(o.startswith("AI review skipped: timed out") for o in out)
    assert db.checks(plan.week)[0]["ok"] is True
    # failing deterministic check -> exit 1 even if the AI says OK
    v.lines = {}
    ok = lambda *a, **k: FakeProc(returncode=0, stdout="OK", stderr="")
    assert check.run(plan, v, ai=True, runner=ok, log=out.append) == 1
    assert db.checks(plan.week)[0]["ok"] is False
    # --no-ai never calls the runner
    assert check.run(plan, v, ai=False, runner=boom, log=out.append) == 1
    # cart unreadable
    class Bad:
        def cart(self): raise RuntimeError("401")
    assert check.run(plan, Bad(), ai=True, runner=boom, log=out.append) == 1


def test_summary_has_no_secrets():
    plan = setup()
    s = check.summarize(plan, cart(line(BEEF, 1)), check.run_checks(plan, cart(line(BEEF, 1)), db.cart_record(plan.week)))
    assert BEEF_NAME in s and "token" not in s.lower() and "card" not in s.lower()


def test_macros_tolerate_float_noise_at_the_limit():
    """The solver lands exactly on net_carbs_max; 35.00000000000001 must not FAIL as '35 g > 35'."""
    plan = setup()
    cfg, p2 = _bad_serving_plan(plan)
    t = cfg.eaters[0].targets
    ok = {"kcal": 600, "protein_g": t.protein_min, "fiber_g": t.fiber_min, "net_carbs_g": t.net_carbs_max + 1e-14,
          "added_sugar_g": 0, "sat_fat_g": 3, "veg_g": 200}
    assert check._serving_problems(ok, t) == []
    bad = check._serving_problems({**ok, "net_carbs_g": t.net_carbs_max + 0.4}, t)
    assert bad == [f"net carbs {t.net_carbs_max + 0.4:.1f} g > {t.net_carbs_max:.1f}"]   # decimals shown
