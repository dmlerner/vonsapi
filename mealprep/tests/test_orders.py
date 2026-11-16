"""orders.py: order <-> meal-prep week table, the matcher, sync, CLI wiring."""
import datetime as dt
from types import SimpleNamespace

import pytest

from mealprep import cli, db, orders, printout, weekly

PORK = [{"bpn": "188260005", "name": "Boneless Whole Pork Tenderloin - 1.5 Lb"},
        {"bpn": "970566363", "name": "Signature SELECT Boneless Pork Tenderloin - 1 Lb"},
        {"bpn": "960021927", "name": "S&W Cannellini White Kidney Beans - 15.5 Oz"},
        {"bpn": "184310009", "name": "Green Cabbage"},
        {"bpn": "184450056", "name": "Red Onion"}]
CHILI = [{"bpn": "960026094", "name": "Ground Beef 40 Oz"}, {"bpn": "124150223", "name": "Kidney Beans"},
         {"bpn": "184450054", "name": "Yellow Onion"}]
WEEKS = {"2026-11-15": {"start": "2026-11-11", "end": "2026-11-16", "products": PORK},
         "2026-11-08": {"start": "2026-11-03", "end": "2026-11-09", "products": CHILI}}


def order(day, names, bpn=False):
    return {"ordered_at": day, "items": [{"name": n, "bpn": None} for n in names]}


# ---- matcher -------------------------------------------------------------------------------------

def test_match_by_name_when_order_has_no_bpn():
    o = order("2026-11-12T09:00:00", ["Boneless Whole Pork Tenderloin 1.5 Lb", "Green Cabbage", "Red Onion",
                                      "signature select boneless pork tenderloin 1 lb", "Milk"])
    assert orders.match_order(o, WEEKS) == ("2026-11-15", "cart-match 4/5 items")


def test_match_by_bpn_beats_name():
    o = {"ordered_at": "2026-11-12", "items": [{"name": "x", "bpn": p["bpn"]} for p in PORK]}
    assert orders.match_order(o, WEEKS) == ("2026-11-15", "cart-match 5/5 items")


def test_outside_date_window_or_too_few_items_is_unmatched():
    names = [p["name"] for p in PORK]
    assert orders.match_order(order("2026-11-01", names), WEEKS)[0] is None          # before the plan
    assert orders.match_order(order("2026-11-20", names), WEEKS)[0] is None          # after cook day
    assert orders.match_order(order("2026-11-12", ["Green Cabbage", "Milk"]), WEEKS)[0] is None   # 1 hit
    assert orders.match_order(order("2026-11-12", names[:2] + ["a", "b", "c", "d"]), WEEKS)[0] is None  # < 50%


def test_best_coverage_wins_between_overlapping_weeks():
    weeks = {"A": {"start": "2026-11-01", "end": "2026-11-30", "products": CHILI},
             "B": {"start": "2026-11-01", "end": "2026-11-30", "products": PORK}}
    o = order("2026-11-10", [p["name"] for p in PORK[:4]])
    assert orders.match_order(o, weeks)[0] == "B"


# ---- table helpers ---------------------------------------------------------------------------------

def test_record_order_upsert_and_queries():
    db.record_order("1", "2026-11-01", "2026-10-30", "api", [{"name": "a"}], "cart-match 3/3 items")
    db.record_order("2", None, "2026-11-12", "email", [], "no matching week")
    db.record_order("3", "2026-11-15", "2026-11-13", "mealprep", [], "placed-by-mealprep")
    db.record_order("1", "2026-11-08", "2026-10-30", "api", [{"name": "a"}], "manual")      # upsert
    assert [o["order_number"] for o in db.orders()] == ["3", "2", "1"]
    assert db.orders(week="2026-11-08")[0]["matched_by"] == "manual"
    assert db.orders(week="2026-11-08")[0]["items"] == [{"name": "a"}]
    assert db.latest_meal_prep_order()["order_number"] == "3"      # week-less order 2 skipped
    assert len(db.orders()) == 3


def test_latest_meal_prep_order_none_when_empty():
    assert db.latest_meal_prep_order() is None


# ---- week windows from the db ------------------------------------------------------------------------

def seed_weeks():
    db.record_plan("2026-11-08", ["Kung pao"])
    for p in CHILI:
        db.record_cart_change("2026-11-08", "add", p["bpn"], name=p["name"])
        db.record_cart_change("2026-11-08", "undo", p["bpn"], name=p["name"])        # all undone
    db.record_plan("2026-11-15", ["Beef chili"])
    for p in CHILI + PORK:
        db.record_cart_change("2026-11-15", "add", p["bpn"], name=p["name"])
    for p in CHILI:
        db.record_cart_change("2026-11-15", "undo", p["bpn"], name=p["name"])
    c = db.connect()
    c.execute("UPDATE plans SET created_at='2026-11-04T16:00:00' WHERE week='2026-11-08'")
    c.execute("UPDATE plans SET created_at='2026-11-12T08:00:00' WHERE week='2026-11-15'")
    c.commit()
    c.close()


def test_week_windows_have_net_and_ever_added_products():
    seed_weeks()
    w = orders.week_windows()
    assert {p["bpn"] for p in w["2026-11-15"]["products"]} == {p["bpn"] for p in PORK}
    assert w["2026-11-08"]["products"] == []                                              # all undone
    assert {p["bpn"] for p in w["2026-11-08"]["ever"]} == {p["bpn"] for p in CHILI}
    assert w["2026-11-15"]["end"] == "2026-11-16"


def test_order_placed_before_a_later_undo_still_matches():
    seed_weeks()
    o = order("2026-11-05T10:00:00", [p["name"] for p in CHILI])
    assert orders.match_order(o, orders.week_windows()) == ("2026-11-08", "cart-match 3/3 items")


# ---- sync -------------------------------------------------------------------------------------------

def hist(num, day, names, source="email: x"):
    return {"order": num, "date": dt.datetime.fromisoformat(day).astimezone(), "source": source,
            "items": [{"name": n, "qty": 1, "bpn": None} for n in names]}


def test_sync_records_matches_unmatched_and_skips_known():
    seed_weeks()
    db.record_order("111", "2026-11-08", "2026-11-04", "mealprep", [], "placed-by-mealprep")
    found = [hist("111", "2026-11-05T10:00:00", [p["name"] for p in CHILI]),
             hist("196322763", "2026-11-12T10:00:00", [p["name"] for p in PORK] + ["Milk"]),
             hist("5", "2026-11-12T11:00:00", ["Milk", "Eggs"])]
    new = orders.sync(orders_fn=lambda: found)
    assert {n["order_number"]: n["week"] for n in new} == {"196322763": "2026-11-15", "5": None}
    assert db.orders(week="2026-11-08")[0]["matched_by"] == "placed-by-mealprep"      # not overwritten
    assert orders.sync(orders_fn=lambda: found) == []                                  # idempotent
    assert db.latest_meal_prep_order()["order_number"] == "196322763"


def test_sync_rematches_earlier_misses():
    seed_weeks()
    items = [{"name": p["name"], "bpn": None} for p in CHILI]
    db.record_order("8", None, "2026-11-05T10:00:00", "email", items, orders.NO_MATCH)
    db.record_order("9", None, "2026-11-05T10:00:00", "email", items, "manual")      # manual: left alone
    assert [n["order_number"] for n in orders.sync(orders_fn=lambda: [])] == ["8"]
    assert db.orders(week="2026-11-08")[0]["order_number"] == "8"


def test_safe_sync_swallows_failures(monkeypatch):
    monkeypatch.setattr(orders, "sync", lambda **k: 1 / 0)
    assert orders.safe_sync() == []


def test_record_placed_reads_order_number():
    assert orders.record_placed("2026-11-15", {"order": {"orderNumber": 42, "status": "x"}}, [{"name": "a"}]) == "42"
    row = db.orders()[0]
    assert (row["order_number"], row["week"], row["matched_by"]) == ("42", "2026-11-15", "placed-by-mealprep")
    assert orders.record_placed("2026-11-15", {"status": "x"}) is None


# ---- CLI wiring ----------------------------------------------------------------------------------------

def run_cli(*argv):
    args = cli.build_parser().parse_args(list(argv))
    return args.func(args)


def test_cli_list_and_link(capsys):
    seed_weeks()
    db.record_order("9", None, "2026-11-12", "email", [], "no matching week")
    assert run_cli("orders") == 0
    assert "#9" in capsys.readouterr().out
    assert run_cli("orders", "link", "9", "2026-11-15") == 0
    row = db.orders()[0]
    assert (row["week"], row["matched_by"]) == ("2026-11-15", "manual")
    assert run_cli("orders", "link", "9", "2030-01-01") == 1
    assert run_cli("orders", "link", "nope", "2026-11-15") == 1
    assert run_cli("orders", "link", "9", "none") == 0 and db.orders()[0]["week"] is None


def test_cli_sync(monkeypatch, capsys):
    seed_weeks()
    monkeypatch.setattr(orders, "_history_orders",
                        lambda log_fn=print: [hist("7", "2026-11-12T10:00:00", [p["name"] for p in PORK])])
    assert run_cli("orders", "sync") == 0
    assert "#7 -> 2026-11-15" in capsys.readouterr().out


def test_recipes_pdf_last_order_uses_order_week(monkeypatch, capsys):
    db.record_order("7", "2026-11-15", "2026-11-12", "email", [], "cart-match 5/5 items")
    seen = []
    monkeypatch.setattr(printout.plan_mod, "load_plan", lambda week=None: seen.append(week) or SimpleNamespace(week=week))
    monkeypatch.setattr(printout, "write_pdf", lambda plan, out=None: f"/x/{plan.week}.pdf")
    assert not run_cli("recipes-pdf", "--last-order")
    assert seen == ["2026-11-15"] and "#7" in capsys.readouterr().out


def test_recipes_pdf_last_order_none_recorded(capsys):
    assert run_cli("recipes-pdf", "--last-order") == 1


def test_nudge_syncs_and_survives_sync_failure():
    calls = []
    out = []
    deps = weekly.Deps(sync_orders=lambda: calls.append(1), out=out.append, send=lambda *a: (True, ""),
                       today=lambda: dt.date(2026, 11, 15))
    weekly.nudge(SimpleNamespace(no_email=True, send_test=False), deps)
    assert calls == [1]
