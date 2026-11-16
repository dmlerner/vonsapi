"""weekly.py: the full pipeline with a fake Vons, canned plan and fake mailer. Never touches the live cart."""
import dataclasses
import subprocess
from types import SimpleNamespace

import pytest

from mealprep import check as check_mod, config as config_mod, db, notify, paths, plan as plan_mod
from mealprep import recipe as recipe_mod, shop, weekly
from test_shop import CHEESE, FakeVons, cheese_item, cheese_search, pinned_foods  # noqa: F401
from test_site import make_plan as site_plan


def args(**kw):
    d = dict(dry_run=False, random=False, seed=None, week=None, checkout=None, send_test=False,
             no_email=False, nudge=False)
    return SimpleNamespace(**{**d, **kw})


@pytest.fixture
def world(pinned_foods, monkeypatch):
    weekly.weekly_yaml().write_text("to: a@b.c\n")
    plan, recs = site_plan()
    full = {"kcal": 600, "protein_g": 50, "net_carbs_g": 30, "fiber_g": 9, "sat_fat_g": 5, "veg_g": 200}
    prs = tuple(dataclasses.replace(r, people=tuple(dataclasses.replace(p, serving=full) for p in r.people))
                for r in plan.recipes)
    plan = dataclasses.replace(plan, shopping=(cheese_item(2),), recipes=prs)
    monkeypatch.setattr(config_mod, "load_config", lambda: SimpleNamespace(recipes=1))
    monkeypatch.setattr(recipe_mod, "load_all", lambda **kw: recs)
    monkeypatch.setattr(recipe_mod, "load", lambda name: next(r for r in recs if r.name == name))
    sent, out, co = [], [], []
    vons = FakeVons()
    deps = weekly.Deps(open_vons=lambda: vons, search=cheese_search, build_plan=lambda *a, **k: plan,
                       send=lambda s, b, to: (sent.append((s, b, to)) or (True, "")), out=out.append,
                       checkout_run=lambda mode, o: co.append(mode) or o("review: slot Mon 9am"), pause=0)
    return SimpleNamespace(plan=plan, sent=sent, out=out, co=co, vons=vons, deps=deps)


def test_full_run_fills_cart_checks_writes_site_and_emails(world, monkeypatch):
    monkeypatch.setattr(check_mod, "run", lambda plan, v, cfg, ai, log: (log("  [PASS] x: ok"), 0)[1])
    assert weekly.run(args(), world.deps) == 0
    assert world.vons.qty(CHEESE) == 3
    assert (paths.site_dir() / "index.html").exists()
    assert plan_mod.load_plan(world.plan.week).week == world.plan.week
    (subject, body, to), = world.sent
    assert subject.startswith("Meal prep: bowls + roast, $16, check OK")
    assert "place the order" in body and "Open the Vons app" in body and "[PASS]" in body
    assert world.co == []                       # checkout off by default


def test_dry_run_touches_nothing(world):
    assert weekly.run(args(dry_run=True), world.deps) == 0
    assert world.vons.calls == [] and db.cart_record(world.plan.week) is None
    assert not paths.plan_json(world.plan.week).exists()
    assert (paths.site_dir() / "dry-run.html").exists() and not (paths.site_dir() / "index.html").exists()
    assert world.sent == [] and "email (not sent)" in "\n".join(world.out)
    assert world.co == []


def test_send_test_marks_subject(world):
    weekly.run(args(dry_run=True, send_test=True), world.deps)
    assert world.sent[0][0].startswith("[TEST] Meal prep:")


def test_check_failure_stops_and_emails(world, monkeypatch):
    monkeypatch.setattr(check_mod, "run", lambda plan, v, cfg, ai, log: (log("  [FAIL] total: x"), 1)[1])
    assert weekly.run(args(checkout="review"), world.deps) == 1
    assert world.co == [] and not (paths.site_dir() / "index.html").exists()
    s, b, _ = world.sent[0]
    assert s == "Meal prep FAILED at check" and "cart --undo" in b and "Nothing was ordered" in b


def test_expired_login_is_one_actionable_line(world):
    class NotSignedIn(Exception):
        pass
    def boom():
        raise NotSignedIn("could not get a signed-in Vons session")
    world.deps.open_vons = boom
    assert weekly.run(args(), world.deps) == 1
    assert "vons login" in world.sent[0][1] and world.sent[0][0] == "Meal prep FAILED at cart"


def test_infeasible_plan_is_emailed(world):
    def boom(*a, **k):
        raise plan_mod.PlanError("no feasible recipe combination")
    world.deps.build_plan = boom
    assert weekly.run(args(), world.deps) == 1
    assert world.sent[0][0] == "Meal prep FAILED at plan" and world.vons.calls == []


def test_checkout_review_from_config(world, monkeypatch):
    monkeypatch.setattr(check_mod, "run", lambda plan, v, cfg, ai, log: 0)
    weekly.weekly_yaml().write_text("to: a@b.c\ncheckout: review\n")
    assert weekly.run(args(), world.deps) == 0
    assert world.co == ["review"] and "review: slot" in world.sent[0][1]


def test_place_needs_config_and_never_in_dry_run(world, monkeypatch):
    monkeypatch.setattr(check_mod, "run", lambda plan, v, cfg, ai, log: 0)
    with pytest.raises(weekly.WeeklyError, match="weekly.yaml"):
        weekly.run(args(checkout="place"), world.deps)
    weekly.weekly_yaml().write_text("to: a@b.c\ncheckout: place\n")
    weekly.run(args(dry_run=True), world.deps)
    assert world.co == []
    weekly.run(args(), world.deps)
    assert world.co == ["place"] and "Nothing for the order" in world.sent[-1][1]


def test_place_failure_stops(world, monkeypatch):
    monkeypatch.setattr(check_mod, "run", lambda plan, v, cfg, ai, log: 0)
    weekly.weekly_yaml().write_text("to: a@b.c\ncheckout: place\n")
    def boom(mode, o):
        raise RuntimeError("tip missing")
    world.deps.checkout_run = boom
    assert weekly.run(args(), world.deps) == 1
    assert world.sent[0][0] == "Meal prep FAILED at checkout", world.sent[0][1]


def test_bad_checkout_setting_rejected(world):
    weekly.weekly_yaml().write_text("to: a@b.c\ncheckout: yes\n")
    with pytest.raises(weekly.WeeklyError):
        weekly.load_settings()


def test_nudge_sent_only_when_needed(world, monkeypatch):
    from mealprep import stats
    monkeypatch.setattr(stats, "nudge_needed", lambda today=None: None)
    assert weekly.nudge(args(nudge=True), world.deps) == 0 and world.sent == []
    monkeypatch.setattr(stats, "nudge_needed", lambda today=None: "Cart arrived, nothing cooked yet.")
    weekly.nudge(args(nudge=True), world.deps)
    assert world.sent[0][0] == "Meal prep reminder" and "nothing cooked" in world.sent[0][1]


def test_notify_send_uses_gmail_wrapper_and_never_raises(tmp_path):
    calls = []
    def ok(cmd, **k):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "sent", "")
    assert notify.send("S", "body", "a@b.c", mail_command="gmail", runner=ok)[0]
    assert calls[0][1:6] == ["send", "--to", "a@b.c", "--subject", "S"]
    def bad(cmd, **k):
        raise OSError("no gmail")
    sent, why = notify.send("S", "b", "a@b.c", mail_command="gmail", runner=bad)
    assert not sent and "no gmail" in why


def test_yaml_bare_off_is_off():
    weekly.weekly_yaml().write_text("to: a@b.c\ncheckout: off\n")
    assert weekly.load_settings()["checkout"] == "off"
