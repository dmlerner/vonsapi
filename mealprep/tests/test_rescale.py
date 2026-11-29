"""rescale.py: a synthetic plan against the real delivery email (trimmed, tests/fixtures/orders/). No network."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mealprep import paths, plan as plan_mod, rescale
from mealprep.plan import PersonServing, PlannedRecipe, Plan, ProductPick, ShopItem, Slot

FIX = Path(__file__).parent / "fixtures" / "orders" / "delivered_198695927.json"
HATCH = "Amazing Taste Seasoned Hatch Boneless Skinless Chicken Thighs - LB"
NAME = "Chicken thigh tikka"
SERVING = {"kcal": 600.0, "protein_g": 56.0, "fat_g": 27.0, "carbs_g": 38.0, "net_carbs_g": 29.0}


def make_plan(week="2026-11-22", have=0.0):
    pr = PlannedRecipe(NAME, 4, True, {"Alex": 4},
                       {"boneless skinless chicken thighs": 972.42, "brown rice": 85.75, "cauliflower": 777.93},
                       0.86, 0.0, 10.0, {"boneless skinless chicken thighs": 705.9},
                       (PersonServing("Alex", 4, 635.0, 0.25, dict(SERVING)),), "chicken")

    def item(food, g, bought, name, unit):
        return ShopItem(food, food, "unit", g, bought, 0.0, (ProductPick("1", name, 5.0, 1, unit),), 5.0, (NAME,))
    shop = (item("boneless skinless chicken thighs", 972.42 - have, 1678.3, HATCH, 839.1),
            item("brown rice", 85.75, 453.6, "Signature SELECT Rice Brown Whole Grain Long Grain - 16 Oz", 453.6),
            item("cauliflower", 777.93, 952.5, "White Cauliflower", 952.5))
    shop = (dataclass_replace(shop[0], have_g=have),) + shop[1:]
    eating = tuple(Slot(d, f"2026-11-{22 + d}", "Alex", NAME, d) for d in range(1, 5))
    return Plan(week, week, (pr,), eating, shop)


def dataclass_replace(o, **kw):
    import dataclasses
    return dataclasses.replace(o, **kw)


CH = "boneless skinless chicken thighs"


def test_parsing_helpers():
    from vons import receipts
    email = json.loads(FIX.read_text())
    assert receipts.order_number(email["lines"]) == "198695927"
    subs = receipts.parse_substitutions(email["lines"])
    assert subs == [{"from": HATCH, "from_qty": 2.0, "to": "Signature Select Chicken Thigh Boneless Skinless Value Pack - 3 lb",
                     "to_qty": 1.0}]
    by = {i["name"]: i for i in email["parsed"]["items"]}
    assert receipts.delivered_grams(by["Signature Select Chicken Thigh Boneless Skinless Value Pack - 3 lb"]) == pytest.approx(1397, abs=1)
    assert receipts.delivered_grams(by["White Cauliflower"]) == pytest.approx(735, abs=1)       # weighed
    assert receipts.delivered_grams(by["Signature SELECT Rice Brown Whole Grain Long Grain - 16 Oz"]) == pytest.approx(453.6, abs=0.1)


def test_substitution_maps_to_planned_product():
    d, notes = rescale.delivered_by_food(make_plan(), json.loads(FIX.read_text()))
    assert d[CH] == pytest.approx(1397, abs=1)
    assert d["cauliflower"] == pytest.approx(735, abs=1)
    assert any("substituted 1 x Signature Select" in n for n in notes)
    assert rescale.shortfalls(make_plan(), d) == ["cauliflower: only 735 g of 778 g; use all of it"]


def test_surplus_is_no_op_by_default():
    plan, report, factors = rescale.rescale(make_plan(), {CH: 1397.0, "brown rice": 454.0, "cauliflower": 900.0}, order="1")
    assert factors == [] and plan.recipes == make_plan().recipes
    assert any("425 g more" in r for r in report)


def test_within_tolerance_ignored():
    _, _, factors = rescale.rescale(make_plan(), {CH: 972.42 * 0.96}, order="1")
    assert factors == []


def test_shortfall_scales_down():
    plan, _, factors = rescale.rescale(make_plan(), {CH: 700.0, "cauliflower": 900.0}, order="9")
    f = 700 / 972.42
    assert factors == [(CH, pytest.approx(f))]
    pr = plan.recipes[0]
    assert pr.grams[CH] == pytest.approx(700, abs=0.1) and pr.grams["brown rice"] == pytest.approx(85.75 * f, abs=0.01)
    assert pr.servings == {"Alex": 3}                              # round(4 * 0.72)
    p = pr.people[0]
    assert p.servings * p.container_g == pytest.approx(4 * 635.0 * f)   # total food conserved
    assert p.serving["kcal"] == pytest.approx(600 * p.container_g / 635.0)
    assert p.share == pytest.approx(1 / 3)
    assert [s.container for s in plan.eating] == [1, 2, 3]
    sh = {i.food: i for i in plan.shopping}
    assert sh[CH].grams == pytest.approx(700, abs=0.1) and sh[CH].bought_g == 700
    assert any(n.startswith("rescaled: ") and "order 9" in n and "x0.72" in n for n in plan.notes)


def test_stock_counts_as_available():
    plan, _, factors = rescale.rescale(make_plan(have=200.0), {CH: 600.0}, order="1")   # 800 of 972.42
    assert factors[0][1] == pytest.approx(800 / 972.42)
    assert {i.food: i for i in plan.shopping}[CH].grams == pytest.approx(600, abs=0.5)    # 800 total - 200 stock


def test_use_all_scales_up_capped():
    _, _, f = rescale.rescale(make_plan(), {CH: 1397.0}, use_all=True, order="1")
    assert f[0][1] == pytest.approx(1397 / 972.42)
    plan, _, f = rescale.rescale(make_plan(), {CH: 1397.0}, use_all=True, max_up=1.2, order="1")
    assert f[0][1] == 1.2
    assert plan.recipes[0].servings == {"Alex": 5}                 # round(4.8)


def test_nothing_delivered_is_not_rescaled():
    plan, report, factors = rescale.rescale(make_plan(), {CH: 0.0}, order="1")
    assert factors == [] and any("nothing delivered" in r for r in report)


def _short_email(tmp_path):
    e = json.loads(FIX.read_text())
    for i in e["parsed"]["items"]:
        if "Chicken Thigh" in i["name"]:
            i["detail"] = "Regular Price: $14.00 (Pkg. Wt. 2.0 LB @ $6.99/LB)"      # 907 g of 972
    f = tmp_path / "short.json"
    f.write_text(json.dumps(e))
    return f


def test_cli_dry_run_then_apply_is_idempotent(tmp_path, monkeypatch, capsys):
    from mealprep import site
    wrote = []
    monkeypatch.setattr(site, "write_site", lambda plan: wrote.append(plan) or Path("x.html"))
    orig = make_plan()
    plan_mod.save_plan(orig)
    before = paths.plan_json(orig.week).read_text()
    args = dict(week=orig.week, order="198695927", email_file=str(_short_email(tmp_path)), apply=False, use_all=False, max_up=1.5)
    assert rescale._cmd(SimpleNamespace(**args)) in (0, None)
    out = capsys.readouterr().out
    assert "Dry run" in out and "x0.93" in out
    assert paths.plan_json(orig.week).read_text() == before and not paths.plan_orig_json(orig.week).exists()

    assert rescale._cmd(SimpleNamespace(**{**args, "apply": True})) in (0, None)
    first = paths.plan_json(orig.week).read_text()
    assert paths.plan_orig_json(orig.week).read_text() == json.dumps(orig.to_dict(), indent=1)
    saved = plan_mod.load_plan(orig.week)
    assert saved.recipes[0].grams[CH] == pytest.approx(907.2, abs=0.5) and any(n.startswith("rescaled: ") for n in saved.notes)
    assert len(wrote) == 1

    assert rescale._cmd(SimpleNamespace(**{**args, "apply": True})) in (0, None)      # again: from the backup
    assert paths.plan_json(orig.week).read_text() == first
    assert sum(1 for n in plan_mod.load_plan(orig.week).notes if n.startswith("rescaled: ")) == 1
    assert paths.plan_orig_json(orig.week).read_text() == json.dumps(orig.to_dict(), indent=1)


def test_find_email_by_order_number(tmp_path):
    d = tmp_path / "emails"
    d.mkdir()
    (d / "a.json").write_text(FIX.read_text())
    assert rescale.find_email("198695927", d)["id"] == "1a20b8cc3e18d9e4"
    assert rescale.find_email("1", d) is None
