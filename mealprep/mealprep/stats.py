"""`mealprep stats`: cooking-habit tracking from the cook sessions in the db.

    mealprep stats [--skip-week [DATE]]     full view; --skip-week marks the week of DATE (default: this
                                            week) as a vacation that keeps the streak alive

From Python:
    summary(week=None, today=None) -> dict   streak, meals, saved, minutes, technique, and `text`:
                                             2-4 short lines for the weekly notification
    nudge_needed(today=None) -> str|None     reminder text if this week's cart was ordered/received but
                                             no cook session is recorded and it is Sunday evening or later
    skip_week(date=None) / skipped_weeks()   the configured vacation weeks (<home>/stats.json)

Weeks are ISO weeks (Monday start); any date in the week names it. A cook session counts for the week
of its `week` (the cook date). The streak is consecutive weeks with a session ending at the current week,
or the previous one while the current week is still open; skipped weeks bridge a gap without counting.
Servings of a session come from that week's saved plan (else the config's servings_per_week); money
saved is servings x config `tempo_price_per_serving` (default 12) minus the plan's recorded cost.
Nothing here installs a cron; the weekly agent calls summary()/nudge_needed().
"""
from __future__ import annotations

import datetime as dt
import json

from . import config, db, paths

EVENING_HOUR = 17          # "Sunday evening" for the nudge


def _date(x) -> dt.date:
    if x is None:
        return dt.date.today()
    if isinstance(x, dt.datetime):
        return x.date()
    return x if isinstance(x, dt.date) else dt.date.fromisoformat(str(x)[:10])


def monday(x) -> dt.date:
    d = _date(x)
    return d - dt.timedelta(days=d.weekday())


# ---- skip weeks
def _state_path():
    return paths.home() / "stats.json"


def skipped_weeks() -> set[dt.date]:
    p = _state_path()
    try:
        data = json.loads(p.read_text()) if p.exists() else {}
    except json.JSONDecodeError:
        data = {}
    return {monday(w) for w in data.get("skip_weeks", [])}


def skip_week(date=None) -> dt.date:
    """Mark the week containing `date` (default today) as skipped; returns its Monday."""
    m = monday(date)
    weeks = sorted(skipped_weeks() | {m})
    paths.ensure(_state_path()).write_text(json.dumps({"skip_weeks": [w.isoformat() for w in weeks]}, indent=1))
    return m


# ---- numbers
def streak(cooked: set, skipped: set, today) -> int:
    """Consecutive cooked weeks up to now; skipped weeks are bridged, not counted."""
    cur = monday(today)
    if cur not in cooked and cur not in skipped:
        cur -= dt.timedelta(days=7)           # this week is still open
    n = 0
    while cur in cooked or cur in skipped:
        n += cur in cooked
        cur -= dt.timedelta(days=7)
    return n


def _servings(week, cfg) -> int:
    p = db.latest_plan(week)
    if p and p.get("servings"):
        return int(p["servings"])
    return sum(e.servings_per_week for e in cfg.eaters)


def _new_technique(week: str, recipe_names=None):
    """The new/rare technique (skills.banner_ids) in the given recipes, else in this week's saved plan."""
    from . import skills
    try:
        if recipe_names is None:
            p = db.latest_plan(week)
            if not p:
                return None
            recipe_names = p["recipes"]
        from . import recipe as recipe_mod
        rs = [recipe_mod.load(n) for n in recipe_names]
        st = skills.load()
        ids = skills.banner_ids(rs, st, week)
        return st.lib[ids[0]].name if ids else None
    except Exception:
        return None


def summary(week=None, today=None, recipes=None) -> dict:
    """`week`: the cook date to report the technique for (default: this week's saved plan, else next Sunday).
    `recipes`: recipe names to report the technique for (an unsaved dry-run plan); default: the saved plan's."""
    from . import history
    today = _date(today)
    cfg = config.load_config()
    sessions = db.cook_sessions()
    cooked_weeks = {monday(s["week"]) for s in sessions}
    skipped = skipped_weeks()
    by_week: dict = {}
    for s in sessions:
        by_week.setdefault(s["week"], s)
    meals = spent = unpriced = 0
    for w in by_week:
        n = _servings(w, cfg)
        meals += n
        p = db.latest_plan(w)
        if p and p.get("cost") is not None:
            spent += p["cost"]
        else:
            unpriced += 1
    minutes = sum(s["actual_minutes"] or 0 for s in sessions)
    saved = meals * cfg.tempo_price_per_serving - spent
    this_week = _date(week) if week else None
    if this_week is None:
        plans_this = [w for w in db.planned_by_week() if monday(w) == monday(today)]
        this_week = _date(max(plans_this)) if plans_this else history.next_cook_day(today)
    tech = _new_technique(this_week.isoformat(), recipes)
    d = {
        "streak": streak(cooked_weeks, skipped, today),
        "weeks_cooked": len(cooked_weeks),
        "skipped_weeks": sorted(w.isoformat() for w in skipped),
        "meals": meals,
        "spent": round(spent, 2),
        "saved": round(saved, 2),
        "unpriced_weeks": unpriced,
        "tempo_price": cfg.tempo_price_per_serving,
        "minutes": round(minutes, 1),
        "week": this_week.isoformat(),
        "technique": tech,
    }
    lines = []
    s = d["streak"]
    if s:
        lines.append(f"Cooking streak: {s} week{'s' * (s != 1)}"
                     + ("" if monday(today) in cooked_weeks else " (keep it going this week)"))
    else:
        lines.append("No cooking streak yet: this week starts one.")
    lines.append(f"{meals} meals prepped so far, about ${saved:,.0f} saved vs Tempo.")
    lines.append(f"New technique this week: {tech}." if tech else "No new technique this week; a comfortable repeat.")
    d["text"] = "\n".join(lines)
    return d


def nudge_needed(today=None) -> str | None:
    """Reminder text when this ISO week's cart was ordered or received but no cook session is recorded and
    it is Sunday evening (>= 17:00). `today`: a datetime (its hour counts) or a date (taken as evening)."""
    now = today if isinstance(today, dt.datetime) else None
    t = _date(today)
    if t.weekday() != 6 or (now and now.hour < EVENING_HOUR):
        return None
    m = monday(t)
    if m in skipped_weeks() or any(monday(s["week"]) == m for s in db.cook_sessions()):
        return None
    weeks = {t.isoformat()} | {w for w in db.planned_by_week() if monday(w) == m}
    if not any(db.cart_record(w) or db.cart_changes(w) or _received(w) for w in weeks):
        return None
    return "Your groceries are in but nothing is marked cooked yet. Cook tonight, then run `mealprep cooked`."


def _received(week) -> bool:
    p = paths.home() / "inventory_state.json"
    try:
        wk = json.loads(p.read_text()).get(week, {}) if p.exists() else {}
    except json.JSONDecodeError:
        return False
    return bool(wk.get("orders") or wk.get("received"))


# ---- cli
def format_stats(d: dict) -> str:
    L = [d["text"], ""]
    L.append(f"weeks cooked: {d['weeks_cooked']}   current streak: {d['streak']}")
    if d["skipped_weeks"]:
        L.append("skipped weeks: " + ", ".join(d["skipped_weeks"]))
    L.append(f"servings prepped: {d['meals']}   Tempo at ${d['tempo_price']:g}: ${d['meals'] * d['tempo_price']:,.0f}"
             f"   groceries: ${d['spent']:,.0f}   saved: ${d['saved']:,.0f}")
    if d["unpriced_weeks"]:
        L.append(f"({d['unpriced_weeks']} cooked week(s) have no recorded plan cost; counted as free)")
    h = d["minutes"] / 60
    L.append(f"time cooking: {h:.1f} h" + (f" ({d['minutes'] / max(d['weeks_cooked'], 1):.0f} min/week)" if d["minutes"] else ""))
    return "\n".join(L)


def _cmd(args):
    if args.skip_week is not None:
        m = skip_week(args.skip_week or None)
        print(f"week of {m} skipped: it keeps the streak alive without counting.")
    print(format_stats(summary()))
    return 0


def register(sub):
    p = sub.add_parser("stats", help="cooking streak, meals prepped, money saved vs Tempo, time spent")
    p.add_argument("--skip-week", nargs="?", const="", metavar="DATE",
                   help="mark the week of DATE (default: this week) as a vacation; the streak survives it")
    p.set_defaults(func=_cmd)
