"""pick.py: weighted-random pick, seedable, feasibility, score breakdown, pluggable terms."""
import random

import pytest

from mealprep import history, pantry, pick, plan, recipe
from test_plan import cfg, make_recipe, foods_map, staples  # noqa: F401  (staples: autouse fixture)


def names(picks):
    return [p.names for p in picks]


def run(recipes, **kw):
    kw.setdefault("rng", random.Random(1))
    return pick.pick(kw.pop("c", cfg()), recipes, "2026-11-01", foods=foods_map(), **kw)


def pool():
    return [make_recipe(n) for n in "abcde"]


def test_seed_is_repeatable_and_varies():
    assert names(run(pool(), rng=random.Random(5), candidates=3)) == names(run(pool(), rng=random.Random(5), candidates=3))
    firsts = {run(pool(), rng=random.Random(s))[0].names for s in range(30)}
    assert len(firsts) > 1


def test_candidates_are_distinct_and_best_is_deterministic():
    got = names(run(pool(), candidates=4))
    assert len(got) == len(set(got)) == 4
    history.update(lambda d: d.update(preferred=["chicken"]))
    ps = [make_recipe("x", tags=["chicken"])] + [make_recipe(n) for n in "yz"]
    assert run(ps, rng=None)[0].names == ("x",)


def test_two_recipes_and_weighting_favours_high_score():
    history.update(lambda d: d.update(preferred=["chicken"]))
    ps = [make_recipe("hi", tags=["chicken"])] + [make_recipe(n) for n in "bcdef"]
    hits = sum("hi" in run(ps, c=cfg(recipes=2), n_recipes=2, rng=random.Random(s))[0].names for s in range(60))
    assert hits > 60 * 2 / 6          # well above the uniform 1/3


def test_respects_skips_recent_and_pins():
    history.skip("a")
    history.record_plan("2026-10-25", ["b"])          # last week: heavy penalty
    for s in range(20):
        got = run(pool(), rng=random.Random(s))[0].names
        assert "a" not in got
    assert run(pool(), rng=None)[0].names != ("b",)
    assert run(pool(), pins=["b"], rng=random.Random(2))[0].names == ("b",)


def test_infeasible_recipes_are_never_picked():
    # a recipe with no protein-bearing food cannot meet the protein minimum however packs are chosen
    junk = recipe_junk()
    for s in range(15):
        assert "junk" not in run([junk, *pool()], rng=random.Random(s))[0].names
    with pytest.raises(plan.PlanError, match="no feasible"):
        run([junk, recipe_junk("junk2")], rng=random.Random(0))


def recipe_junk(name="junk"):
    return recipe.parse({
        "name": name, "servings_basis": 4, "keeps_days": 4,
        "components": {"carb": [{"food": "rice", "qty": 400, "per_100g": {"kcal": 360, "carbs_g": 77}}]}})


def test_breakdown_lists_every_term_and_sums():
    history.update(lambda d: d.update(preferred=["chicken"]))
    p = run([make_recipe("a", tags=["chicken"]), make_recipe("b")], c=cfg(recipes=2), n_recipes=2)[0]
    assert set(p.breakdown) == {t.name for t in plan.RECIPE_TERMS + plan.PAIR_TERMS}
    assert p.score == pytest.approx(sum(p.breakdown.values()))
    assert p.breakdown["preferred"] == plan.W_PREFERRED and p.breakdown["shared"] > 0
    out = pick.format_pick([p])
    assert "preferred +3.0" in out and "shared" in out and "total by term" in out


def test_new_score_term_is_picked_up(monkeypatch):
    monkeypatch.setattr(plan, "RECIPE_TERMS", [*plan.RECIPE_TERMS,
                        plan.ScoreTerm("ratings", 100.0, lambda r, ctx: 1 if r.name == "c" else 0)])
    p = run(pool(), rng=None)[0]
    assert p.names == ("c",) and p.breakdown["ratings"] == 100.0
    assert "ratings +100.0" in pick.format_pick([p])


def test_plan_random_uses_seed(mealprep_home):
    from test_plan import build
    a = [r.name for r in build(pool(), rng=random.Random(3)).recipes]
    assert a == [r.name for r in build(pool(), rng=random.Random(3)).recipes]
    assert {tuple(r.name for r in build(pool(), rng=random.Random(s)).recipes) for s in range(15)} != {tuple(a)}
