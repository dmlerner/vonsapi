"""schedule.py: interleaving two recipes, oven clashes, order and total time (no FDC needed)."""
from pathlib import Path

import pytest

from mealprep import schedule
from mealprep.recipe import Recipe, Step


def R(name, *steps):
    return Recipe(name=name, servings_basis=4, components=(), steps=tuple(steps))


def S(id, minutes, hands, after=(), **uses):
    return Step(id, id, minutes, hands, tuple(after), uses)


def by_id(tl):
    return {e.id: e for e in tl.entries}


def test_passive_gap_is_filled_and_total():
    rice = R("rice", S("cook", 45, 2), S("pack", 10, 10, ["cook"]))
    beef = R("beef", S("brown", 10, 10, skillet=1))
    tl = schedule.schedule([rice, beef])
    e = by_id(tl)
    assert e["rice:cook"].start == 0                      # longest passive first
    assert e["beef:brown"].start == 2                     # cook is free while rice runs
    assert e["rice:pack"].start == 45                     # right when rice finishes
    assert e["rice:cook"].timers[0].minutes == 43 and e["rice:cook"].timers[0].start == 2
    assert tl.total_minutes == 55                         # skillet wash also fits in the gap


def test_oven_clash_serialised_same_temp_shared():
    a = R("a", S("roast", 30, 3, oven=425))
    b = R("b", S("bake", 30, 3, oven=350))
    tl = schedule.schedule([a, b])
    e = by_id(tl)
    first, second = sorted([e["a:roast"], e["b:bake"]], key=lambda x: x.start)
    assert second.start >= first.end                      # never two temps at once
    assert tl.total_minutes == 60

    c = R("c", S("roast", 30, 3, oven=425))
    tl2 = schedule.schedule([a, c])
    assert tl2.total_minutes == 33                        # same temp shares the oven, hands-on serial


def test_hands_on_never_overlaps_and_order_respects_after():
    r1 = R("x", S("p", 20, 5), S("q", 10, 10, ["p"]))
    r2 = R("y", S("p", 15, 15), S("q", 5, 5, ["p"]))
    tl = schedule.schedule([r1, r2])
    hands = sorted((e.start, e.hands_end) for e in tl.entries if e.hands_on)
    assert all(b[0] >= a[1] for a, b in zip(hands, hands[1:]))
    e = by_id(tl)
    assert e["x:q"].start >= e["x:p"].end and e["y:q"].start >= e["y:p"].end


def test_cleanup_slotted_after_equipment_use():
    a = R("a", S("brown", 10, 10, **{"big skillet": 1}))
    tl = schedule.schedule([a])
    clean = [e for e in tl.entries if e.kind == "cleanup"]
    assert len(clean) == 1 and clean[0].start == 10
    assert clean[0].recipe == "a"


def test_cleanup_fills_gap():
    a = R("a", S("brown", 10, 10, pot=1), S("long", 60, 1, ["brown"]))
    tl = schedule.schedule([a])
    e = by_id(tl)
    assert e["a:clean-pot"].start < e["a:long"].end       # done while long step is passive


def test_duplicate_recipe_names_rejected():
    with pytest.raises(schedule.ScheduleError):
        schedule.schedule([R("a", S("x", 1, 1)), R("a", S("x", 1, 1))])


@pytest.mark.skipif(not (Path.home() / ".config/mealprep/fdc.sqlite").exists(), reason="real FDC db not loaded")
def test_real_recipes_and_cli(capsys, monkeypatch):
    monkeypatch.setenv("MEALPREP_HOME", str(Path.home() / ".config" / "mealprep"))
    from mealprep import cli
    assert cli.main(["schedule", "korean-beef-bowls", "salsa-verde-chicken-black-beans"]) == 0
    out = capsys.readouterr().out
    assert "Total:" in out


def test_grill_has_preheat_and_full_attention_and_blocks_other_hands_on():
    g = R("g", S("sear", 15, 3, grill=450))
    o = R("o", S("chop", 10, 10))
    e = by_id(schedule.schedule([g, o]))
    pre = e["g:preheat-grill"]
    assert pre.passive == 9 and pre.equipment == {"grill": 450}
    assert e["g:sear"].start >= pre.end and e["g:sear"].hands_on == 15 and e["g:sear"].passive == 0
    ch = e["o:chop"]
    assert not (ch.start < e["g:sear"].end and e["g:sear"].start < ch.end)    # one cook
    assert ch.start == pre.hands_end                                         # chops during preheat


def test_sous_vide_preheat_then_long_passive():
    r = R("s", S("bath", 90, 5, **{"sous vide": "140F"}))
    o = R("o", S("chop", 10, 10))
    e = by_id(schedule.schedule([r, o]))
    assert e["s:bath"].start >= e["s:preheat-sous-vide"].end and e["s:bath"].passive == 85
    assert e["o:chop"].start < e["s:bath"].end                                # cook free during the bath


def test_instant_pot_adds_pressure_and_release_passive():
    r = R("i", Step("beans", "beans", 30, 5, (), {"instant_pot": 1}, "", "natural"))
    e = by_id(schedule.schedule([r]))["i:beans"]
    assert e.hands_on == 5 and e.passive == 25 + schedule.PRESSURE_UP + 15
    assert e.equipment == {"instant_pot": 1}


def test_instant_pot_quick_release_adds_two_minutes():
    r = R("i", Step("beans", "beans", 30, 5, (), {"instant_pot": 1}, "", "quick"))
    e = by_id(schedule.schedule([r]))["i:beans"]
    assert e.passive == 25 + schedule.PRESSURE_UP + 2


def test_instant_pot_saute_without_release_adds_nothing():
    r = R("i", Step("sear", "sear", 12, 12, (), {"instant_pot": 1}))
    e = by_id(schedule.schedule([r]))["i:sear"]
    assert e.end - e.start == 12 and e.passive == 0


def test_release_key_validated():
    from mealprep import recipe as recipe_mod
    base = {"name": "x", "servings_basis": 2, "components": {"protein": [{"food": "a", "qty": 100, "per_100g": {"kcal": 1}}]}}
    ok = dict(base, steps=[{"id": "p", "do": "Pressure cook {a}", "minutes": 55, "hands_on": 5,
                            "uses": {"Instant Pot": 1}, "release": "natural"}])
    assert recipe_mod.parse(ok).steps[0].release == "natural"
    for bad in ({"release": "slow", "uses": {"instant_pot": 1}}, {"release": "quick", "uses": {"oven": 350}}):
        step = {"id": "p", "do": "Pressure cook {a}", "minutes": 55, "hands_on": 5, **bad}
        with pytest.raises(recipe_mod.RecipeError):
            recipe_mod.parse(dict(base, steps=[step]))


def test_carnitas_braise_minutes_are_time_at_pressure():
    import yaml
    path = Path(__file__).resolve().parents[1] / "recipes" / "pork-carnitas-slaw-bowls.yaml"
    steps = {s["id"]: s for s in yaml.safe_load(path.read_text())["steps"]}
    assert steps["braise"]["minutes"] == 55 and steps["braise"]["release"] == "natural"
    assert "release" not in steps["sear"]          # saute, not pressure
