"""history.json: what was planned when, plus pins, skips and preferences for recipe selection.

Shared file: other commands keep their own top-level keys here, so every write is a
read-modify-write that preserves keys this module doesn't own. Keys owned here:

    planned:   {week: [recipe name, ...]}     NOT in the file any more: it lives in mealprep.sqlite
                                              (db.record_plan); load() still returns it for callers.
                                              The cart record and prices moved to sqlite too (see db.py).
    pins:      {week: [recipe name, ...]}     recipes forced into that week's plan
    skips:     [recipe name, ...]             never auto-picked
    preferred: [tag, ...]                     preferred proteins/tags (e.g. chicken), edited by hand
"""
from __future__ import annotations

import datetime as dt
import json

from . import db, paths


def load() -> dict:
    planned = db.planned_by_week()       # first: opening the db migrates any legacy history.json
    data = _load_json()
    data["planned"] = planned
    return data


def _load_json() -> dict:
    p = paths.history_json()
    try:
        data = json.loads(p.read_text()) if p.exists() else {}
    except json.JSONDecodeError as e:
        raise ValueError(f"{p} is not valid JSON ({e}); fix or move it aside") from e
    return data if isinstance(data, dict) else {}


def save(data: dict) -> None:
    p = paths.ensure(paths.history_json())
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(p)


def update(fn) -> dict:
    """Apply fn(data) -> None to the current file contents and write it back."""
    db.connect().close()                 # make sure legacy data is migrated before we rewrite the file
    data = _load_json()
    fn(data)
    data.pop("planned", None)            # owned by sqlite; use record_plan
    save(data)
    return {**data, "planned": db.planned_by_week()}


def next_cook_day(today: dt.date | None = None) -> dt.date:
    """The coming Sunday (today if it is Sunday)."""
    today = today or dt.date.today()
    return today + dt.timedelta(days=(6 - today.weekday()) % 7)


def weeks_ago(week: str, this_week: str) -> float:
    return (dt.date.fromisoformat(this_week) - dt.date.fromisoformat(week)).days / 7


def record_plan(week: str, recipe_names, **extra) -> None:
    """Save a plan in sqlite (extra: macros=, cost=, servings=, see db.record_plan)."""
    db.record_plan(week, recipe_names, **extra)


def pin(week: str, name: str) -> None:
    def f(d):
        pins = d.setdefault("pins", {}).setdefault(week, [])
        if name not in pins:
            pins.append(name)
    update(f)


def set_pins(week: str, names) -> None:
    """Replace the week's pins with `names` (empty: no pins for that week)."""
    def f(d):
        pins = d.setdefault("pins", {})
        if names:
            pins[week] = list(names)
        else:
            pins.pop(week, None)
    update(f)


def skip(name: str, on: bool = True) -> None:
    def f(d):
        s = [x for x in d.get("skips", []) if x != name]
        d["skips"] = s + ([name] if on else [])
    update(f)
