"""swap.py: replace a week's recipe in plan + cart. Fake Vons and fake planner; no network."""
import pytest

from mealprep import db, history, plan as plan_mod, swap
from test_shop import BEEF, CHEESE, FakeVons, beef_item, cheese_item, cheese_search, fixture_search, make_plan, pinned_foods  # noqa: F401

WEEK = "2026-11-01"


def search(q):
    return fixture_search(q) if "beef" in q else cheese_search(q)


def test_new_pins():
    assert swap.new_pins(["chili"], "bowls", None) == ["bowls"]
    assert swap.new_pins(["chili", "curry"], "bowls", "chili") == ["bowls", "curry"]
    with pytest.raises(swap.SwapError, match="--out"):
        swap.new_pins(["chili", "curry"], "bowls", None)
    with pytest.raises(swap.SwapError, match="already"):
        swap.new_pins(["chili"], "chili", None)
    with pytest.raises(swap.SwapError, match="not in the plan"):
        swap.new_pins(["chili"], "bowls", "curry")


def test_replan_replaces_pins_and_restores_them_on_failure(monkeypatch):
    monkeypatch.setattr(swap.config_mod, "load_config", lambda: None)
    monkeypatch.setattr(swap.recipe_mod, "load_all", lambda *a, **kw: [])
    history.pin(WEEK, "chili")
    seen = []
    swap.replan(WEEK, ["bowls"], 1, 0, build=lambda *a, **kw: seen.append(history.load()["pins"][WEEK]))
    assert seen == [["bowls"]] and history.load()["pins"][WEEK] == ["bowls"]

    def boom(*a, **kw):
        raise plan_mod.PlanError("infeasible")
    with pytest.raises(plan_mod.PlanError):
        swap.replan(WEEK, ["souvlaki"], 1, 0, build=boom)
    assert history.load()["pins"][WEEK] == ["bowls"]


def test_refill_takes_out_the_old_fill_and_adds_the_new(pinned_foods):
    v = FakeVons()
    start_cheese = v.qty(CHEESE)
    shop_log = lambda *a: None
    from mealprep import shop
    shop.fill(make_plan([beef_item(count=2)]), v, search, log=shop_log)
    assert v.qty(BEEF) == 2
    assert swap.refill(make_plan([cheese_item(2)]), v, search, log=shop_log) == 0
    assert v.qty(BEEF) == 0 and v.qty(CHEESE) == start_cheese + 2
    assert db.cart_record(WEEK)["added"] == {CHEESE: 2}


def test_refill_touches_nothing_if_the_new_list_cannot_be_resolved(pinned_foods):
    from mealprep import shop
    v = FakeVons()
    shop.fill(make_plan([beef_item()]), v, search, log=lambda *a: None)
    n = len(v.calls)
    bad = plan_mod.ShopItem("x", "ground beef lean", "unit", 1.0, 1.0, 0.0, (), 0.0)
    with pytest.raises(shop.ShopError):
        swap.refill(make_plan([bad]), v, search, log=lambda *a: None)
    assert len(v.calls) == n and v.qty(BEEF) == 1


def test_cached_search_calls_once():
    calls = []
    f = swap.cached(lambda q: calls.append(q) or [q])
    assert f("a") == f("a") == ["a"] and calls == ["a"]
