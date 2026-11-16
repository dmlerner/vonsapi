"""shop.py: cart fill / undo / dry-run against a fake Vons (no network, never the live cart)."""
import json
import os
from pathlib import Path

import pytest

from mealprep import db, foods, paths, plan as plan_mod, shop

FIX = Path(__file__).parent / "fixtures" / "vons"
BEEF, BEEF_ALT = "960026094", "970107536"
CHEESE = "960084686"   # in fixtures/vons/cart.json, qty 1


def fixture_search(q):
    name = "ground_beef_93_lean.json" if "beef" in q else "onion.json"
    return json.loads((FIX / name).read_text())


class FakeVons:
    """Holds a cart; records every write. `cart.json` fixture is the starting state."""
    def __init__(self, fixture="cart.json"):
        self.lines = {str(i["itemId"]): dict(i) for i in json.loads((FIX / fixture).read_text())["carts"][0]["cartItemsList"]}
        self.calls = []
        self.fail_on = None

    def cart(self):
        return {"carts": [{"cartItemsList": list(self.lines.values())}]}

    def set_qty(self, bpn, qty, by_weight=False):
        bpn = str(bpn)
        if self.fail_on == bpn:
            raise RuntimeError("boom")
        self.calls.append(("set", bpn, qty))
        self.lines.setdefault(bpn, {"itemId": bpn, "name": "n/a", "isOOS": False})["qty"] = qty

    def remove(self, bpn):
        self.calls.append(("remove", str(bpn)))
        self.lines.pop(str(bpn), None)

    def qty(self, bpn):
        return self.lines.get(str(bpn), {}).get("qty", 0)


def pick(bpn, name, price, count=1, **kw):
    return plan_mod.ProductPick(bpn, name, price, count, kw.get("unit_g"), kw.get("sbw", "I"), None)


def make_plan(items):
    return plan_mod.Plan(week="2026-11-01", cook_date="2026-11-01", recipes=(), eating=(), shopping=tuple(items))


def beef_item(bpn=BEEF, count=1, name="Signature SELECT 91% Lean 9% Fat Ground Beef - 40 Oz", price=15.99):
    return plan_mod.ShopItem("ground beef", "ground beef lean", "packaged", 1000.0, 1134.0, 0.0,
                             (pick(bpn, name, price, count),), round(price * count, 2), ("chili",))


@pytest.fixture
def pinned_foods(mealprep_home):
    (mealprep_home / "foods.json").write_text(json.dumps({
        "cheddar": {"pinned": [CHEESE], "query": "kerrygold cheddar", "fdc": 1}}))


def cheese_item(count=2):
    return plan_mod.ShopItem("cheddar", "cheddar", "unit", 100.0, 198.0, 0.0,
                             (pick(CHEESE, "Kerrygold Natural Cheese Skellig Sweet Cheddar - 7 Oz", 7.99, count),),
                             7.99 * count, ("mac",))


def cheese_search(q):
    d = {"pid": CHEESE, "name": "Kerrygold Natural Cheese Skellig Sweet Cheddar - 7 Oz", "price": 7.99, "basePrice": 7.99,
         "sellByWeight": "I", "unitOfMeasure": "OZ", "pricePer": 1.14, "inventoryAvailable": "1",
         "channelInventory": {"delivery": "1"}, "shelfName": "Cheddar & Jack Cheese", "status": "active"}
    return [d]


def test_fill_adds_to_existing_and_records(pinned_foods):
    v = FakeVons()
    plan = make_plan([beef_item(count=2), cheese_item(2)])
    search = lambda q: fixture_search(q) if "beef" in q else cheese_search(q)
    assert shop.fill(plan, v, search, log=lambda *a: None) == 0
    assert v.qty(BEEF) == 2
    assert v.qty(CHEESE) == 3                      # 1 already in the cart + 2
    rec = db.cart_record(plan.week)
    assert rec["added"] == {BEEF: 2, CHEESE: 2}
    assert rec["expected"] == {BEEF: 2, CHEESE: 3}
    log = db.price_history()
    assert {(r["key"], r["bpn"]) for r in log} == {("ground beef lean", BEEF), ("cheddar", CHEESE)}
    assert log[0]["week"] == plan.week


def test_fill_prints_live_warning_first(pinned_foods):
    out = []
    shop.fill(make_plan([cheese_item(1)]), FakeVons(), cheese_search, log=out.append)
    assert "changes your live Vons cart" in out[0]


def test_rerun_changes_nothing(pinned_foods):
    v = FakeVons()
    plan = make_plan([cheese_item(2)])
    shop.fill(plan, v, cheese_search, log=lambda *a: None)
    n = len(v.calls)
    out = []
    shop.fill(plan, v, cheese_search, log=out.append)
    assert len(v.calls) == n and v.qty(CHEESE) == 3
    assert "already filled" in out[0]


def test_undo_removes_exactly_what_was_added(pinned_foods):
    v = FakeVons()
    start = {b: l.get("qty") for b, l in v.lines.items()}
    plan = make_plan([beef_item(), cheese_item(2)])
    search = lambda q: fixture_search(q) if "beef" in q else cheese_search(q)
    shop.fill(plan, v, search, log=lambda *a: None)
    shop.undo(plan.week, v, log=lambda *a: None)
    assert {b: l.get("qty") for b, l in v.lines.items()} == start
    assert db.cart_record(plan.week) is None
    shop.fill(plan, v, search, log=lambda *a: None)       # can fill again after undo
    assert v.qty(BEEF) == 1


def test_undo_without_record_is_noop():
    v = FakeVons()
    assert shop.undo("2026-11-01", v, log=lambda *a: None) == 0
    assert v.calls == []


def test_nothing_written_if_any_item_has_no_product():
    bad = plan_mod.ShopItem("x", "ground beef lean", "unit", 1.0, 1.0, 0.0, (), 0.0)
    v = FakeVons()
    with pytest.raises(shop.ShopError, match="no product"):
        shop.fill(make_plan([beef_item(), bad]), v, fixture_search, log=lambda *a: None)
    assert v.calls == [] and db.cart_changes() == []


def test_nothing_written_if_commodity_pick_gone_from_stock():
    v = FakeVons()
    with pytest.raises(shop.ShopError, match="no longer in stock"):
        shop.fill(make_plan([beef_item(bpn="999", name="Gone")]), v, fixture_search, log=lambda *a: None)
    assert v.calls == []


def test_nothing_written_if_search_fails():
    def boom(q):
        raise RuntimeError("blocked")
    v = FakeVons()
    with pytest.raises(shop.ShopError, match="search failed"):
        shop.fill(make_plan([beef_item()]), v, boom, log=lambda *a: None)
    assert v.calls == []


def test_partial_failure_is_recorded_and_undoable(pinned_foods):
    v = FakeVons()
    v.fail_on = CHEESE
    plan = make_plan([beef_item(), cheese_item(1)])
    search = lambda q: fixture_search(q) if "beef" in q else cheese_search(q)
    out = []
    assert shop.fill(plan, v, search, log=out.append) == 1
    assert db.cart_record(plan.week)["added"] == {BEEF: 1}
    assert "--undo" in out[-1]
    shop.undo(plan.week, v, log=lambda *a: None)
    assert v.qty(BEEF) == 0


def test_pinned_oos_goes_through_oos_swap(pinned_foods, monkeypatch):
    from vons import oos
    monkeypatch.setattr(oos, "SUBS", paths.home() / "subs.json")
    monkeypatch.setattr(oos, "LAST", paths.home() / "last.json")
    sub = {"pid": "555", "name": "Kerrygold Natural Cheese Reserve Cheddar - 7 Oz", "price": 8.49,
           "idOfShelf": "1_12_2_4", "channelInventory": {"delivery": "1"}, "inventoryAvailable": "1",
           "itemSizeQty": "7", "unitOfMeasure": "OZ"}
    monkeypatch.setattr(oos, "search", lambda q, rows=30, log=print: [sub])

    class OosVons(FakeVons):
        def set_qty(self, bpn, qty, by_weight=False):
            super().set_qty(bpn, qty)
            if str(bpn) == CHEESE:
                self.lines[CHEESE].update(isOOS=True, isAvailable=False)

    v = OosVons()
    plan = make_plan([cheese_item(2)])
    shop.fill(plan, v, cheese_search, log=lambda *a: None)
    rec = db.cart_record(plan.week)
    assert rec["swapped"] == {CHEESE: "555"}
    assert rec["added"] == {"555": 2}
    assert v.qty("555") == 2 and v.qty(CHEESE) == 1          # user's own line restored to what it was


def test_dry_run_shows_runner_up_and_savings_and_writes_nothing():
    plan = make_plan([beef_item()])
    info = shop.resolve(plan, fixture_search, strict=False)
    text = "\n".join(shop.dry_run_lines(plan, info))
    assert "ground beef lean:" in text and "$6.40/lb" in text
    assert "vs " in text and "saves $" in text
    assert db.cart_record(plan.week) is None


def test_dry_run_flags_pinned_oos(pinned_foods):
    def oos_search(q):
        d = cheese_search(q)[0]
        d["channelInventory"] = {"delivery": "0"}
        return [d]
    plan = make_plan([cheese_item(1)])
    info = shop.resolve(plan, oos_search, strict=False)
    assert "OUT OF STOCK" in "\n".join(shop.dry_run_lines(plan, info))


def test_cli_registered():
    from mealprep import cli
    args = cli.build_parser().parse_args(["cart", "--dry-run", "--week", "2026-11-01"])
    assert args.dry_run and args.week == "2026-11-01"


def test_fixture_cart_parses():
    q = shop.cart_qtys(FakeVons().cart())
    assert q[CHEESE] == 1


@pytest.mark.skipif(os.environ.get("MEALPREP_LIVE_CART") != "1",
                    reason="opt-in: writes to the LIVE Vons cart; set MEALPREP_LIVE_CART=1")
def test_live_round_trip(pinned_foods):
    """cart then cart --undo against the real cart with one cheap pinned item; cart ends as it began."""
    from vons.client import Vons
    bpn = os.environ.get("MEALPREP_LIVE_BPN", "184450054")   # Yellow Onion
    (paths.home() / "foods.json").write_text(json.dumps({"cheddar": {"pinned": [bpn], "query": "yellow onion"}}))
    v = Vons()
    before = shop.cart_qtys(v.cart())
    item = plan_mod.ShopItem("cheddar", "cheddar", "unit", 100.0, 100.0, 0.0, (pick(bpn, "Yellow Onion", 0.74, 1),), 0.74)
    plan = make_plan([item])
    assert shop.fill(plan, v, foods.live_search) == 0
    assert shop.cart_qtys(v.cart()).get(bpn, 0) == before.get(bpn, 0) + 1
    shop.undo(plan.week, v)
    assert shop.cart_qtys(v.cart()).get(bpn, 0) == before.get(bpn, 0)


def test_oos_substitute_search_failure_does_not_abort_fill(pinned_foods, monkeypatch):
    from vons import oos
    monkeypatch.setattr(oos, "SUBS", paths.home() / "subs.json")
    monkeypatch.setattr(oos, "LAST", paths.home() / "last.json")

    def boom(q, rows=30, log=print):
        raise RuntimeError("bot wall")
    monkeypatch.setattr(oos, "search", boom)

    class OosVons(FakeVons):
        def set_qty(self, bpn, qty, by_weight=False):
            super().set_qty(bpn, qty)
            if str(bpn) == CHEESE:
                self.lines[CHEESE].update(isOOS=True, isAvailable=False)

    v, out = OosVons(), []
    plan = make_plan([cheese_item(2)])
    assert shop.fill(plan, v, cheese_search, log=out.append) == 0
    assert any("substitute search failed" in o for o in out)
    assert db.cart_record(plan.week)["added"] == {CHEESE: 2}


def test_stale_record_with_empty_cart_refills(pinned_foods):
    """cart_records says filled, but the live cart no longer holds the products: refill, don't skip."""
    v = FakeVons()
    plan = make_plan([cheese_item(2)])
    shop.fill(plan, v, cheese_search, log=lambda *a: None)
    v.remove(CHEESE)                                         # cart emptied behind our back
    assert v.qty(CHEESE) == 0 and db.cart_record(plan.week)
    out = []
    assert shop.fill(plan, v, cheese_search, log=out.append) == 0
    assert v.qty(CHEESE) == 2 and any("stale" in l for l in out)
    assert db.cart_record(plan.week)["added"]
