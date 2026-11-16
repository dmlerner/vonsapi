"""protein.py: main protein derivation; planner protein-variety terms; config weights."""
import random

import pytest

from mealprep import config, foods, history, pick, plan, protein
from test_plan import cfg, make_recipe, staples  # noqa: F401


def foods_map():
    shipped = foods.load_foods()
    return {"chicken thighs": {**shipped["chicken thighs"], "fdc": None},
            "ground beef lean": {**shipped["ground beef lean"], "fdc": None},
            "broccoli": {**shipped["broccoli"], "aliases": ["veg"], "fdc": None}}


def chicken(name, **kw):
    return make_recipe(name, meat="chicken thighs", **kw)


def beef(name):
    return make_recipe(name, meat="93% lean ground beef")


@pytest.mark.parametrize("food,want", [
    ("boneless skinless chicken thighs", "chicken"), ("93% lean ground turkey", "turkey"),
    ("beef chuck roast boneless", "beef"), ("pork tenderloin", "pork"), ("extra firm tofu", "soy"),
    ("whole eggs", "eggs"), ("salmon fillet", "fish"), ("shrimp", "shrimp"), ("lamb shoulder", "lamb"),
])
def test_classify(food, want):
    assert protein.main_protein(make_recipe("x", meat=food)) == want


def test_unmatched_falls_back_to_food_name():
    assert protein.main_protein(make_recipe("x", meat="mystery")) == "mystery"


def test_override_attribute_wins_and_raw_helper():
    r = make_recipe("x", meat="chicken thighs")
    object.__setattr__(r, "main_protein", " Duck ")
    assert protein.main_protein(r) == "duck"
    assert protein.main_protein_override({"main_protein": "Lamb"}) == "lamb"
    assert protein.main_protein_override({}) is None


def test_meat_outranks_beans_in_protein_category():
    from mealprep import recipe
    r = recipe.parse({"name": "chili", "servings_basis": 4, "components": {
        "protein": [{"food": "canned black beans", "qty": 800, "per_100g": {"protein_g": 8, "kcal": 90}},
                    {"food": "ground beef", "qty": 300, "per_100g": {"protein_g": 20, "kcal": 200}}]}})
    assert protein.main_protein(r) == "beef"
    r2 = recipe.parse({"name": "bean bowl", "servings_basis": 4, "components": {
        "protein": [{"food": "canned black beans", "qty": 800, "per_100g": {"protein_g": 8, "kcal": 90}}]}})
    assert protein.main_protein(r2) == "legume"


def sel_scores(recipes, week="2026-11-08", n=1, **kw):
    sel = plan.prepare_selection(recipes, week, n, foods=foods_map(), **kw)
    return sel, {r.name: plan.score_breakdown(r, sel.ctx) for r in recipes}


def test_same_week_penalty_on_pair():
    a, b, c = chicken("a"), chicken("b"), beef("c")
    sel, _ = sel_scores([a, b, c], n=2)
    assert plan.pair_breakdown(a, b, sel.ctx)["protein_same_week"] == -8.0
    assert plan.pair_breakdown(a, c, sel.ctx)["protein_same_week"] == 0
    assert plan.combo_breakdown([a, b], sel.ctx)["protein_same_week"] == -8.0


def test_last_week_penalty_and_weights_from_config():
    a, b, c = chicken("a"), chicken("b"), beef("c")
    history.record_plan("2026-11-01", ["a"])
    sel, bd = sel_scores([a, b, c])
    assert bd["b"]["protein_last_week"] == -6.0     # other chicken recipe last week
    assert bd["c"]["protein_last_week"] == 0
    assert bd["a"]["protein_last_week"] == 0         # same recipe: `recent` handles it
    sel, bd = sel_scores([a, b, c], protein_weights={"same_week": 1, "last_week": 2})
    assert bd["b"]["protein_last_week"] == -2.0
    history.record_plan("2026-10-18", ["c"])         # three weeks ago: no protein penalty
    sel, bd = sel_scores([a, b, c])
    assert bd["c"]["protein_last_week"] == 0


def test_pick_avoids_repeating_protein_and_shows_it():
    history.record_plan("2026-11-01", ["a"])
    ps = [chicken("a"), chicken("b"), beef("c")]
    got = pick.pick(cfg(), ps, "2026-11-08", foods=foods_map(), rng=None)
    assert got[0].names == ("c",)
    assert got[0].breakdown["protein_last_week"] == 0
    text = pick.format_pick(got)
    assert "protein: c: beef" in text


def test_pick_two_recipes_prefers_different_proteins():
    ps = [chicken("a"), chicken("b"), beef("c")]
    got = pick.pick(cfg(recipes=2), ps, "2026-11-08", n_recipes=2, foods=foods_map(), rng=None)
    assert "c" in got[0].names


def test_config_weights():
    c = config.parse_config({"eaters": [{"name": "D"}], "protein_variety": {"same_week": 3}})
    assert c.protein_weights == {"same_week": 3.0, "last_week": 6.0}
    assert config.parse_config({"eaters": [{"name": "D"}]}).protein_weights == config.DEFAULT_PROTEIN_WEIGHTS
    with pytest.raises(config.ConfigError):
        config.parse_config({"eaters": [{"name": "D"}], "protein_variety": {"nope": 1}})
    with pytest.raises(config.ConfigError):
        config.parse_config({"eaters": [{"name": "D"}], "protein_variety": {"same_week": -1}})
