"""plan.py: selection, keeps_days ordering/freeze marks, shopping list, persistence, failure lines.
Vons answers come from tests/fixtures/vons/*.json; nothing touches the network or the cart."""
import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from mealprep import config, foods, history, pantry, paths, plan, recipe

FIX = Path(__file__).parent / "fixtures" / "vons"
COOK = "2026-11-01"      # a Sunday

MEAT = {"kcal": 150, "protein_g": 20, "fat_g": 7.5, "sat_fat_g": 3}
VEG = {"kcal": 30, "protein_g": 2, "carbs_g": 6, "fiber_g": 4}
RICE = {"kcal": 360, "protein_g": 7, "carbs_g": 77, "fiber_g": 3.5}
SAUCE = {"kcal": 100, "carbs_g": 10, "sugar_g": 10}


def make_recipe(name="synthetic bowl", meat="meat", veg="veg", keeps=4, freezes=False, tags=()):
    return recipe.parse({
        "name": name, "servings_basis": 4, "keeps_days": keeps, "freezes": freezes, "tags": list(tags),
        "components": {
            "protein": [{"food": meat, "qty": 1024, "per_100g": MEAT, "scalable": True}],
            "veg": [{"food": veg, "qty": 800, "per_100g": VEG, "scalable": True}],
            "carb": [{"food": "rice", "qty": 140, "per_100g": RICE, "scalable": True, "optional": True}],
            "sauce": [{"food": "sauce", "qty": 120, "per_100g": SAUCE}],
        }})


def cfg(servings=4, recipes=1, eaters=1):
    es = [{"name": "Alex", "kcal": 600, "servings_per_week": servings}]
    if eaters == 2:
        es.append({"name": "Sam", "kcal": 450, "servings_per_week": servings})
    return config.parse_config({"recipes": recipes, "eaters": es})


def foods_map():
    shipped = foods.load_foods()
    thighs = {**shipped["chicken thighs"], "aliases": ["meat"], "fdc": None}
    broc = {**shipped["broccoli"], "aliases": ["veg"], "fdc": None}
    return {"chicken thighs": thighs, "broccoli": broc}


CALLS = []


def search(q):
    CALLS.append(q)
    return json.loads((FIX / ("chicken_thighs.json" if "chicken" in q else "broccoli.json")).read_text())


@pytest.fixture(autouse=True)
def staples(mealprep_home):
    CALLS.clear()
    for f in ("rice", "sauce"):
        pantry.set_staple(f, "ok")


def build(recipes=None, c=None, **kw):
    return plan.build_plan(c or cfg(), recipes or [make_recipe()], COOK, search_fn=search,
                           foods=foods_map(), **kw)


# ---- end to end

def test_plan_end_to_end_shopping_list_and_serving_order():
    p = build()
    assert p.week == COOK and [r.name for r in p.recipes] == ["synthetic bowl"]
    assert [(s.day, s.date) for s in p.eating] == [(1, "2026-11-02"), (2, "2026-11-03"),
                                                    (3, "2026-11-04"), (4, "2026-11-05")]
    assert not p.freeze_slots
    by_food = {i.food: i for i in p.shopping}
    assert set(by_food) == {"meat", "veg"}                    # rice and sauce are staples
    meat, veg = by_food["meat"], by_food["veg"]
    assert meat.kind == "packaged" and meat.bought_g >= meat.grams
    assert veg.kind == "unit" and veg.products[0].bpn == "184290007"
    # loose broccoli crowns: ceil(grams / average weight) pieces
    (pick,) = veg.products
    assert pick.count * pick.unit_g >= veg.grams > (pick.count - 1) * pick.unit_g
    assert p.cost == pytest.approx(sum(i.cost for i in p.shopping))
    s = p.recipes[0].people[0].serving
    assert s["kcal"] == pytest.approx(600, rel=0.05) and s["protein_g"] >= 45


def test_every_search_is_cached_per_run():
    build()
    assert len(CALLS) == len(set(CALLS))


def test_save_load_roundtrip(mealprep_home):
    p = build(c=cfg(servings=4, eaters=2))
    path = plan.save_plan(p)
    assert path == paths.plan_json(COOK) and path.parent == paths.plans_dir()
    assert plan.load_plan(COOK) == p and plan.load_plan() == p
    assert {pp.eater for pp in p.recipes[0].people} == {"Alex", "Sam"}
    assert "Eating order" in plan.format_plan(p) and "Shopping list" in plan.format_plan(p)


def test_load_plan_missing_is_one_line():
    with pytest.raises(plan.PlanError, match="mealprep plan"):
        plan.load_plan()


def test_pantry_stock_is_subtracted_from_unit_items():
    full = {i.food: i for i in build().shopping}["veg"]
    pantry.add_stock("veg", f"{full.grams / 2:.0f} g")
    half = {i.food: i for i in build().shopping}["veg"]
    assert half.have_g > 0 and half.grams == pytest.approx(full.grams / 2, abs=2)


def test_low_staples_are_listed():
    pantry.set_staple("olive oil", "low")
    assert build().staples_needed == ("olive oil",)


# ---- failure lines

def test_unmapped_food_stops_with_one_actionable_line():
    r = make_recipe(veg="mystery root")
    with pytest.raises(plan.PlanError) as e:
        build([r])
    msg = str(e.value)
    assert "\n" not in msg and "mystery root" in msg and "foods.json" in msg and "pantry ok" in msg


def test_staple_satisfies_an_unmapped_food():
    pantry.set_staple("mystery root", "ok")
    p = build([make_recipe(veg="mystery root")])
    assert {i.food for i in p.shopping} == {"meat"}


def test_unmapped_recipe_is_skipped_when_another_works():
    good, bad = make_recipe("good"), make_recipe("bad", veg="mystery root")
    p = build([bad, good])
    assert [r.name for r in p.recipes] == ["good"]
    assert any("skipped bad" in n for n in p.notes)


def test_pinned_unmapped_recipe_stops():
    with pytest.raises(plan.PlanError, match="mystery root"):
        build([make_recipe("good"), make_recipe("bad", veg="mystery root")], pins=["bad"])


def test_expired_vons_session_says_vons_login():
    def boom(q):
        raise RuntimeError("401 Unauthorized")
    with pytest.raises(plan.PlanError, match="vons login"):
        plan.build_plan(cfg(), [make_recipe()], COOK, search_fn=boom, foods=foods_map())


def test_no_in_stock_candidate_stops():
    def none_in_stock(q):
        docs = search(q)
        for d in docs:
            d["inventoryAvailable"] = 0
        return docs
    with pytest.raises(plan.PlanError, match="no in-stock"):
        plan.build_plan(cfg(), [make_recipe()], COOK, search_fn=none_in_stock, foods=foods_map())


# ---- keeps_days ordering

def _pr(name, keeps, freezes, servings):
    return plan.PlannedRecipe(name, keeps, freezes, servings, {}, 1.0, 0.0, 0.0, {}, ())


def test_shortest_keeping_is_eaten_first():
    cook = dt.date.fromisoformat(COOK)
    slots = plan.order_servings(cfg(), [_pr("stew", 4, False, {"Alex": 2}), _pr("fish", 2, False, {"Alex": 2})], cook)
    assert [s.recipe for s in slots] == ["fish", "fish", "stew", "stew"]
    assert [s.day for s in slots] == [1, 2, 3, 4] and not any(s.freeze for s in slots)


def test_past_keeps_days_is_refused_unless_it_freezes():
    cook = dt.date.fromisoformat(COOK)
    with pytest.raises(plan.PlanError, match="keeps 3 days"):
        plan.order_servings(cfg(servings=5), [_pr("curry", 3, False, {"Alex": 5})], cook)
    slots = plan.order_servings(cfg(servings=5), [_pr("curry", 3, True, {"Alex": 5})], cook)
    assert [s.freeze for s in slots] == [False, False, False, True, True]
    assert "FREEZE" in plan.format_plan(plan.Plan(COOK, COOK, (), slots, ()))


def test_two_eaters_each_get_their_own_day_sequence():
    cook = dt.date.fromisoformat(COOK)
    slots = plan.order_servings(cfg(servings=2, eaters=2), [_pr("a", 4, False, {"Alex": 2, "Sam": 2})], cook)
    assert sorted((s.eater, s.day) for s in slots) == [("Alex", 1), ("Alex", 2), ("Sam", 1), ("Sam", 2)]


def test_servings_split_across_recipes():
    assert plan.split_servings(cfg(servings=4), 2) == [{"Alex": 2}, {"Alex": 2}]
    assert plan.split_servings(cfg(servings=5), 2) == [{"Alex": 3}, {"Alex": 2}]


# ---- selection

def test_preferred_tag_and_recency_decide_the_pick():
    a, b = make_recipe("a", tags=["fish"]), make_recipe("b", tags=["chicken"])
    history.update(lambda d: d.update(preferred=["chicken"]))
    assert [r.name for r in build([a, b]).recipes] == ["b"]
    history.record_plan("2026-10-18", ["b"])               # cooked 2 weeks ago -> penalised
    assert [r.name for r in build([a, b]).recipes] == ["a"]


def test_skips_and_pins():
    a, b = make_recipe("a"), make_recipe("b")
    history.skip("a")
    assert [r.name for r in build([a, b]).recipes] == ["b"]
    history.skip("a", on=False)
    assert [r.name for r in build([a, b], pins=["b"]).recipes] == ["b"]
    history.pin(COOK, "a")
    assert [r.name for r in build([a, b]).recipes] == ["a"]


def test_pin_by_slug():
    a = make_recipe("Korean Beef Bowls")
    assert [r.name for r in build([a, make_recipe("other")], pins=["korean-beef-bowls"]).recipes] == ["Korean Beef Bowls"]


def test_shared_perishables_bonus_picks_the_pair():
    a, b = make_recipe("a"), make_recipe("b")
    c = make_recipe("c", veg="mystery root")
    pantry.set_staple("mystery root", "ok")
    keys = {r.name: plan.resolve_foods(r, foods_map(), pantry.load()["staples"]) for r in (a, b, c)}
    order = plan.rank_combos([a, b, c], keys, 2, [], {"a": 0, "b": 0, "c": 0})
    assert [r.name for r in order[0]] == ["a", "b"]         # share chicken thighs and broccoli


def test_two_recipes_share_one_loose_produce_line():
    p = build([make_recipe("a"), make_recipe("b")], c=cfg(servings=4, recipes=2))
    veg = [i for i in p.shopping if i.key == "broccoli"]
    assert len(veg) == 1 and set(veg[0].recipes) == {"a", "b"}
    assert len([i for i in p.shopping if i.kind == "packaged"]) == 2


def test_yield_buys_enough_whole_produce():
    def bought(y):
        fm = foods_map()
        fm["broccoli"] = {**fm["broccoli"], "yield": y}
        p = plan.build_plan(cfg(), [make_recipe()], COOK, search_fn=search, foods=fm)
        return next(i for i in p.shopping if i.key == "broccoli")
    full, half = bought(1.0), bought(0.5)
    assert half.grams == full.grams                         # recipe grams unchanged
    assert half.bought_g >= 2 * full.grams                 # bought for the usable half


def test_perishables_are_not_default_staples():
    shipped = pantry.load()["staples"]
    for f in ("garlic", "lime juice", "lemon juice", "fresh ginger"):
        assert f not in shipped
        foods.lookup(f)                                    # bought instead: has a Vons spec


def test_history_preserves_foreign_keys():
    history.update(lambda d: d.update(cart={"2026-11-01": {"123": 2}}))
    history.record_plan(COOK, ["x"])
    h = history.load()
    assert h["cart"] == {"2026-11-01": {"123": 2}} and h["planned"][COOK] == ["x"]


def test_next_cook_day():
    assert history.next_cook_day(dt.date(2026, 10, 29)) == dt.date(2026, 11, 1)
    assert history.next_cook_day(dt.date(2026, 11, 1)) == dt.date(2026, 11, 1)


def with_steps(r, **uses):
    return dataclasses.replace(r, steps=(recipe.Step("go", "go", 20, 5, (), uses),))


def test_unavailable_equipment_makes_recipe_ineligible_with_reason():
    a, b = with_steps(make_recipe("a"), grill=450), make_recipe("b")
    no_grill = ("oven", "stovetop")
    sel = plan.prepare_selection([a, b], COOK, 1, foods=foods_map(), equipment=no_grill)
    assert [r.name for r in sel.eligible] == ["b"]
    assert any("a: needs grill" in n for n in sel.notes)
    assert [r.name for r in plan.prepare_selection([a, b], COOK, 1, foods=foods_map()).eligible] == ["a", "b"]
    with pytest.raises(plan.PlanError, match="needs grill"):
        plan.prepare_selection([a, b], COOK, 1, pins=["a"], foods=foods_map(), equipment=no_grill)
    c = config.parse_config({"equipment": ["oven", "stovetop"], "eaters": [{"name": "D"}]})
    assert [r.name for r in plan.build_plan(c, [a, b], COOK, search_fn=search, foods=foods_map()).recipes] == ["b"]


def test_two_instant_pot_recipes_are_penalized():
    a, b = (with_steps(make_recipe(n), instant_pot=1) for n in "ab")
    c = make_recipe("c")
    keys = {r.name: plan.resolve_foods(r, foods_map(), pantry.load()["staples"]) for r in (a, b, c)}
    bd = plan.pair_breakdown(a, b, plan.ScoreContext(keys=keys))
    assert bd["instant_pot"] < 0 and plan.pair_breakdown(a, c, plan.ScoreContext(keys=keys))["instant_pot"] == 0
    order = plan.rank_combos([a, b, c], keys, 2, [], {"a": 0, "b": 0, "c": 0})
    assert {r.name for r in order[-1]} == {"a", "b"}


def test_explicit_pin_may_name_a_candidate(monkeypatch):
    cand = dataclasses.replace(make_recipe("new souvlaki"), status="candidate")
    monkeypatch.setattr(recipe, "load_all", lambda *a, **kw: [cand])
    p = build([make_recipe("a")], pins=["new-souvlaki"])
    assert [(r.name, r.trial) for r in p.recipes] == [("new souvlaki", True)]
    with pytest.raises(plan.PlanError, match="not found"):
        build([make_recipe("a")], pins=["nope"])


def test_staple_matches_through_a_food_alias():
    f = {**foods_map(), "garlic": {"aliases": ["garlic raw"], "pinned": ["1"], "query": "garlic", "fdc": None}}
    r = recipe.parse({"name": "g", "servings_basis": 4, "components": {
        "protein": [{"food": "meat", "qty": 1000, "per_100g": MEAT, "scalable": True}],
        "other": [{"food": "garlic raw", "qty": 10, "per_100g": VEG}]}})
    assert plan.resolve_foods(r, f, {"garlic": "ok"})["garlic raw"] == ("staple", "ok")
    assert plan.resolve_foods(r, f, {})["garlic raw"] == ("food", "garlic")
