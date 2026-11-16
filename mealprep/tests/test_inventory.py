"""inventory.py: received / cooked against a recorded Vons order fixture; tmp MEALPREP_HOME only."""
import datetime as dt
import json
from pathlib import Path

import pytest

from mealprep import cli, db, inventory, pantry, plan as plan_mod

FIX = Path(__file__).parent / "fixtures" / "vons" / "order_lines.json"
LINES = [tuple(l) for l in json.loads(FIX.read_text())["lines"]]
TODAY = dt.date(2026, 10, 30)


def pick(bpn, name, price, count, unit_g):
    return plan_mod.ProductPick(bpn, name, price, count, unit_g, "I", None)


def make_plan():
    items = (
        plan_mod.ShopItem("Greek yogurt", "greek yogurt", "packaged", 800.0, 906.0, 0.0,
                          (pick("960050144", "FAGE Total 2% Milkfat Plain Greek Yogurt - 32 Oz", 6.0, 2, 907.0),),
                          12.0, ("A",)),
        plan_mod.ShopItem("red potatoes", "red potatoes", "unit", 1500.0, 2268.0, 0.0,
                          (pick("0", "no match by id", 4.0, 1, 2268.0),), 4.0, ("A",)),
        plan_mod.ShopItem("mini peppers", "mini peppers", "unit", 300.0, 453.6, 100.0,
                          (pick("960079433", "Other name", 4.0, 1, None),), 4.0, ("B",)),
    )
    return plan_mod.Plan(week="2026-11-01", cook_date="2026-11-01", recipes=(), eating=(), shopping=items)


def test_match_by_bpn_then_name():
    plan = make_plan()
    lines = LINES + [("999", 1, "Red Potatoes no match by id")]
    m, un = inventory.match_lines(plan, [("960050144", 2, "x"), ("1", 1, "no match by id"), ("2", 1, "zzz")])
    assert [x[0].food for x in m] == ["Greek yogurt", "red potatoes"]
    assert un == [("2", 1, "zzz")]


def test_received_adds_stock_and_staples():
    pantry.set_staple("olive oil", "low")
    plan = make_plan()
    lines = LINES + [("5", 1, "Pompeian Extra Virgin Olive Oil - 16 Oz")]
    inventory.receive(plan, lines, order="100000001", today=TODAY, log=lambda *a: None)
    st = {e["food"]: e for e in pantry.load()["stock"]}
    assert st["greek yogurt"]["grams"] == pytest.approx(1814.0)  # 6 ordered, capped at the 2 planned
    assert st["greek yogurt"]["where"] == "fridge" and str(st["greek yogurt"]["added"]) == "2026-10-30"
    assert pantry.staple_status("olive oil") == "ok"
    assert "red potatoes" not in st


def test_received_twice_is_noop():
    plan = make_plan()
    inventory.receive(plan, LINES, order="1", today=TODAY, log=lambda *a: None)
    before = pantry.load()["stock"]
    inventory.receive(plan, LINES, order="1", today=TODAY, log=lambda *a: None)
    assert pantry.load()["stock"] == before


class R:  # minimal recipe stand-in
    def __init__(self, name, steps, techniques=()):
        self.name, self.steps, self.techniques = name, steps, tuple(techniques)


class S:
    def __init__(self, t):
        self.technique = t


def test_cooked_subtracts_adds_leftovers_and_records():
    plan = make_plan()
    pantry.add_stock("mini peppers", 200, where="fridge", added=dt.date(2026, 10, 25))
    inventory.receive(plan, LINES, order="1", today=TODAY, log=lambda *a: None)
    rec = {"A": R("A", [S("simmer"), S(""), S("simmer")], ["knife-grip"])}
    plan = plan_mod.Plan(**{**plan.__dict__, "recipes": ()})
    assert inventory.cook(plan, lambda n: rec[n], minutes=95, names=["A"], log=lambda *a: None) == 0
    st = {e["food"]: e["grams"] for e in pantry.load()["stock"]}
    assert st["greek yogurt"] == pytest.approx(1814.0 - 800.0)       # leftover of the packs
    assert st["mini peppers"] == pytest.approx(200 + 453.6 - 400, abs=1)  # unit_g None: bought_g share
    s = db.cook_sessions("2026-11-01")[0]
    assert s["recipes"] == ["A"] and s["actual_minutes"] == 95
    assert s["techniques"] == ["simmer", "knife-grip"]
    assert inventory.cook(plan, lambda n: rec[n], names=["A"], log=lambda *a: None) == 1  # guarded
    assert len(db.cook_sessions("2026-11-01")) == 1


def test_cooked_without_received_adds_bought_then_subtracts():
    plan = make_plan()
    inventory.cook(plan, lambda n: R(n, []), log=lambda *a: None)
    st = {e["food"]: e["grams"] for e in pantry.load()["stock"]}
    assert st == {"greek yogurt": pytest.approx(106.0), "red potatoes": pytest.approx(768.0),
                  "mini peppers": pytest.approx(53.6)}


def test_cli_registered(tmp_path):
    f = tmp_path / "lines.json"
    f.write_text(FIX.read_text())
    from mealprep.cli import build_parser
    args = build_parser().parse_args(["received", "1", "--lines", str(f)])
    assert args.func is inventory._received_cmd
