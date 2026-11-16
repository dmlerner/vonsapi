"""~/.config/mealprep/mealprep.sqlite: run log and history (plans, carts, checks, ratings, cooking, prices).

API (all functions open their own short connection; `conn` is optional for tests/batching):

    record_run_start(command, args) -> run_id      record_run_end(run_id, exit_status, duration_s, error=None)
    record_plan(week, recipes, macros=None, cost=None, servings=None)
    record_cart_change(week, action, bpn, qty_delta=None, qty_after=None, name=None, note=None)
    cart_record(week) / set_cart_record(week, rec_or_None)   the idempotence record `mealprep cart` keeps
    record_check(week, ok, summary="", details=None)            `mealprep check`
    record_rating(week, recipe, rating, ...)                    `mealprep rate`
    record_cooked(week, recipes, started_at=None, finished_at=None, planned_minutes=None,
                  actual_minutes=None, techniques=(), notes=None) -> session_id    `received/cooked`
    record_order(order_number, week, ordered_at, source, items, matched_by)   Vons order <-> meal-prep week
    record_price(week, key, bpn, price, ...)                    price history
    Queries: recent_runs, orders, latest_meal_prep_order, plans, latest_plan, cart_changes, checks, ratings, cook_sessions,
             technique_counts, price_history, planned_by_week

Schema versions are tracked with PRAGMA user_version; add a function to MIGRATIONS to change the schema.
Migration 1 also imports the legacy history.json ("planned", "cart") and price_log.jsonl once, then
moves the old data into ~/.config/mealprep/archive/ (history.json keeps pins/skips/preferred).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import shutil
import sqlite3

from . import paths

log = logging.getLogger("mealprep.db")
_current_run: int | None = None


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _j(x):
    return None if x is None else json.dumps(x, sort_keys=True)


def _unj(s):
    return None if s is None else json.loads(s)


# ---- schema ---------------------------------------------------------------------------------

SCHEMA_1 = """
CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, command TEXT, args TEXT,
    exit_status INTEGER, duration_s REAL, error TEXT);
CREATE TABLE plans (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT NOT NULL, created_at TEXT NOT NULL,
    recipes TEXT NOT NULL, macros TEXT, cost REAL, servings INTEGER);
CREATE INDEX plans_week ON plans(week);
CREATE TABLE cart_changes (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT NOT NULL, at TEXT NOT NULL,
    action TEXT NOT NULL, bpn TEXT NOT NULL, name TEXT, qty_delta REAL, qty_after REAL, note TEXT);
CREATE INDEX cart_changes_week ON cart_changes(week);
CREATE TABLE cart_records (week TEXT PRIMARY KEY, record TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE checks (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT, at TEXT NOT NULL, ok INTEGER NOT NULL,
    summary TEXT, details TEXT);
CREATE TABLE ratings (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT NOT NULL, recipe TEXT NOT NULL,
    rated_at TEXT NOT NULL, rating INTEGER NOT NULL, taste INTEGER, effort INTEGER, would_repeat INTEGER,
    notes TEXT);
CREATE INDEX ratings_recipe ON ratings(recipe);
CREATE TABLE cook_sessions (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT NOT NULL, recorded_at TEXT NOT NULL,
    started_at TEXT, finished_at TEXT, planned_minutes REAL, actual_minutes REAL, notes TEXT);
CREATE TABLE cooked_recipes (session_id INTEGER NOT NULL REFERENCES cook_sessions(id), recipe TEXT NOT NULL);
CREATE TABLE techniques (id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES cook_sessions(id),
    technique TEXT NOT NULL, recipe TEXT, notes TEXT);
CREATE INDEX techniques_name ON techniques(technique);
CREATE TABLE prices (id INTEGER PRIMARY KEY, run_id INTEGER, week TEXT, at TEXT NOT NULL, key TEXT, bpn TEXT NOT NULL,
    name TEXT, price REAL, base_price REAL, price_per_lb REAL, on_sale INTEGER, count INTEGER, pinned INTEGER);
CREATE INDEX prices_bpn ON prices(bpn, at);
"""


def _m1(c: sqlite3.Connection):
    c.executescript(SCHEMA_1)
    _import_legacy(c)


SCHEMA_2 = """
CREATE TABLE orders (order_number TEXT PRIMARY KEY, week TEXT, ordered_at TEXT, source TEXT, items TEXT,
    matched_by TEXT, recorded_at TEXT NOT NULL);
CREATE INDEX orders_week ON orders(week);
"""


def _m2(c: sqlite3.Connection):
    c.executescript(SCHEMA_2)


MIGRATIONS = [_m1, _m2]          # MIGRATIONS[i] upgrades user_version i -> i+1


def connect() -> sqlite3.Connection:
    p = paths.ensure(paths.mealprep_sqlite())
    c = sqlite3.connect(p, timeout=30)
    c.row_factory = sqlite3.Row
    ver = c.execute("PRAGMA user_version").fetchone()[0]
    if ver > len(MIGRATIONS):
        c.close()
        raise RuntimeError(f"{p} has schema version {ver}, newer than this code ({len(MIGRATIONS)})")
    for i in range(ver, len(MIGRATIONS)):
        c.execute("BEGIN IMMEDIATE")
        try:
            if c.execute("PRAGMA user_version").fetchone()[0] > i:    # another process migrated first
                c.rollback()
                continue
            MIGRATIONS[i](c)
            c.execute(f"PRAGMA user_version = {i + 1}")
            c.commit()
        except BaseException:
            c.rollback()
            raise
    return c


def _q(sql, args=(), conn=None):
    c = conn or connect()
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        if conn is None:
            c.close()


def _w(sql, args=(), conn=None) -> int:
    c = conn or connect()
    try:
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid
    finally:
        if conn is None:
            c.close()


# ---- legacy import (migration 1) --------------------------------------------------------------

def _archive(p, stamp):
    dest = paths.ensure(paths.archive_dir() / f"{p.name}.{stamp}")
    shutil.move(str(p), str(dest))
    return dest


def _import_legacy(c: sqlite3.Connection):
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    hp = paths.history_json()
    if hp.exists():
        try:
            data = json.loads(hp.read_text())
        except json.JSONDecodeError:
            data = None            # leave an unreadable file alone; history.load() reports it
        if isinstance(data, dict) and ("planned" in data or "cart" in data):
            shutil.copy2(hp, paths.ensure(paths.archive_dir() / f"{hp.name}.{stamp}"))
            for week, recipes in (data.get("planned") or {}).items():
                c.execute("INSERT INTO plans(week, created_at, recipes) VALUES (?,?,?)",
                          (week, _now(), json.dumps(list(recipes))))
            for week, rec in (data.get("cart") or {}).items():
                c.execute("INSERT OR REPLACE INTO cart_records VALUES (?,?,?)",
                          (week, json.dumps(rec), rec.get("filled_at") or _now()))
                names = rec.get("names", {})
                for bpn, n in (rec.get("added") or {}).items():
                    c.execute("INSERT INTO cart_changes(week, at, action, bpn, name, qty_delta, qty_after) "
                              "VALUES (?,?,?,?,?,?,?)",
                              (week, rec.get("filled_at") or _now(), "add", bpn, names.get(bpn), n,
                               (rec.get("expected") or {}).get(bpn)))
            data.pop("planned", None)
            data.pop("cart", None)
            tmp = hp.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
            tmp.replace(hp)
    pl = paths.price_log()
    if pl.exists():
        for line in pl.read_text().splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            c.execute("INSERT INTO prices(week, at, key, bpn, name, price, base_price, price_per_lb, on_sale, "
                      "count, pinned) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (r.get("week"), r.get("at") or _now(), r.get("key"), str(r.get("bpn")), r.get("name"),
                       r.get("price"), r.get("base_price"), r.get("price_per_lb"), int(bool(r.get("on_sale"))),
                       r.get("count"), int(bool(r.get("pinned")))))
        _archive(pl, stamp)


# ---- runs -------------------------------------------------------------------------------------

def current_run() -> int | None:
    return _current_run


def record_run_start(command, args=None, conn=None) -> int:
    global _current_run
    _current_run = _w("INSERT INTO runs(started_at, command, args) VALUES (?,?,?)",
                      (_now(), command, _j(args)), conn)
    return _current_run


def record_run_end(run_id, exit_status, duration_s, error=None, conn=None):
    _w("UPDATE runs SET exit_status=?, duration_s=?, error=? WHERE id=?",
       (exit_status, round(duration_s, 3), error, run_id), conn)


def recent_runs(limit=20, conn=None):
    rows = _q("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,), conn)
    for r in rows:
        r["args"] = _unj(r["args"])
    return rows


# ---- records ----------------------------------------------------------------------------------

def record_plan(week, recipes, macros=None, cost=None, servings=None, conn=None) -> int:
    return _w("INSERT INTO plans(run_id, week, created_at, recipes, macros, cost, servings) VALUES (?,?,?,?,?,?,?)",
              (_current_run, week, _now(), json.dumps(list(recipes)), _j(macros), cost, servings), conn)


def record_cart_change(week, action, bpn, qty_delta=None, qty_after=None, name=None, note=None, conn=None) -> int:
    return _w("INSERT INTO cart_changes(run_id, week, at, action, bpn, name, qty_delta, qty_after, note) "
              "VALUES (?,?,?,?,?,?,?,?,?)",
              (_current_run, week, _now(), action, str(bpn), name, qty_delta, qty_after, note), conn)


def cart_record(week, conn=None):
    rows = _q("SELECT record FROM cart_records WHERE week=?", (week,), conn)
    return json.loads(rows[0]["record"]) if rows else None


def set_cart_record(week, rec, conn=None):
    if rec is None:
        _w("DELETE FROM cart_records WHERE week=?", (week,), conn)
    else:
        _w("INSERT OR REPLACE INTO cart_records VALUES (?,?,?)", (week, json.dumps(rec), _now()), conn)


def record_check(week, ok, summary="", details=None, conn=None) -> int:
    return _w("INSERT INTO checks(run_id, week, at, ok, summary, details) VALUES (?,?,?,?,?,?)",
              (_current_run, week, _now(), int(bool(ok)), summary, _j(details)), conn)


def record_rating(week, recipe, rating, taste=None, effort=None, would_repeat=None, notes=None, conn=None) -> int:
    return _w("INSERT INTO ratings(run_id, week, recipe, rated_at, rating, taste, effort, would_repeat, notes) "
              "VALUES (?,?,?,?,?,?,?,?,?)",
              (_current_run, week, recipe, _now(), rating, taste, effort,
               None if would_repeat is None else int(bool(would_repeat)), notes), conn)


def record_cooked(week, recipes, started_at=None, finished_at=None, planned_minutes=None, actual_minutes=None,
                  techniques=(), notes=None, conn=None) -> int:
    """One cook-day session. `techniques`: names, or (technique, recipe) pairs. If actual_minutes is
    omitted but started_at and finished_at (ISO) are given, it is computed."""
    if actual_minutes is None and started_at and finished_at:
        actual_minutes = (dt.datetime.fromisoformat(finished_at) - dt.datetime.fromisoformat(started_at)
                          ).total_seconds() / 60
    c = conn or connect()
    try:
        sid = c.execute("INSERT INTO cook_sessions(run_id, week, recorded_at, started_at, finished_at, "
                        "planned_minutes, actual_minutes, notes) VALUES (?,?,?,?,?,?,?,?)",
                        (_current_run, week, _now(), started_at, finished_at, planned_minutes, actual_minutes,
                         notes)).lastrowid
        c.executemany("INSERT INTO cooked_recipes VALUES (?,?)", [(sid, r) for r in recipes])
        for t in techniques:
            tech, rec = (t, None) if isinstance(t, str) else t
            c.execute("INSERT INTO techniques(session_id, technique, recipe) VALUES (?,?,?)", (sid, tech, rec))
        c.commit()
        return sid
    finally:
        if conn is None:
            c.close()


def record_price(week, key, bpn, price, name=None, base_price=None, price_per_lb=None, on_sale=False, count=None,
                 pinned=False, at=None, conn=None) -> int:
    return _w("INSERT INTO prices(run_id, week, at, key, bpn, name, price, base_price, price_per_lb, on_sale, "
              "count, pinned) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
              (_current_run, week, at or _now(), key, str(bpn), name, price, base_price, price_per_lb,
               int(bool(on_sale)), count, int(bool(pinned))), conn)


def record_order(order_number, week, ordered_at=None, source=None, items=None, matched_by=None, conn=None):
    """Upsert a Vons order and the meal-prep week it belongs to (week None: not a meal-prep order)."""
    _w("INSERT OR REPLACE INTO orders(order_number, week, ordered_at, source, items, matched_by, recorded_at) "
       "VALUES (?,?,?,?,?,?,?)",
       (str(order_number), week, ordered_at, source, _j(items), matched_by, _now()), conn)


# ---- queries ----------------------------------------------------------------------------------

def plans(week=None, conn=None):
    rows = _q("SELECT * FROM plans" + (" WHERE week=?" if week else "") + " ORDER BY id",
              (week,) if week else (), conn)
    for r in rows:
        r["recipes"], r["macros"] = json.loads(r["recipes"]), _unj(r["macros"])
    return rows


def latest_plan(week, conn=None):
    p = plans(week, conn)
    return p[-1] if p else None


def planned_by_week(conn=None) -> dict[str, list[str]]:
    return {p["week"]: p["recipes"] for p in plans(conn=conn)}     # later plans of a week win


def cart_changes(week=None, conn=None):
    return _q("SELECT * FROM cart_changes" + (" WHERE week=?" if week else "") + " ORDER BY id",
              (week,) if week else (), conn)


def orders(week=None, conn=None):
    """Recorded Vons orders, newest first (by ordered_at); `week`: only that meal-prep week's."""
    rows = _q("SELECT * FROM orders" + (" WHERE week=?" if week else "") + " ORDER BY ordered_at DESC, order_number DESC",
              (week,) if week else (), conn)
    for r in rows:
        r["items"] = _unj(r["items"]) or []
    return rows


def latest_meal_prep_order(conn=None):
    """The newest order linked to a week (row incl. "week"), or None."""
    rows = [o for o in orders(conn=conn) if o["week"]]
    return rows[0] if rows else None


def checks(week=None, limit=20, conn=None):
    rows = _q("SELECT * FROM checks" + (" WHERE week=?" if week else "") + " ORDER BY id DESC LIMIT ?",
              (week, limit) if week else (limit,), conn)
    for r in rows:
        r["ok"], r["details"] = bool(r["ok"]), _unj(r["details"])
    return rows


def ratings(recipe=None, conn=None):
    return _q("SELECT * FROM ratings" + (" WHERE recipe=?" if recipe else "") + " ORDER BY id",
              (recipe,) if recipe else (), conn)


def cook_sessions(week=None, conn=None):
    c = conn or connect()
    try:
        out = _q("SELECT * FROM cook_sessions" + (" WHERE week=?" if week else "") + " ORDER BY id",
                 (week,) if week else (), c)
        for s in out:
            s["recipes"] = [r["recipe"] for r in _q(
                "SELECT recipe FROM cooked_recipes WHERE session_id=?", (s["id"],), c)]
            s["techniques"] = [r["technique"] for r in _q(
                "SELECT technique FROM techniques WHERE session_id=? ORDER BY id", (s["id"],), c)]
        return out
    finally:
        if conn is None:
            c.close()


def technique_counts(conn=None) -> dict[str, int]:
    rows = _q("SELECT technique, COUNT(*) n FROM techniques GROUP BY technique ORDER BY n DESC, technique", (), conn)
    return {r["technique"]: r["n"] for r in rows}


def price_history(bpn=None, key=None, conn=None):
    where, args = [], []
    for col, v in (("bpn", bpn and str(bpn)), ("key", key)):
        if v:
            where.append(f"{col}=?")
            args.append(v)
    return _q("SELECT * FROM prices" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY at, id",
              args, conn)


# ---- `mealprep log` ---------------------------------------------------------------------------

def _cmd_log(args):
    rows = recent_runs(args.n)
    if not rows:
        print("no runs recorded yet")
        return 0
    for r in reversed(rows):
        st = "running/crashed" if r["exit_status"] is None else f"exit {r['exit_status']}"
        dur = "" if r["duration_s"] is None else f" {r['duration_s']:.1f}s"
        line = f"#{r['id']} {r['started_at']}  mealprep {r['command'] or ''} {' '.join(map(str, r['args'] or []))}  [{st}{dur}]"
        print(line)
        if r["error"]:
            print(f"    {r['error']}")
    print(f"(log files: {paths.logs_dir()})")
    return 0


def register(sub):
    p = sub.add_parser("log", help="show recent mealprep runs (command, args, exit status, duration)")
    p.add_argument("-n", type=int, default=20, help="how many runs (default 20)")
    p.set_defaults(func=_cmd_log)
