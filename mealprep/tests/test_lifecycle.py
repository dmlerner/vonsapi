"""Recipe lifecycle: trial slot in the plan, ratings graduate/retire, status file edits, `library` counts."""
import dataclasses
import datetime as dt
import random

import pytest

from mealprep import config, library, paths, plan, rate, recipe, site, weekly
from test_plan import cfg, foods_map, make_recipe, search, staples  # noqa: F401
from test_site import make_plan

YAML = "# keep me\nname: {name}\nservings_basis: 4\ncomponents:\n  protein: [{{food: beef, qty: 100, per_100g: {{kcal: 100, protein_g: 20}}}}]\n"


def write(d, name, extra=""):
    p = d / (name.lower().replace(" ", "-") + ".yaml")
    p.write_text(YAML.format(name=name) + extra)
    return p


def with_status(r, status):
    return dataclasses.replace(r, status=status)


def week_where(trial: bool, every=2):
    d = dt.date(2026, 11, 1)
    while plan.is_trial_week(d.isoformat(), every) != trial:
        d += dt.timedelta(days=7)
    return d.isoformat()


# ---- config

def test_trial_every_weeks_default_and_validation():
    base = {"eaters": [{"name": "D"}]}
    assert config.parse_config(base).trial_every_weeks == 2
    assert config.parse_config({**base, "trial_every_weeks": 0}).trial_every_weeks == 0
    for bad in (-1, 1.5, "2", True):
        with pytest.raises(config.ConfigError):
            config.parse_config({**base, "trial_every_weeks": bad})


# ---- status edits

def test_set_status_edits_line_keeps_comments(tmp_path):
    p = write(tmp_path, "Alpha", "status: candidate\n")
    assert recipe.set_status("Alpha", "library", tmp_path) == p
    assert p.read_text().startswith("# keep me\nname: Alpha") and "status: library" in p.read_text()
    assert "candidate" not in p.read_text()


def test_set_status_inserts_when_absent(tmp_path):
    p = write(tmp_path, "Beta")
    recipe.set_status("Beta", "trial", tmp_path)
    assert "name: Beta\nstatus: trial\nservings_basis" in p.read_text()


def test_retire_moves_to_archive_never_deletes(tmp_path):
    write(tmp_path, "Gamma", "status: trial\n")
    dest = recipe.set_status("Gamma", "retired", tmp_path)
    assert dest == tmp_path / "archive" / "gamma.yaml" and dest.exists()
    assert "status: retired" in dest.read_text() and not (tmp_path / "gamma.yaml").exists()
    write(tmp_path, "Gamma", "status: trial\n")        # same file name retired again: both kept
    dest2 = recipe.set_status("Gamma", "retired", tmp_path)
    assert dest2 != dest and dest.exists() and dest2.exists()


def test_set_status_unknown(tmp_path):
    with pytest.raises(FileNotFoundError):
        recipe.set_status("nope", "library", tmp_path)
    write(tmp_path, "Delta")
    with pytest.raises(recipe.RecipeError):
        recipe.set_status("Delta", "bogus", tmp_path)


# ---- rating transitions

@pytest.mark.parametrize("taste,repeat,expect", [
    (4, True, "library"), (5, True, "library"),
    (4, False, "retired"), (2, True, "retired"), (1, None, "retired"), (None, False, "retired"),
    (3, True, "trial"), (4, None, "trial"), (None, True, "trial"), (3, None, "trial"),
    (None, None, None)])
def test_lifecycle_status_table(taste, repeat, expect):
    assert rate.lifecycle_status(taste, repeat) == expect


def test_rating_graduates_candidate(tmp_path):
    p = write(tmp_path, "Alpha", "status: candidate\n")
    rate.rate_recipe("Alpha", "2026-11-01", taste=5, repeat="y")
    assert "graduated" in rate.advance("Alpha", "2026-11-01", tmp_path)
    assert "status: library" in p.read_text()


def test_rating_retires_and_archives(tmp_path):
    write(tmp_path, "Alpha", "status: trial\n")
    rate.rate_recipe("Alpha", "2026-11-01", taste=3, repeat="n")
    assert "retired" in rate.advance("Alpha", "2026-11-01", tmp_path)
    assert (tmp_path / "archive" / "alpha.yaml").exists() and not (tmp_path / "alpha.yaml").exists()


def test_middling_rating_keeps_candidate_on_trial_then_graduates(tmp_path):
    p = write(tmp_path, "Alpha", "status: candidate\n")
    rate.rate_recipe("Alpha", "2026-11-01", taste=3, repeat="y")
    assert "one more go" in rate.advance("Alpha", "2026-11-01", tmp_path)
    assert "status: trial" in p.read_text()
    rate.rate_recipe("Alpha", "2026-11-15", taste=4, repeat="y")
    rate.advance("Alpha", "2026-11-15", tmp_path)
    assert "status: library" in p.read_text()


def test_non_trial_recipes_and_partial_ratings_do_not_move(tmp_path):
    lib = write(tmp_path, "Lib")                                   # absent = library: bad rating changes nothing
    rate.rate_recipe("Lib", "2026-11-01", taste=1, repeat="n")
    assert rate.advance("Lib", "2026-11-01", tmp_path) == "" and lib.exists()
    cand = write(tmp_path, "Cand", "status: candidate\n")
    rate.rate_recipe("Cand", "2026-11-01", difficulty=2, notes="fiddly")
    assert rate.advance("Cand", "2026-11-01", tmp_path) == "" and "status: candidate" in cand.read_text()


def test_cli_rate_finds_candidates_and_applies_lifecycle(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(paths, "recipes_dir", lambda: tmp_path)
    p = write(tmp_path, "Alpha", "status: candidate\n")
    code = rate.encode("2026-11-01", [{"n": "Alpha", "t": 5, "y": True}])
    assert rate._cmd(type("A", (), {"paste": code})()) == 0
    assert "graduated" in capsys.readouterr().out and "status: library" in p.read_text()


# ---- trial slot

def test_trial_week_is_every_nth_week_and_zero_is_off():
    d = dt.date(2026, 11, 1)
    flags = [plan.is_trial_week((d + dt.timedelta(days=7 * i)).isoformat(), 2) for i in range(6)]
    assert flags.count(True) == 3 and all(flags[i] != flags[i + 1] for i in range(5))
    assert not any(plan.is_trial_week((d + dt.timedelta(days=7 * i)).isoformat(), 0) for i in range(6))
    assert all(plan.is_trial_week((d + dt.timedelta(days=7 * i)).isoformat(), 1) for i in range(3))


def test_rank_trials_prefers_trial_then_tested_then_coverage():
    lib = [make_recipe("l1", tags=["thai"]), make_recipe("l2", tags=["thai"])]
    thai = with_status(make_recipe("thai-c", tags=["thai"]), "candidate")
    greek = with_status(make_recipe("greek-c", tags=["greek"]), "candidate")
    on_trial = with_status(make_recipe("zzz-trial", tags=["thai"]), "trial")
    retired = with_status(make_recipe("old"), "retired")
    ranked = plan.rank_trials([thai, greek, on_trial, retired, lib[0]], lib)
    assert [r.name for r in ranked] == ["zzz-trial", "greek-c", "thai-c"]     # retired/library never
    tested = dataclasses.replace(thai, name="tested-c")
    object.__setattr__(tested, "source_kind", "tested")
    assert plan.rank_trials([thai, greek, tested], lib)[0].name == "tested-c"


def build(recipes, pool, week, c=None):
    return plan.build_plan(c or cfg(recipes=2), recipes, week, search_fn=search, foods=foods_map(),
                           trial_pool=pool)


def test_trial_week_plans_one_candidate_marked_new():
    lib, cand = make_recipe("lib bowl"), with_status(make_recipe("new bowl"), "candidate")
    wk = week_where(True)
    p = build([lib], [lib, cand], wk)
    assert {r.name: r.trial for r in p.recipes} == {"lib bowl": False, "new bowl": True}
    assert "new bowl  [NEW, rate it]" in plan.format_plan(p)
    # round-trips through the saved plan
    assert plan.Plan.from_dict(p.to_dict()).recipes[0].trial in (True, False)


def test_non_trial_week_and_disabled_have_no_candidate():
    lib, lib2, cand = make_recipe("lib bowl"), make_recipe("lib two"), with_status(make_recipe("new bowl"), "candidate")
    p = build([lib, lib2], [lib, lib2, cand], week_where(False))
    assert not any(r.trial for r in p.recipes)
    off = config.parse_config({"recipes": 2, "trial_every_weeks": 0, "eaters": [{"name": "Alex"}]})
    p = build([lib, lib2], [lib, lib2, cand], week_where(True), c=off)
    assert not any(r.trial for r in p.recipes)


def test_trial_never_replaces_user_pins_and_retired_never_picked():
    lib, lib2 = make_recipe("lib bowl"), make_recipe("lib two")
    retired = with_status(make_recipe("old bowl"), "retired")
    p = plan.build_plan(cfg(recipes=2), [lib, lib2], week_where(True), search_fn=search, foods=foods_map(),
                        trial_pool=[lib, lib2, retired], pins=["lib bowl", "lib two"])
    assert {r.name for r in p.recipes} == {"lib bowl", "lib two"}


def test_unmappable_trial_is_skipped_with_a_note():
    lib, lib2 = make_recipe("lib bowl"), make_recipe("lib two")
    bad = with_status(make_recipe("odd bowl", meat="unobtainium"), "candidate")
    p = build([lib, lib2], [lib, lib2, bad], week_where(True))
    assert not any(r.trial for r in p.recipes)
    assert any("trial odd bowl skipped" in n for n in p.notes)


def test_trial_that_cannot_be_planned_falls_back(monkeypatch):
    lib, lib2, cand = make_recipe("lib bowl"), make_recipe("lib two"), with_status(make_recipe("new bowl"), "candidate")
    real = plan.solve_combo

    def flaky(combo, *a, **k):
        if any(r.status == "candidate" for r in combo):
            raise plan.PlanError("no safe amounts for new bowl")
        return real(combo, *a, **k)
    monkeypatch.setattr(plan, "solve_combo", flaky)
    p = build([lib, lib2], [lib, lib2, cand], week_where(True))
    assert not any(r.trial for r in p.recipes) and any("trial slot dropped" in n for n in p.notes)


# ---- email / site

def test_email_and_site_mark_the_trial():
    p, rs = make_plan()
    p = dataclasses.replace(p, recipes=(dataclasses.replace(p.recipes[0], trial=True), p.recipes[1]))
    subject, body = weekly.build_email(p, [], True, {}, "off")
    assert "bowls (NEW)" in subject and "[NEW trial, rate it" in body
    d = site.build_data(p, rs)
    assert d["recipes"][0]["trial"] is True and "NEW, rate it" in d["banner"]
    p2, rs2 = make_plan()
    assert "NEW" not in site.build_data(p2, rs2)["banner"]


# ---- library command

def test_library_counts_by_status_and_protein(tmp_path):
    for n, st in (("A", ""), ("B", "status: library\n"), ("C", "status: candidate\n"), ("D", "status: trial\n")):
        write(tmp_path, n, st)
    write(tmp_path / "archive" if (tmp_path / "archive").mkdir() is None else tmp_path, "E", "status: retired\n")
    by = library.counts(tmp_path)
    assert [sum(by[s].values()) for s in library.ORDER] == [2, 1, 1, 1]
    out = library.format_library(tmp_path, names=True)
    assert "Recipes: 5 (2 library, 1 trial, 1 candidate, 1 retired)" in out and "  C" in out
