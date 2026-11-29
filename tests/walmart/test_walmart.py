import json
from pathlib import Path

import pytest

from walmart import client, compare, mapping, parse, transport, units

FX = Path(__file__).parent / "fixtures"


def fx(name):
    return json.loads((FX / name).read_text())


# ---- units -----------------------------------------------------------------------------------------

def test_parse_size():
    assert units.parse_size("Fage Total Greek Yogurt, 32 oz") == {"mass": 32.0}
    assert units.parse_size("Milk 1 gal")["vol"] > 0
    assert units.parse_size("Eggs, 12 ct") == {"ct": 12.0}
    assert units.parse_size("Fresh Banana") == {}
    assert units.parse_size("Fresca Citrus Soda Pop Bottle, 2 Liters")["vol"] == pytest.approx(67.628)


def test_parse_unit_price():
    v, unit = units.parse_unit_price("21.8 ¢/oz")
    assert unit == "oz" and v == pytest.approx(0.218)
    assert units.parse_unit_price(None) is None


def test_size_penalty():
    assert units.size_penalty({"mass": 32}, {"mass": 32}) == 0
    assert 0 < units.size_penalty({"mass": 32}, {"mass": 5.3}) <= 1.5
    assert units.size_penalty({}, {"mass": 5}) <= 0.15
    # Vons gives the per-bar size, Walmart the box total: the counts are what compare
    vons = units.parse_size("Open Nature Mango Fruit Bar 6 Count - 2.45 Fl. Oz.")
    wm = units.parse_size("Great Value Mango Fruit Bars, 15 fl oz, 6 Pack (Frozen)")
    assert units.size_ratio(vons, wm) == ("ct", 1.0)


# ---- parse -----------------------------------------------------------------------------------------

def test_parse_search():
    items = parse.parse_search(fx("search.json"))
    assert len(items) == 5                       # ad tile and the duplicate are dropped
    assert all(i["usItemId"] and i["offerId"] for i in items)
    oos = next(i for i in items if i["usItemId"] == "1001")
    assert not oos["in_stock"] and not oos["delivery"]
    mp = next(i for i in items if i["usItemId"] == "1002")
    assert not mp["store_item"]
    assert any(i["delivery"] for i in items)


def test_parse_cart_oos():
    c = parse.parse_cart(fx("cart_oos.json"))
    assert len(c["items"]) == 1 and not c["items"][0]["available"]
    assert parse.oos_items(c) == c["items"]
    assert c["subtotal"] == 0.0


def test_parse_cart_mixed():
    c = parse.parse_cart(fx("cart_mixed.json"))
    av = [i["available"] for i in c["items"]]
    assert av[0] and not av[-1]
    assert c["id"] == "cart-0000"


def test_parse_update_items_has_no_status():
    c = parse.parse_cart(fx("update_items.json"))
    assert c["items"] and all(i["status"] is None and i["available"] for i in c["items"])


def test_parse_cart_empty_raises():
    with pytest.raises(ValueError):
        parse.parse_cart({"data": {}})


def test_slots_and_fee():
    slots = parse.parse_slots(fx("slots.json"))
    kinds = {s["kind"] for s in slots}
    assert kinds == {"express", "regular"}
    assert parse.delivery_fee(slots) == pytest.approx(9.95)
    assert parse.delivery_fee([]) is None
    reg = next(s for s in slots if s["kind"] == "regular")
    assert reg["member_fee"] == 0.0


def test_product_page():
    it = parse.parse_product_page(fx("product.json"))
    assert it["usItemId"] and it["price"] is not None
    assert parse.parse_product_page({}) is None


def test_orders_empty_and_walk():
    assert parse.parse_orders(fx("orders_empty.json")) == []
    nd = {"a": {"orders": [{"orderId": "123", "orderDate": "2026-01-01",
                            "items": [{"product": {"usItemId": 5, "name": "Milk", "offerId": "o"}, "quantity": 2}]}]}}
    o = parse.parse_orders(nd)
    assert o[0]["id"] == "123" and o[0]["items"][0]["qty"] == 2
    lines = parse.order_lines({"x": [{"quantity": 3, "product": {"usItemId": 5, "name": "Milk"}}]})
    assert lines == [{"usItemId": "5", "offerId": None, "name": "Milk", "qty": 3}]


# ---- mapping -----------------------------------------------------------------------------------------

def cand(name, **kw):
    d = {"name": name, "store_item": True, "price": 1.0, "delivery": True, "size": units.parse_size(name),
         "usItemId": "1", "offerId": "o", "unit_price": 0.1}
    d.update(kw)
    return d


def test_banana_beats_chips():
    sc, best = mapping.pick_best("Bananas", [cand("Freeze Dried Banana Chips, 12 oz", usItemId="2"),
                                             cand("Fresh Banana, each", usItemId="3")])
    assert best["usItemId"] == "3"


def test_marketplace_never_wins():
    sc, best = mapping.pick_best("Bananas", [cand("Banana", store_item=False)])
    assert best is None


def test_undeliverable_scores_lower():
    a = mapping.score("Fage Greek Yogurt", cand("Fage Greek Yogurt", delivery=True))
    b = mapping.score("Fage Greek Yogurt", cand("Fage Greek Yogurt", delivery=False))
    assert a - b == pytest.approx(0.8)


def test_same_product_out_of_stock_beats_another_product():
    # seen 2026-11-16: the exact flavor was out of stock, and the old -1.5 penalty mapped plain PB&J instead
    vons = "Smucker’s Uncrustables Bright-Eyed Berry Morning Protein Snacks Peanut Butter & Strawberry - 8 Count"
    sc, best = mapping.pick_best(vons, [
        cand("Smuckers Uncrustables Peanut Butter & Strawberry Jam Sandwiches, 10 Count, 2 oz", usItemId="pbj"),
        cand("Smuckers Uncrustables Bright-Eyed Berry Morning Protein Snacks, Peanut Butter & Strawberry, 8 Count",
             usItemId="exact", delivery=False)])
    assert best["usItemId"] == "exact"


def test_store_brand_words_dont_count():
    assert mapping.key_words("Lucerne Milk Whole 1 Gallon - 128 Fl. Oz.") == {"milk", "whole"}
    assert mapping.key_words("Great Value Whole Vitamin D Milk, Gallon") == {"whole", "vitamin", "d", "milk"}
    assert mapping.strip_store_brand("Signature SELECT/FARMS Red Potatoes") == "Red Potatoes"
    sc, best = mapping.pick_best("Lucerne Milk Whole 1 Gallon - 128 Fl. Oz.", [
        cand("Great Value, 2% Reduced Fat Milk, Gallon", usItemId="2pct"),
        cand("Great Value Whole Vitamin D Milk, Gallon", usItemId="whole")])
    assert best["usItemId"] == "whole" and sc >= mapping.MIN_SCORE


def test_brand_bonus_needs_the_brand_first():
    # "Boneless" is not a brand: the old substring rule gave pork belly +0.8 and mapped it to tenderloin
    sc, best = mapping.pick_best("Boneless Whole Pork Tenderloin - 1.5 Lb",
                                 [cand("Sliced Boneless Pork Belly, 1.2 - 2.47 lb")])
    assert sc < mapping.MIN_SCORE
    assert mapping.score("Pace Chunky Medium Salsa - 24 Oz", cand("Pace Chunky Medium Salsa, 24 oz Jar")) > \
        mapping.score("Pace Chunky Medium Salsa - 24 Oz", cand("Chunky Medium Salsa by Pace, 24 oz Jar"))


def test_old_map_entries_are_remapped(tmp_path, monkeypatch):
    monkeypatch.setattr(mapping, "MAP", tmp_path / "map.json")
    monkeypatch.setattr(mapping, "WALLED", tmp_path / "walled.json")
    class W:
        def search(self, q, n=20):
            return [cand("Fresh Banana, Each", usItemId="new")]
    m = {"1": {"usItemId": "old", "pinned": False, "name": "x"}, "2": {"usItemId": "pin", "pinned": True}}
    assert mapping.map_item(W(), "1", "Banana", m)["usItemId"] == "new"
    assert mapping.map_item(W(), "2", "Banana", m)["usItemId"] == "pin"
    assert mapping.map_item(W(), "1", "Banana", m)["v"] == mapping.VERSION
    mapping.save_map(m)
    assert mapping.pin(None, "1", "none")["usItemId"] is None
    assert mapping.map_item(W(), "1", "Banana")["usItemId"] is None   # pinned "none" sticks


def test_qty_scaling():
    assert mapping.qty_factor({"mass": 24}, {"mass": 16}) == pytest.approx(1.5)
    assert mapping.scaled_qty(1, 1.5) == 2
    assert mapping.scaled_qty(1, 0.3) == 1
    assert mapping.qty_factor({"mass": 8}, {}) == 1.0
    # a loose Vons item (no size: "Lemon Large", qty 3) mapped onto a bag: one bag, not three
    assert mapping.scaled_qty(3, mapping.qty_factor({}, {"mass": 32})) == 1


# Real walmart.com candidates seen 2026-11-16 (search for the Vons usual items).
def test_loose_produce_prefers_each_over_bag():
    sc, best = mapping.pick_best("Lemon Large", [cand("Fresh Bulk Yellow Lemons", usItemId="each"),
                                                 cand("Fresh Lemons, 2 lb Bag", usItemId="bag")])
    assert best["usItemId"] == "each"
    sc, best = mapping.pick_best("Bartlett Pear", [cand("Fresh Pears Bartlett Bulk, Each", usItemId="each"),
                                                   cand("Fresh Bartlett Pears, 3 lb Bag", usItemId="bag")])
    assert best["usItemId"] == "each"


def test_low_fat_spelling_and_store_brand_milk():
    vons = "Lucerne Milk Lowfat 1% Milkfat 1 Gallon - 128 Fl. Oz."
    assert mapping.key_words("Great Value 1% Low-Fat Milk, Gallon") >= {"lowfat", "milk", "1%"}
    sc, best = mapping.pick_best(vons, [cand("Lactaid 1% Lowfat Milk, 96oz", usItemId="lactaid"),
                                        cand("Great Value 1% Low-Fat Milk, Gallon", usItemId="gv")])
    assert best["usItemId"] == "gv"


def test_key_words_and_queries():
    assert "banana" in mapping.key_words("Fresh Bananas - 1 lb")
    assert mapping.queries("Kerrygold Cheese Reserve Cheddar - 7 Oz") == [
        "Kerrygold Cheese Reserve Cheddar", "Cheese Reserve Cheddar"]
    # sizes inside the name came back with no results ("... Pepperoni 13.55 Ounce"); store brands search unbranded
    assert mapping.queries("Signature Select Pizza Thin Crust Pepperoni 13.55 Ounce - 13.55 OZ") == [
        "Signature Select Pizza Thin Crust Pepperoni", "Pizza Thin Crust Pepperoni"]


# ---- compare -----------------------------------------------------------------------------------------

FEES = dict(compare.DEFAULT_FEES)


def test_walmart_fee():
    assert compare.walmart_fee(10, 9.95, FEES) == 9.95
    assert compare.walmart_fee(10, None, FEES) == 9.95
    assert compare.walmart_fee(50, 9.95, dict(FEES, walmart_plus=True)) == 0.0
    assert compare.walmart_fee(20, 9.95, dict(FEES, walmart_plus=True)) == 9.95


def test_summarize():
    rows = [{"name": "A", "bpn": "1", "qty": 2}, {"name": "B", "bpn": "2", "qty": 1}, {"name": "C", "bpn": "3", "qty": 1}]
    ent = {"usItemId": "9", "factor": 1.0}
    l1 = compare.build_line(rows[0], {"price": 3.0, "available": True}, ent, {"name": "A'", "price": 2.0, "delivery": True})
    l2 = compare.build_line(rows[1], {"price": 5.0, "available": True}, ent, {"name": "B'", "price": 1.0, "delivery": False})
    l3 = compare.build_line(rows[2], {"price": 1.0, "available": True}, None, None)
    s = compare.summarize([l1, l2, l3], dict(FEES, vons_service=3.0), 9.95)
    assert s["common_lines"] == 1
    assert s["vons_items"] == 6.0 and s["walmart_items"] == 4.0
    assert s["vons_total"] == 9.0 and s["walmart_total"] == 13.95
    assert s["walmart_total_plus"] == 13.95   # $4 of items is under the $35 Walmart+ free-delivery floor
    assert s["cheaper"] == "vons" and s["by"] == 4.95
    assert s["walmart_unmatched"] == ["C"] and s["walmart_undeliverable"] == ["B"]


def test_build_line_scales_quantity():
    ln = compare.build_line({"name": "A", "bpn": "1", "qty": 1}, {"price": 4.0}, {"usItemId": "9", "factor": 1.5},
                            {"name": "x", "price": 2.0, "delivery": True})
    assert ln["walmart"]["qty"] == 2 and ln["walmart"]["total"] == 4.0


# ---- transport -------------------------------------------------------------------------------------

def test_block_detection():
    assert transport.is_blocked(412, "")
    assert transport.is_blocked(200, "<html>Robot or human?</html>")
    assert not transport.is_blocked(200, "<html>hello</html>")
    assert not transport.is_blocked(200, "x" * 7000 + "Robot or human")   # only the page start counts


def test_cooldown(tmp_path):
    assert transport.cooldown_remaining(now=1000, conf=tmp_path) == 0
    transport.check_cooldown(now=1000, conf=tmp_path)
    transport.start_cooldown("test", now=1000, conf=tmp_path)
    assert transport.cooldown_remaining(now=1100, conf=tmp_path) == pytest.approx(transport.COOLDOWN_S - 100)
    with pytest.raises(transport.Blocked):
        transport.check_cooldown(now=1100, conf=tmp_path)
    transport.check_cooldown(now=1000 + transport.COOLDOWN_S + 1, conf=tmp_path)


def test_pace(tmp_path):
    sleeps = []
    t = [100.0]
    transport.pace(sleeps.append, lambda: t[0], lambda a, b: 0, tmp_path)
    assert sleeps == []                          # first call: no wait
    t[0] = 100.5
    transport.pace(sleeps.append, lambda: t[0], lambda a, b: 0, tmp_path)
    assert sleeps == [pytest.approx(transport.MIN_GAP - 0.5)]


class FakeTab:
    def __init__(self, reply):
        self.reply = reply

    def js(self, expr):
        return json.dumps(self.reply)


def test_transport_blocks_and_cools(tmp_path):
    t = transport.Transport(FakeTab({"status": 412, "len": 5, "text": "nope"}), sleep=lambda s: None, conf=tmp_path)
    with pytest.raises(transport.Blocked):
        t.request("/cart")
    assert transport.cooldown_remaining(conf=tmp_path) > 0
    with pytest.raises(transport.Blocked):       # refuses further calls
        t.request("/cart")


def test_transport_nextdata_page_with_marker_is_ok(tmp_path):
    reply = {"status": 200, "len": 9, "blocked_head": "a px-captcha mention", "text": "{}"}
    t = transport.Transport(FakeTab(reply), sleep=lambda s: None, conf=tmp_path)
    assert t.request("/search?q=x", mode="nextdata") == (200, "{}")


# ---- client ----------------------------------------------------------------------------------------

def test_gql_headers():
    h = client.gql_headers("updateItems", "cartxo")
    assert h["x-o-gql-query"] == "mutation updateItems" and h["x-apollo-operation-name"] == "updateItems"
    assert client.gql_headers("getCart", "home")["x-o-gql-query"] == "query getCart"
    assert "cookie" not in {k.lower() for k in h}


def test_load_ops_override(tmp_path):
    p = tmp_path / "ops.json"
    p.write_text(json.dumps({"ops": {"getCart": ["home", "ab" * 32]}, "platform_version": "v9"}))
    ops, ver = client.load_ops(p)
    assert ops["getCart"] == ("home", "ab" * 32) and ver == "v9"
    assert ops["updateItems"] == client.OPS["updateItems"]
    assert client.load_ops(tmp_path / "missing.json")[0] == client.OPS


def test_gqlvars_has_no_ids():
    v = client.gqlvars()
    assert set(v) >= {"getCart", "updateItems", "getSlots"}
    assert v["updateItems"]["input"]["items"] == []


# Real walmart.com candidates for loose Vons produce (order of 2026-11-05), seen 2026-11-16.
@pytest.mark.parametrize("vons,wrong,right", [
    ("Garlic", "Great Value Garlic Powder, 3.4 oz", "Garlic Bulb Fresh Whole, Each"),
    ("Green Zucchini Squash", "Green Giant Veggie Spirals Zucchini, Gluten Free, 12 oz Bag (Frozen Vegetables)",
     "Fresh Zucchini, Each"),
    ("Green Onions 1 Bunch", "Freshness Guaranteed Fresh Sliced Green Onions, 4 oz",
     "Fresh Whole Green Onion 1 Bunch, Fresh Produce"),
    ("Red Grapefruit Large", "Fresh Red Grapefruit, 5 lb Bag", "Fresh Grapefruit, Each"),
    ("Celery 1 Bunch", "Marketside Organic Fresh Celery Stalk, Each",
     "Fresh  Whole Celery, 1ea Premium Quality, Rich in antioxidants"),
])
def test_loose_produce_is_not_a_processed_form(vons, wrong, right):
    sc, best = mapping.pick_best(vons, [cand(wrong, usItemId="wrong"), cand(right, usItemId="right")])
    assert best["usItemId"] == "right" and sc >= mapping.MIN_SCORE


def test_frozen_only_counts_against_loose_produce():
    # Vons leaves "Frozen" off packaged foods; Walmart writes "(Frozen)"
    v = "El Monterey Beef & Bean Chimichangas Family Size 8 Count - 30.4 Oz"
    assert mapping.score(v, cand("El Monterey Beef & Bean Mexican Chimichangas, 30.4 oz, 8 Count (Frozen)")) > 4
