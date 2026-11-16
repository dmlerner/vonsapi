"""stats.py: streak (with skip weeks), meals, savings, summary text, Sunday nudge."""
import datetime as dt

from mealprep import cli, config, db, paths, stats

D = dt.date


def cook(week, cost=60.0, servings=4, minutes=90):
    db.record_plan(week, ["chili"], cost=cost, servings=servings)
    db.record_cooked(week, ["chili"], actual_minutes=minutes)


def test_streak_counts_consecutive_weeks_and_open_week():
    cooked = {D(2026, 10, 12), D(2026, 10, 19), D(2026, 10, 26)}
    assert stats.streak(cooked, set(), D(2026, 10, 29)) == 3          # this week cooked
    assert stats.streak(cooked - {D(2026, 10, 26)}, set(), D(2026, 10, 29)) == 2   # open week not a break
    assert stats.streak(cooked, set(), D(2026, 11, 12)) == 0          # two missed weeks


def test_skip_week_bridges_without_counting():
    cooked = {D(2026, 10, 5), D(2026, 10, 26)}
    assert stats.streak(cooked, set(), D(2026, 10, 29)) == 1
    assert stats.streak(cooked, {D(2026, 10, 12), D(2026, 10, 19)}, D(2026, 10, 29)) == 2


def test_skip_week_persists():
    m = stats.skip_week("2026-10-14")
    assert m == D(2026, 10, 12) and stats.skipped_weeks() == {m}
    stats.skip_week("2026-10-15")                                      # same week: no duplicate
    assert len(stats.skipped_weeks()) == 1


def test_summary_numbers_and_text():
    cook("2026-10-18", cost=50)
    cook("2026-10-25", cost=70, servings=4)
    d = stats.summary(today="2026-10-29")
    assert d["streak"] == 2 and d["meals"] == 8 and d["minutes"] == 180
    assert d["saved"] == 8 * 12 - 120 and d["spent"] == 120
    lines = d["text"].splitlines()
    assert 2 <= len(lines) <= 4
    assert "2 weeks" in lines[0] and "8 meals" in lines[1] and "$" in lines[1]


def test_tempo_price_configurable():
    paths.config_yaml().write_text("tempo_price_per_serving: 15\neaters:\n  - name: D\n")
    assert config.load_config().tempo_price_per_serving == 15
    cook("2026-10-25", cost=0)
    assert stats.summary(today="2026-10-29")["saved"] == 60


def test_tempo_price_default_is_12():
    assert config.load_config().tempo_price_per_serving == 12


def test_summary_empty():
    d = stats.summary(today="2026-10-29")
    assert d["streak"] == 0 and d["meals"] == 0 and "No cooking streak" in d["text"]


def test_nudge_only_sunday_evening_when_ordered_and_not_cooked():
    sun = D(2026, 11, 1)
    assert stats.nudge_needed(sun) is None                             # nothing ordered
    db.record_cart_change("2026-11-01", "add", "123")
    assert stats.nudge_needed(dt.datetime(2026, 11, 1, 18, 0))
    assert stats.nudge_needed(dt.datetime(2026, 11, 1, 9, 0)) is None  # morning
    assert stats.nudge_needed(dt.datetime(2026, 10, 31, 18, 0)) is None  # not Sunday
    cook("2026-11-01")
    assert stats.nudge_needed(dt.datetime(2026, 11, 1, 18, 0)) is None


def test_nudge_from_received_state_and_skip():
    (paths.home() / "inventory_state.json").write_text('{"2026-11-01": {"orders": ["9"], "received": {}}}')
    assert stats.nudge_needed(D(2026, 11, 1))
    stats.skip_week("2026-11-01")
    assert stats.nudge_needed(D(2026, 11, 1)) is None


def test_cli_stats_and_skip(capsys):
    assert cli.main(["stats", "--skip-week", "2026-10-14"]) in (0, None)
    out = capsys.readouterr().out
    assert "skipped" in out and "streak" in out.lower()


def test_technique_line_uses_unsaved_plan_recipes(monkeypatch):
    from mealprep import recipe as recipe_mod, skills
    monkeypatch.setattr(recipe_mod, "load", lambda n: n)
    seen = []
    monkeypatch.setattr(skills, "banner_ids", lambda rs, st, week: (seen.append(rs), ["sear"])[1])
    d = stats.summary(week="2026-11-01", today="2026-10-29", recipes=["Chicken tikka"])
    assert seen == [["Chicken tikka"]] and d["technique"] and "New technique this week" in d["text"]
    assert "No new technique" in stats.summary(week="2026-11-01", today="2026-10-29")["text"]   # nothing saved/passed
