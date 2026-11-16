import json
import sqlite3

import pytest

from mealprep import cli, db, history, paths


def test_schema_version_and_tables():
    db.connect().close()
    c = sqlite3.connect(paths.mealprep_sqlite())
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    assert {"runs", "plans", "cart_changes", "checks", "ratings", "cook_sessions", "cooked_recipes",
            "techniques", "prices"} <= names


def test_newer_schema_refused():
    paths.ensure(paths.mealprep_sqlite())
    c = sqlite3.connect(paths.mealprep_sqlite())
    c.execute("PRAGMA user_version = 99")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError):
        db.connect()


def test_record_and_query_everything():
    db.record_plan("2026-11-01", ["a", "b"], macros={"kcal": 600}, cost=40.5, servings=8)
    assert db.latest_plan("2026-11-01")["macros"] == {"kcal": 600}
    db.record_plan("2026-11-01", ["c"])
    assert db.planned_by_week() == {"2026-11-01": ["c"]}
    db.record_cart_change("2026-11-01", "add", 123, qty_delta=2, qty_after=2, name="x")
    assert db.cart_changes("2026-11-01")[0]["bpn"] == "123"
    db.set_cart_record("w", {"added": {"1": 1}})
    assert db.cart_record("w") == {"added": {"1": 1}}
    db.set_cart_record("w", None)
    assert db.cart_record("w") is None
    db.record_check("w", False, "short 1", {"missing": ["1"]})
    assert db.checks("w")[0]["ok"] is False and db.checks()[0]["details"] == {"missing": ["1"]}
    db.record_rating("w", "a", 4, taste=5, would_repeat=True)
    assert db.ratings("a")[0]["would_repeat"] == 1
    sid = db.record_cooked("w", ["a", "b"], started_at="2026-11-01T10:00:00", finished_at="2026-11-01T12:30:00",
                           planned_minutes=120, techniques=["braise", ("sous vide", "b"), "braise"])
    s = db.cook_sessions("w")[0]
    assert s["id"] == sid and s["actual_minutes"] == 150 and s["recipes"] == ["a", "b"]
    assert db.technique_counts() == {"braise": 2, "sous vide": 1}
    db.record_price("w", "beef", 55, 7.5, on_sale=True)
    db.record_price("w", "beef", 55, 8.0)
    assert [p["price"] for p in db.price_history(bpn=55)] == [7.5, 8.0]


def test_migrates_legacy_files_and_archives_them():
    paths.history_json().write_text(json.dumps({
        "planned": {"2026-10-25": ["a"]}, "pins": {"2026-11-01": ["b"]}, "skips": ["z"],
        "cart": {"2026-10-25": {"added": {"9": 2}, "expected": {"9": 2}, "names": {"9": "nine"}, "swapped": {},
                                "filled_at": "2026-10-24T10:00:00"}}}))
    paths.price_log().write_text(json.dumps({"week": "2026-10-25", "at": "2026-10-24T10:00:00", "key": "k",
                                             "bpn": 9, "name": "nine", "price": 3.0, "on_sale": True,
                                             "count": 2, "pinned": False}) + "\n")
    h = history.load()
    assert h["planned"] == {"2026-10-25": ["a"]} and h["pins"] == {"2026-11-01": ["b"]} and h["skips"] == ["z"]
    assert "cart" not in json.loads(paths.history_json().read_text())
    assert db.cart_record("2026-10-25")["added"] == {"9": 2}
    assert db.cart_changes("2026-10-25")[0]["qty_delta"] == 2
    assert db.price_history(bpn=9)[0]["on_sale"] == 1
    assert not paths.price_log().exists()
    arch = sorted(p.name for p in paths.archive_dir().iterdir())
    assert any(n.startswith("price_log.jsonl.") for n in arch) and any(n.startswith("history.json.") for n in arch)
    history.load()       # second open does not import again
    assert len(db.plans()) == 1 and len(db.price_history()) == 1


def test_history_update_keeps_foreign_keys_and_planned_in_db():
    history.record_plan("2026-11-01", ["x"])
    history.update(lambda d: d.update(preferred=["chicken"], planned={"junk": []}))
    assert "planned" not in json.loads(paths.history_json().read_text())
    assert history.load()["planned"] == {"2026-11-01": ["x"]}


def test_main_records_run_and_log_command(capsys):
    assert cli.main(["log"]) == 0
    assert cli.main(["log"]) == 0
    out = capsys.readouterr().out
    assert "mealprep log" in out and "exit 0" in out
    runs = db.recent_runs()
    assert runs[0]["command"] == "log" and runs[0]["exit_status"] == 0 and runs[0]["duration_s"] is not None
    assert (paths.logs_dir() / "mealprep.log").exists()


def test_main_records_crash(monkeypatch):
    def boom(args):
        raise RuntimeError("kaput")
    monkeypatch.setattr(db, "_cmd_log", boom)
    with pytest.raises(RuntimeError):
        cli.main(["log"])
    r = db.recent_runs()[0]
    assert r["exit_status"] == 1 and "kaput" in r["error"]
