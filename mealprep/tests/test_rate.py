"""rate.py: record/merge ratings, paste code, the plan score term and exclusion, 'last time' notes, phone form."""
import dataclasses
import re
import shutil
import subprocess

import pytest

from mealprep import db, history, plan, rate, site
from test_plan import cfg, make_recipe, foods_map, staples  # noqa: F401
from test_site import make_plan


def test_two_ratings_of_one_week_merge():
    assert rate.rate_recipe("a", "2026-11-01", difficulty=2, notes="too salty")
    assert rate.rate_recipe("a", "2026-11-01", taste=4, repeat="y", held_up="n", notes="thighs dry")
    r = rate.merged()[("2026-11-01", "a")]
    assert (r.taste, r.difficulty, r.repeat, r.held_up) == (4, 2, True, False)
    assert r.notes == ["too salty", "thighs dry"]
    assert rate.rate_recipe("a", "2026-11-01", taste=2)        # a later value wins
    assert rate.merged()[("2026-11-01", "a")].taste == 2


def test_empty_rating_writes_nothing_and_bad_values_raise():
    assert not rate.rate_recipe("a", "2026-11-01")
    assert db.ratings() == []
    with pytest.raises(rate.RateError):
        rate.rate_recipe("a", "2026-11-01", taste=9)
    with pytest.raises(rate.RateError):
        rate.rate_recipe("a", "2026-11-01", repeat="maybe")


def test_paste_code_roundtrip_and_errors():
    code = rate.encode("2026-11-01", [{"n": "a", "t": 5, "y": True, "d": 2, "h": True, "x": "crème fraîche, yes"}])
    assert rate.decode(code)[0] == "2026-11-01"
    assert rate.apply_code(code, log=lambda *_: None) == 0
    r = rate.merged()[("2026-11-01", "a")]
    assert (r.taste, r.repeat, r.difficulty, r.held_up, r.notes) == (5, True, 2, True, ["crème fraîche, yes"])
    for bad in ("hello", "MP1:!!!", "MP1:" + "e30"):
        with pytest.raises(rate.RateError):
            rate.decode(bad)


def test_cli_flags_and_show(capsys):
    from mealprep import cli
    rate.rate_recipe  # noqa
    import argparse
    p = argparse.ArgumentParser(); rate.register(p.add_subparsers())
    a = p.parse_args(["rate", "--paste", rate.encode("2026-11-01", [{"n": "a", "t": 3}])])
    assert a.func(a) == 0
    a = p.parse_args(["rate", "--show"])
    assert a.func(a) == 0
    assert "taste 3" in capsys.readouterr().out
    a = p.parse_args(["rate"])
    assert a.func(a) == 1


def ctx_for(week="2026-11-01"):
    return plan.ScoreContext(week=week, ratings=rate.summaries(), planned=db.planned_by_week())


def test_favourite_recurs_only_outside_recent_window():
    r = make_recipe("fav")
    rate.rate_recipe("fav", "2026-09-01", taste=5)
    assert plan._t_rating(r, ctx_for()) == 1.0
    history.record_plan("2026-10-25", ["fav"])                 # cooked last week: no bonus
    assert plan._t_rating(r, ctx_for()) == 0.0
    history.record_plan("2026-10-25", [])
    assert plan._t_rating(r, ctx_for()) == 1.0


def test_low_taste_down_weighted_even_when_recent():
    r = make_recipe("meh")
    rate.rate_recipe("meh", "2026-10-25", taste=1)
    history.record_plan("2026-10-25", ["meh"])
    assert plan._t_rating(r, ctx_for()) == -1.0
    assert plan.score_breakdown(r, ctx_for())["rating"] == -plan.W_RATING
    assert plan._t_rating(make_recipe("new"), ctx_for()) == 0.0


def sel(pins=()):
    rs = [make_recipe(n) for n in "abc"]
    return plan.prepare_selection(rs, "2026-11-01", 1, pins, foods_map())


def test_would_not_repeat_excluded_unless_pinned():
    rate.rate_recipe("a", "2026-10-01", taste=3, repeat="n")
    s = sel()
    assert [r.name for r in s.eligible] == ["b", "c"]
    assert any("would-not-repeat" in n for n in s.notes)
    assert "a" in [r.name for r in sel(pins=["a"]).eligible]
    rate.rate_recipe("a", "2026-10-08", repeat="y")            # changed their mind
    assert "a" in [r.name for r in sel().eligible]


def test_notes_surface_in_plan_output():
    p, recs = make_plan()
    full = dict.fromkeys(("kcal", "protein_g", "net_carbs_g", "fiber_g", "sat_fat_g", "veg_g"), 1.0)
    p = dataclasses.replace(p, recipes=tuple(dataclasses.replace(
        pr, people=tuple(dataclasses.replace(x, serving=full) for x in pr.people)) for pr in p.recipes))
    assert "last time" not in plan.format_plan(p)
    rate.rate_recipe("bowls", "2026-10-25", notes="too salty")
    rate.rate_recipe("bowls", "2026-10-25", held_up="n")
    out = plan.format_plan(p)
    assert "last time: too salty; did not hold up to day 4" in out
    assert out.count("last time") == 1


def test_phone_page_has_rating_form_that_builds_a_code():
    p, recs = make_plan()
    html = site.render(p, recs)
    assert "buildRating" in html and "MP1:" in html and "mealprep cooked --minutes" in html
    if shutil.which("node"):                                    # run the real JS code builder against the python decoder
        script = re.search(r"<script>\n(.*)</script>", html, re.S).group(1)
        js = script[script.index("function b64url"):script.index("function buildRating")]
        out = subprocess.run(["node", "-e", js + "; console.log('MP1:' + b64url(JSON.stringify({w: 'w', r: [{n: 'crème', t: 4}]})))"],
                             capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert rate.decode(out.stdout.strip()) == ("w", [{"n": "crème", "t": 4}])
