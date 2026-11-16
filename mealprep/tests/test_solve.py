"""solve.py: synthetic known-answer recipes, pack choice by cost, leftovers, macros following the
product picked, infeasible reporting, the two-person check, and the starter recipes (real FDC db)."""
from dataclasses import dataclass
from pathlib import Path

import pytest

from mealprep import config, nutrition, recipe, solve
from mealprep.solve import Pack

REAL_DB = Path.home() / ".config" / "mealprep" / "fdc.sqlite"
needs_real = pytest.mark.skipif(not REAL_DB.exists(), reason="real FDC db not loaded (mealprep fdc-load)")

MEAT93 = {"kcal": 150, "protein_g": 20, "fat_g": 7.5, "sat_fat_g": 3}
MEAT90 = {"kcal": 176, "protein_g": 20, "fat_g": 10, "sat_fat_g": 4.5}
VEG = {"kcal": 30, "protein_g": 2, "carbs_g": 6, "fiber_g": 4}
RICE = {"kcal": 360, "protein_g": 7, "carbs_g": 77, "fiber_g": 3.5}
SAUCE = {"kcal": 100, "carbs_g": 10, "sugar_g": 10}


def make_recipe(veg=VEG, rice=RICE, veg_min=0, veg_flex=None):
    """4 servings, exactly 2400 kcal: 600 kcal, 57.65 g protein, 32.7 g net carbs, 9.2 g fiber,
    3 g added sugar, 7.7 g sat fat, 200 g veg per serving."""
    return recipe.parse({
        "name": "synthetic bowl", "servings_basis": 4,
        "components": {
            "protein": [{"food": "meat", "qty": 1024, "per_100g": MEAT93, "scalable": True}],
            "veg": [{"food": "veg", "qty": 800, "per_100g": veg, "scalable": True, "min_g_per_serving": veg_min,
                     **({"flex": veg_flex} if veg_flex is not None else {})}],
            "carb": [{"food": "rice", "qty": 140, "per_100g": rice, "scalable": True, "optional": True}],
            "sauce": [{"food": "sauce", "qty": 120, "per_100g": SAUCE}],
        }})


def eaters(*specs):
    return config.parse_config({"eaters": [dict(s) for s in specs]}).eaters


ALEX = {"name": "Alex", "kcal": 600, "servings_per_week": 4}


def pack(name, g, price, n=MEAT93, **kw):
    return Pack(name, g, price, nutrients_100g=nutrition.Nutrients(**n), **kw)


def test_known_answer_exact_packs():
    r = make_recipe()
    res = solve.solve(r, eaters(ALEX), {"meat": [pack("meat 1/2 kg", 512, 5.0)]})
    assert res.ok
    assert res.grams == pytest.approx({"meat": 1024, "veg": 800, "rice": 140, "sauce": 120}, rel=1e-6)
    assert res.ratio_deviation == pytest.approx(0, abs=1e-6)
    assert res.scale == pytest.approx(1.0)
    (p,) = res.packs
    assert p.packs == 2 and p.bought_g == 1024 and p.leftover_g == pytest.approx(0, abs=1e-6)
    assert res.cost == 10.0 and res.leftovers == {}
    (d,) = res.people
    assert d.serving.kcal == pytest.approx(600) and d.serving.protein_g == pytest.approx(57.65)
    assert d.container_g == pytest.approx(2084 / 4)
    assert "meat: 2 x meat 1/2 kg" in res.format()


def test_cheapest_pack_wins_at_same_deviation():
    r = make_recipe()
    cands = [pack("small", 512, 5.0), pack("value", 1024, 8.0), pack("pricey", 1024, 12.0)]
    res = solve.solve(r, eaters(ALEX), {"meat": cands})
    assert res.ok
    (p,) = res.packs
    assert [(c.name, n) for c, n in p.items] == [("value", 1)]
    assert res.cost == 8.0
    # 2 x small (1024 g, $10) is dominated by the value pack and never tried; runner-ups cost more
    assert res.alternatives and all(a.cost_term > res.cost_term for a in res.alternatives)


def test_leftover_reported_and_discounted():
    r = make_recipe()
    res = solve.solve(r, eaters(ALEX), {"meat": [pack("700 g", 700, 6.0)]})
    assert res.ok
    (p,) = res.packs
    assert p.packs == 2 and p.bought_g == 1400
    assert p.used_g == pytest.approx(1024, rel=1e-4)                 # kcal stays on target, rest to stock
    assert res.leftovers == {"meat": pytest.approx(376, rel=1e-3)}
    assert res.cost_term == pytest.approx(12 - 0.5 * 12 * 376 / 1400, rel=1e-3)


def test_two_pack_sizes_of_one_product():
    r = make_recipe()
    res = solve.solve(r, eaters(dict(ALEX, servings_per_week=8)),
                      {"meat": [pack("1 lb", 512, 5.0, fdc_id=None), pack("3 lb", 1536, 9.0)]})
    assert res.ok
    assert sorted((c.name, n) for c, n in res.packs[0].items) == [("1 lb", 1), ("3 lb", 1)]
    assert res.grams["meat"] == pytest.approx(2048, rel=1e-4) and res.cost == 14.0


def test_macros_follow_the_product_picked():
    """90% lean is cheaper but its sat fat breaks the cap at the recipe ratio; 93% wins on deviation."""
    r = make_recipe()
    e = eaters(dict(ALEX, sat_fat_max=8))
    res = solve.solve(r, e, {"meat": [pack("90% lean", 1024, 6.0, MEAT90), pack("93% lean", 1024, 9.0)]})
    assert res.ok and res.packs[0].items[0][0].name == "93% lean"
    assert res.people[0].serving.sat_fat_g == pytest.approx(7.68)
    only90 = solve.solve(r, e, {"meat": [pack("90% lean", 1024, 6.0, MEAT90)]})
    # either it can't be made to fit, or only by moving off the recipe's ratios
    assert not only90.ok or only90.ratio_deviation > 0.05
    if only90.ok:
        assert only90.people[0].serving.sat_fat_g <= 8 + 1e-6


def test_product_fdc_id_supplies_nutrients(fdc_db):
    r = make_recipe()
    thigh = nutrition.nutrients(4, fdc_db)
    res = solve.solve(r, eaters(ALEX), {"meat": [Pack("thighs", 500, 7.0, fdc_id=4)]}, db=fdc_db)
    x = res.nearest.grams if not res.ok else res.grams
    people = res.nearest.people if not res.ok else res.people
    expect = (x["meat"] * thigh.protein_g / 100 + x["veg"] * 0.02 + x["rice"] * 0.07) / 4
    assert people[0].serving.protein_g == pytest.approx(expect, rel=1e-6)


def test_infeasible_names_constraint_margin_and_nearest():
    no_fiber = dict(VEG, fiber_g=0)
    r = make_recipe(veg=no_fiber, rice=dict(RICE, fiber_g=0))
    res = solve.solve(r, eaters(ALEX), {"meat": [pack("1 lb", 454, 5.0)]})
    assert not res.ok and isinstance(res, solve.Infeasible)
    assert res.failing.constraint == "fiber min" and res.failing.eater == "Alex"
    assert res.failing.margin == pytest.approx(8.0)
    assert res.nearest.packs and res.nearest.packs[0].packs >= 2
    assert [v.constraint for v in res.nearest.violations] == ["fiber min"]   # the rest is satisfied
    assert "INFEASIBLE" in res.format() and "fiber min 0.0 vs 8.0 (short by 8.0)" in res.format()


def test_recipe_min_g_per_serving_is_enforced():
    r = make_recipe(veg_min=250)                                       # recipe has 200 g/serving
    res = solve.solve(r, eaters(ALEX), {"meat": [pack("1/2 kg", 512, 5.0)]})
    assert res.ok and res.grams["veg"] >= 1000 - 1e-6
    assert res.deviations["veg"] > 0.2


def test_default_flex_limits_how_far_a_component_moves():
    """veg needs much more veg (500 g/serving vs 200): beyond the default +-30%, a looser flex is needed."""
    meat = {"meat": [pack("1/2 kg", 512, 5.0)]}
    tight = solve.solve(make_recipe(veg_min=500), eaters(ALEX), meat)
    assert not tight.ok and tight.failing.constraint == "veg min g/serving"
    loose = solve.solve(make_recipe(veg_min=500, veg_flex=2.0), eaters(ALEX), meat)
    assert loose.ok and loose.deviations["veg"] > solve.DEFAULT_FLEX
    assert loose.max_deviation == pytest.approx(loose.deviations["veg"], abs=1e-3)
    # flex 0 pins the ingredient to the batch scale; the others take up the slack
    pinned = solve.solve(make_recipe(veg_min=250, veg_flex=0), eaters(ALEX), meat)
    assert pinned.ok and pinned.deviations["veg"] == pytest.approx(0, abs=1e-9)


def test_max_deviation_is_largest_single_component():
    res = solve.solve(make_recipe(veg_min=250), eaters(ALEX), {"meat": [pack("1/2 kg", 512, 5.0)]})
    assert res.ok and res.max_deviation == pytest.approx(max(abs(d) for d in res.deviations.values()))
    assert res.max_deviation <= res.ratio_deviation + 1e-9 and res.max_deviation <= solve.DEFAULT_FLEX + 1e-6
    assert "max" in res.format()


def test_two_people_share_batch_by_kcal():
    r = make_recipe()
    sam = {"name": "Sam", "kcal": 450, "servings_per_week": 4}
    res = solve.solve(r, eaters(ALEX, sam), {"meat": [pack("1/2 kg", 512, 5.0)]})
    assert res.ok
    d, s = res.people
    assert d.share == pytest.approx(600 / 4200) and s.share == pytest.approx(450 / 4200)
    assert d.serving.kcal == pytest.approx(600) and s.serving.kcal == pytest.approx(450)
    assert s.container_g / d.container_g == pytest.approx(0.75)
    assert res.packs[0].packs == 4 and res.leftovers["meat"] == pytest.approx(2048 - 1.75 * 1024, rel=1e-3)
    for pp in res.people:                                              # every person meets their own targets
        t, v = pp.targets, pp.serving
        assert v.protein_g >= t.protein_min - 1e-6 and v.net_carbs_g <= t.net_carbs_max + 1e-6
        assert v.fiber_g >= t.fiber_min - 1e-6 and v.veg_g >= t.veg_min_g - 1e-6


def test_two_people_own_targets_checked():
    """Sam's absolute protein floor is checked on Sam's smaller container, not Alex's."""
    r = make_recipe()
    meat = {"meat": [pack("1/2 kg", 512, 5.0)]}
    sam = {"name": "Sam", "kcal": 450, "servings_per_week": 4, "protein_min": 50, "protein_aim": 50}
    res = solve.solve(r, eaters(ALEX, sam), meat)
    assert res.ok                                                      # fixable: more meat, less rice
    assert res.people[1].serving.protein_g >= 50 - 1e-6
    assert res.ratio_deviation > 0.05                                 # 43.2 g at the recipe ratio
    impossible = solve.solve(r, eaters(ALEX, dict(sam, protein_min=80, protein_aim=80)), meat)
    assert not impossible.ok
    assert any(v.eater == "Sam" and v.constraint == "protein min" for v in impossible.nearest.violations)


def test_no_candidates_means_any_pack_size_and_duck_typed_products():
    r = make_recipe()
    res = solve.solve(r, eaters(ALEX))
    assert res.ok and res.packs == () and res.continuous == ("meat",)

    @dataclass
    class Cand:                                                        # shaped like foods.Candidate
        bpn: str
        name: str
        price: float
        fdc_id: int | None
        pack_g: float | None
        in_stock: bool = True
        nutrients_100g: object = nutrition.Nutrients(**MEAT93)

        @property
        def unit_g(self):
            return self.pack_g

    cands = [Cand("1", "out", 1.0, None, 1024, in_stock=False), Cand("2", "noweight", 1.0, None, None),
             Cand("3", "ok", 9.0, None, 1024)]
    res = solve.solve(r, eaters(ALEX), {"meat": cands})
    assert res.ok and res.packs[0].items[0][0].bpn == "3"
    with pytest.raises(solve.SolveError):
        solve.solve(r, eaters(ALEX), {"meat": cands[:2]})
    with pytest.raises(solve.SolveError):
        solve.solve(r, eaters(ALEX), {"nope": cands})


@needs_real
@pytest.mark.parametrize("name", ["korean-beef-bowls", "salsa-verde-chicken-black-beans", "beef-and-bean-chili"])
def test_starter_recipes_solve_default_targets(name, monkeypatch):
    monkeypatch.setenv("MEALPREP_HOME", str(REAL_DB.parent))
    r = recipe.load(name)
    e = config.parse_config({"eaters": [ALEX]}).eaters
    assert solve.solve(r, e).ok
    two = config.parse_config({"eaters": [ALEX, {"name": "Sam", "kcal": 450}]}).eaters
    assert solve.solve(r, two).ok
