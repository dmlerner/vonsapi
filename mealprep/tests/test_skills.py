"""skills.py: practiced counts, new/rare/locked classification, score terms, `mealprep skills`."""
import argparse
import random

from mealprep import db, history, pick, plan, skills
from test_plan import cfg, foods_map, make_recipe, staples  # noqa: F401  (staples: autouse fixture)

WEEK = "2026-11-01"


def sess(week, *techs, id=0):
    return {"id": id, "week": week, "techniques": list(techs), "recipes": []}


def rec(name, techs):
    r = make_recipe(name)
    object.__setattr__(r, "techniques", tuple(techs))
    return r


def test_counts_last_and_status():
    st = skills.load([sess("2026-10-04", "sear", "dry-the-surface"), sess("2026-10-11", "sear")])
    assert st.count("sear") == 2 and st.last["sear"] == "2026-10-11"
    assert st.status("sear", WEEK) == "rare" and st.status("braise", WEEK) == "new"
    assert st.status("knife-grip", WEEK) == "new" and st.status("dry-the-surface", WEEK) == "ok"
    st = skills.load([sess(f"2026-10-{d:02d}", "sear") for d in (4, 11, 18)])
    assert st.status("sear", WEEK) == "ok"
    assert st.status("sear", "2027-02-01") == "rare"          # not cooked for more than 10 weeks


def test_stretch_locked_and_level_jump():
    st = skills.load([])
    # level 2 sear needs dry-the-surface: ok because the recipe exercises that level 1 prerequisite
    assert st.classify(["sear", "dry-the-surface"], WEEK) == (["sear"], [])
    assert st.classify(["sear"], WEEK)[1] == ["sear"]            # prerequisite unpracticed and absent
    # sous-vide needs sear, a level 2 prerequisite that does not count just for being in the recipe
    assert st.classify(["sous-vide", "sear", "dry-the-surface"], WEEK) == (["sear"], ["sous-vide"])
    st = skills.load([sess("2026-10-04", "sear", "dry-the-surface", "marinate")])
    assert st.classify(["sous-vide"], WEEK) == (["sous-vide"], [])    # level 3 allowed once level 2 is practiced


def test_terms_cadence_and_overload():
    one = rec("one", ["grill", "marinate"])
    two = rec("two", ["grill", "marinate", "broil-char"])
    st = skills.load([])
    assert skills.new_skill(one, st, WEEK) == 1.5                             # never stretched: overdue
    assert skills.new_skill(two, st, WEEK) == 0.0 and skills.overload(two, st, WEEK) == -1.0
    assert skills.new_skill(rec("x", ["knife-dice", "knife-grip"]), st, WEEK) == 0.0   # level 1: never scored
    st = skills.load([sess("2026-10-18", "sear", "dry-the-surface")])         # a stretch 2 weeks ago
    assert skills.new_skill(one, st, WEEK) == 1.0
    st = skills.load([sess("2026-10-30", "sear", "dry-the-surface")])         # a stretch 2 days ago
    assert skills.new_skill(one, st, WEEK) == 0.0 and skills.overload(one, st, WEEK) == -0.5
    assert skills.jump(rec("j", ["braise"]), skills.load([]), WEEK) == -1.0   # braise needs sear first


def test_pair_overload():
    st = skills.load([])
    a, b = rec("a", ["sear", "dry-the-surface"]), rec("b", ["grill", "marinate"])
    assert skills.pair_overload(a, rec("c", ["knife-dice"]), st, WEEK) == 0.0
    assert skills.pair_overload(a, b, st, WEEK) == -1.0


def test_plan_terms_in_pick_breakdown_and_preference():
    for wk in ("2026-09-06", "2026-09-13", "2026-09-20", "2026-10-11"):
        db.record_cooked(wk, [], techniques=["marinate", "dry-the-surface"])
    ps = [rec("stretch", ["sear", "dry-the-surface"]), rec("plain", ["knife-grip"]), rec("jump", ["sous-vide"])]
    p = pick.pick(cfg(), ps, WEEK, foods=foods_map(), rng=None, candidates=3)
    assert p[0].names == ("stretch",) and p[-1].names == ("jump",)
    assert p[0].breakdown["new_skill"] > 0 and p[-1].breakdown["skill_jump"] < 0
    assert "skill_pair" in plan.PAIR_TERMS[-1].name


def test_suggest_and_format():
    st = skills.load([sess("2026-10-04", "dry-the-surface")])
    rs = [rec("r", ["sear", "dry-the-surface"])]
    sug = dict(skills.suggest(st, WEEK, rs, limit=20))
    assert sug["sear"] == ["r"] and "grill" in sug and "braise" not in sug and "sous-vide" not in sug
    out = skills.format_skills(st, WEEK, rs)
    assert "dry-the-surface" in out and "suggested next" in out and "sear (level 2): r" in out


def test_mark_cli_records_and_reports(capsys):
    args = argparse.Namespace(mark=["sear", "braise"], week="2026-10-04")
    assert skills._cmd(args) == 0
    assert db.technique_counts()["sear"] == 1 and "recorded 2026-10-04" in capsys.readouterr().out
    assert skills._cmd(argparse.Namespace(mark=["nonsense"], week=None)) == 1
