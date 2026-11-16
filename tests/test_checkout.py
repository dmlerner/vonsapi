"""vons/checkout.py against scrubbed fixtures (tests/fixtures/checkout). No network, ever."""
import copy
import json
from datetime import date, datetime
from pathlib import Path

import pytest
import yaml

from vons import checkout as co

FIX = Path(__file__).parent / "fixtures" / "checkout"
FAKE_CVV = "987"
TODAY = date(2026, 10, 30)  # slots fixture is for 2026-10-31


def fx(name):
    return json.loads((FIX / name).read_text())


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSession:
    def __init__(self, summary, after_reserve=None):
        self.calls = []
        self.summary = summary
        self.after_reserve = after_reserve
        self.cookies = {}
        self.reserve_resp = None
        self.preorder = {"status": "success", "preOrderReferenceId": 42}

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if url == co.CHECKOUT:
            return Resp(self.summary)
        if url == co.CHECKOUT + "/slots":
            return Resp(fx("slots_2026-10-31.json"))
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        if "/slot/booking/" in url and self.after_reserve is not None:
            self.summary = self.after_reserve
        if url == co.PREORDER_PAYMENT:
            return Resp(self.preorder)
        if url == co.PLACE_ORDER:
            return Resp({"orderId": "123456789", "status": "PLACED"})
        if "/slot/booking/" in url and self.reserve_resp is not None:
            return Resp(self.reserve_resp)
        if "/slot/booking/" in url:
            slot_id = url.rsplit("/", 1)[1]
            return Resp({"orderId": "ORD-1", "orderVersion": 1, "slots": {"reservedSlot": {"slotId": slot_id}}})
        return Resp({})

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


class FakeVons:
    token = "TOK"
    gid = "GID-TEST"
    user = {"UUID": "UUID-TEST", "shopStoreId": "2345"}

    def __init__(self, summary=None, after_reserve=None):
        self.s = FakeSession(summary or fx("checkout_summary.json"), after_reserve)

    oos_ids = ()
    removed = ()

    def cart(self):
        c = fx("cart.json")
        from vons.client import cart_items
        for it in cart_items(c):
            if str(it["itemId"]) in self.oos_ids:
                it["isOOS"] = True
        return c

    def remove(self, bpn):
        self.removed += (bpn,)
        self.oos_ids = tuple(i for i in self.oos_ids if i != str(bpn))


def reserved(summary, slot_id):
    s = copy.deepcopy(summary)
    s["slots"] = {"reservedSlot": {"slotId": slot_id}}
    return s


@pytest.fixture(autouse=True)
def no_log(tmp_path, monkeypatch):
    monkeypatch.setattr(co, "LOG", tmp_path / "checkout.jsonl")
    return tmp_path / "checkout.jsonl"


def earliest(windows):
    return [(w, 0.0, ["test ranker"]) for w in sorted(windows)]


def run(v, cfg, **kw):
    out = []
    kw.setdefault("ranker", earliest)
    res = co.run(co.Api(v, sleep=lambda s: None, h2_post=lambda url, **kw: v.s.post(url, **kw)), cfg, out=out.append, today=TODAY, **kw)
    return res, "\n".join(out)


CFG = {"tip": 5, "slot_type": "ONEHR", "days": 1, "max_total": None}
FIRST_SLOT = "2345SAT20261031REGULARDELIVERY600700-2026-10-31"


def test_dry_run_makes_no_writes_and_shows_review():
    v = FakeVons()
    res, text = run(v, CFG)
    assert res is None
    assert v.s.writes() == []
    assert "Dry run" in text
    assert "Sat Oct 31 06:00 AM - 07:00 AM" in text
    assert "Total:" in text and "Subtotal:" in text and "Tax:" in text and "Delivery:" in text
    assert "VISA ....CTED exp 12/30 (saved card)" in text  # last 4 of the fixture token
    # fixture has tipping disabled, but the tip is sent anyway (the app does), so it counts
    assert "sent anyway" in text
    s = fx("checkout_summary.json")["wysiwygOrderSummary"]
    assert f"${s['totalEstimatedPrice'] + CFG['tip']:8.2f}" in text  # delivery waived, tip added


def test_dry_run_flags_unset_tip_and_place_refuses_before_any_write():
    cfg = {**CFG, "tip": None}
    _, text = run(FakeVons(), cfg)
    assert "tip is not set" in text
    v = FakeVons()
    with pytest.raises(co.CheckoutError, match="tip is not set"):
        run(v, cfg, place=True, yes=True)
    assert v.s.writes() == []


def test_place_declined_at_prompt_makes_no_writes():
    v = FakeVons()
    res, text = run(v, CFG, place=True, ask=lambda q: "no")
    assert res is None and "Not placed" in text
    assert v.s.writes() == []


def test_place_sequence_reserve_tip_preorder_then_place():
    s = fx("checkout_summary.json")
    after = reserved(s, FIRST_SLOT)
    after["wysiwygOrderSummary"]["tipAmount"] = 5
    v = FakeVons(s, after_reserve=after)
    res, text = run(v, CFG, place=True, ask=lambda q: "place")
    assert res["orderId"] == "123456789"
    w = v.s.writes()
    cart = s["cartId"]
    assert [c[1] for c in w] == [f"{co.CHECKOUT}/slot/booking/{cart}/{FIRST_SLOT}",
                                 f"{co.CHECKOUT}/updateDriverTip/{cart}", co.PREORDER_PAYMENT, co.PLACE_ORDER]
    assert w[0][2]["json"] == {"slotInfoRequestId": fx("slots_2026-10-31.json")["slotInfoRequestId"]}
    # tip is sent although the fixture says isDriverTippingEnabled is false
    assert w[1][2]["json"] == {"tipPercentage": "Other", "tipAmount": 5.0}
    # the summary is re-read after the tip and before the pre-order payment
    kinds = [c[1] for c in v.s.calls if c[0] == "GET" and c[1] == co.CHECKOUT]
    assert len(kinds) == 2
    pre, hdr = w[2][2]["json"], w[2][2]["headers"]
    total = f"{after['wysiwygOrderSummary']['totalEstimatedPrice']:.2f}"
    assert pre["cartId"] == cart and pre["customerId"] == "GID-TEST" and pre["orderTotal"] == total
    assert pre["fulfillmentDate"] == "10/31/2026" and pre["fulfillmentType"] == "DELIVERY"
    assert pre["storeId"] == int(s["storeId"]) and pre["source"] == "shop" and pre["environment"] == "PROD"
    assert pre["version"] == "1" and pre["subscriptionEnabled"] == 0
    t = pre["tenderAllocationSummary"][0]
    assert t["amount"] == total and t["paymentType"] == "CREDITCARD" and t["paymentSubType"] == "VISA"
    assert t["tokenNumber"] == "TOKEN-REDACTED" and t["flexInfo"] == "" and t["data"] == {}
    assert set(pre["data"]) == set(co.PREORDER_DATA_KEYS) and pre["data"]["isCobrandCCUsed"] == "false"
    assert hdr["Ocp-Apim-Subscription-Key"] == co.KEY_PREORDER and "Authorization" not in hdr
    place = w[3][2]
    assert place["params"] == {"storeId": s["storeId"], "deliveryZipCode": co.delivery_zip(s)}
    assert place["json"]["cartId"] == cart
    assert place["json"]["deliveryInfo"]["slotInfo"] == {"slotId": FIRST_SLOT}
    assert place["json"]["deliveryInfo"]["deliveryCharge"] == ""
    assert place["json"]["targetPreferences"] == {"isSCPEnabled": True}
    assert place["headers"]["Ocp-Apim-Subscription-Key"] == co.KEY_ORDER


def test_failed_preorder_stops_before_place_order():
    s = fx("checkout_summary.json")
    v = FakeVons(s, after_reserve=reserved(s, FIRST_SLOT))
    v.s.preorder = {"status": "failure", "message": "nope"}
    with pytest.raises(co.CheckoutError, match="pre-order payment"):
        run(v, CFG, place=True, yes=True)
    assert co.PLACE_ORDER not in [c[1] for c in v.s.writes()]


@pytest.mark.parametrize("resp", [{}, {"slots": {}}, {"slots": {"reservedSlot": {"slotId": "OTHER"}}}])
def test_unconfirmed_reservation_stops_before_tip_and_payment(resp):
    s = fx("checkout_summary.json")
    v = FakeVons(s, after_reserve=reserved(s, FIRST_SLOT))
    v.s.reserve_resp = resp
    with pytest.raises(co.CheckoutError, match="reservation not confirmed"):
        run(v, CFG, place=True, yes=True)
    assert [c[1] for c in v.s.writes()] == [f"{co.CHECKOUT}/slot/booking/{s['cartId']}/{FIRST_SLOT}"]


def test_reservation_order_id_logged(no_log):
    s = fx("checkout_summary.json")
    v = FakeVons(s, after_reserve=reserved(s, FIRST_SLOT))
    _, text = run(v, CFG, place=True, yes=True)
    assert "orderId ORD-1" in text and '"orderId": "ORD-1"' in no_log.read_text()


def test_zero_tip_sends_no_tip_call():
    s = fx("checkout_summary.json")
    v = FakeVons(s, after_reserve=reserved(s, FIRST_SLOT))
    run(v, {**CFG, "tip": 0}, place=True, yes=True)
    assert not [c for c in v.s.writes() if "/updateDriverTip/" in c[1]]


def test_cvv_confirmed_only_when_asked_and_never_printed(no_log):
    s = fx("checkout_summary.json")
    after = reserved(s, FIRST_SLOT)
    after["customerPreferences"]["fundsAllocation"]["tenderAllocationSummary"][0]["displayCVV"] = True
    v = FakeVons(s, after_reserve=after)
    _, text = run(v, CFG, place=True, yes=True, cvv_reader=lambda: FAKE_CVV)
    tok = [c for c in v.s.writes() if c[1] == co.TOKENIZE_CARD]
    assert len(tok) == 1
    assert tok[0][2]["json"]["cardholderVerification"] == {"ccCardVerifyNum": FAKE_CVV}
    assert FAKE_CVV not in text
    assert FAKE_CVV not in no_log.read_text()
    # CVV goes nowhere but the tokenize call
    assert all(FAKE_CVV not in json.dumps(c[2].get("json")) for c in v.s.writes() if c[1] != co.TOKENIZE_CARD)


def test_no_cvv_read_when_not_asked():
    s = fx("checkout_summary.json")
    v = FakeVons(s, after_reserve=reserved(s, FIRST_SLOT))

    def boom():
        raise AssertionError("CVV read without need")
    run(v, CFG, place=True, yes=True, cvv_reader=boom)


def test_refuses_when_total_jumps_after_reserving():
    s = fx("checkout_summary.json")
    after = reserved(s, FIRST_SLOT)
    after["wysiwygOrderSummary"]["totalEstimatedPrice"] += 20
    v = FakeVons(s, after_reserve=after)
    with pytest.raises(co.CheckoutError, match="total went up"):
        run(v, CFG, place=True, yes=True)
    assert co.PLACE_ORDER not in [c[1] for c in v.s.writes()]


def test_max_total_blocks():
    _, text = run(FakeVons(), {**CFG, "max_total": 10})
    assert "above max_total" in text


def test_parse_slots_one_hour_local_time():
    slots = co.parse_slots(fx("slots_2026-10-31.json"), "ONEHR")
    assert slots and all(s["slotType"] == "ONEHR" for s in slots)
    assert all((s["end"] - s["start"]).seconds == 3600 for s in slots)
    assert slots[0]["start"].tzinfo is not None and slots[0]["start"].hour == 6
    assert slots == sorted(slots, key=lambda s: s["start"])


def test_pick_slot_uses_ranker_scores_and_reasons():
    slots = co.parse_slots(fx("slots_2026-10-31.json"), "ONEHR")

    def cal(windows):  # calendar_slots.rank_windows shape: (window, score, reasons), best first
        return sorted([(w, w[0].hour, [f"h{w[0].hour}"]) for w in windows], key=lambda x: -x[1])
    slot, why = co.pick_slot(slots, cal)
    assert slot is slots[-1] and why == [f"h{slots[-1]['start'].hour}"]


def test_pick_slot_falls_back_to_earliest_when_calendar_fails():
    slots = co.parse_slots(fx("slots_2026-10-31.json"), "ONEHR")

    def broken(w):
        raise FileNotFoundError("no calendar token")
    msgs = []
    slot, why = co.pick_slot(slots, broken, log=msgs.append)
    assert "calendar ranking unavailable" in msgs[0]
    assert slot is min((x for x in slots if x["start"].hour >= 9), key=lambda x: x["start"])


def test_pick_slot_all_busy_is_an_error():
    slots = co.parse_slots(fx("slots_2026-10-31.json"), "ONEHR")
    with pytest.raises(co.CheckoutError):
        co.pick_slot(slots, lambda ws: [(w, -1000.0, ["busy"]) for w in ws])


def test_slot_override():
    _, text = run(FakeVons(), CFG, slot_index=2)
    assert "07:00 AM - 08:00 AM" in text and "chosen with --slot" in text
    with pytest.raises(co.CheckoutError):
        run(FakeVons(), CFG, slot_index=99)


def test_ensure_config_appends_and_keeps_other_keys(tmp_path):
    p = tmp_path / "delivery.yaml"
    p.write_text("slots:\n  earliest_hour: 9\n")
    assert co.ensure_config(p) is True
    data = yaml.safe_load(p.read_text())
    assert data["slots"] == {"earliest_hour": 9}
    assert data["checkout"]["tip"] == 4
    assert co.ensure_config(p) is False
    assert co.load_config(p)["tip"] == 4
    p.write_text(p.read_text().replace("  tip: 4 ", "  tip: 6 "))
    assert co.load_config(p)["tip"] == 6


def test_read_cvv(tmp_path):
    p = tmp_path / "secrets.yaml"
    p.write_text(f"card_cvv: '{FAKE_CVV}'\n")
    assert co.read_cvv(p) == FAKE_CVV
    p.write_text("card_cvv: ''\n")
    with pytest.raises(co.CheckoutError) as e:
        co.read_cvv(p)
    assert FAKE_CVV not in str(e.value)


def test_fixtures_hold_no_card_or_personal_data():
    text = "".join(f.read_text() for f in FIX.iterdir())
    assert "TOKEN-REDACTED" in text
    from vons import config
    email = config.get("account_email") or ""
    for bad in filter(None, ("@gmail.com", email, email.split("@")[0], config.get("zip"))):
        assert str(bad) not in text


# ---- unavailable items -> substitutes (VONS-t0nnub) -------------------------------------------

class FakeSubs:
    """Stand-in for vons.oos: items marked isOOS are out of stock; `doc` is the substitute (None = none)."""
    def __init__(self, v, doc):
        self.v, self.doc, self.swapped = v, doc, []

    def out_of_stock(self, cart):
        from vons.client import cart_items
        return [it for it in cart_items(cart) if it.get("isOOS")]

    def candidates(self, item, in_cart=(), n=5, log=print):
        return [(1.0, self.doc)] if self.doc else []

    def swap_qty(self, item, d):
        return 3

    def swap(self, v, item, d, qty=None):
        self.swapped.append((str(item["itemId"]), d["pid"], qty))
        v.oos_ids = tuple(i for i in v.oos_ids if i != str(item["itemId"]))


DOC = {"pid": "999", "name": "Good Sub 8 oz", "price": 2.5}


def oos_setup():
    from vons.client import cart_items
    v = FakeVons()
    bad = str(cart_items(v.cart())[0]["itemId"])
    v.oos_ids = (bad,)
    v.s.after_reserve = reserved(v.s.summary, FIRST_SLOT)
    return v, bad


def test_dry_run_proposes_swaps_and_changes_nothing():
    v, bad = oos_setup()
    subs = FakeSubs(v, DOC)
    res, text = run(v, CFG, subs=subs)
    assert res is None and subs.swapped == [] and v.removed == () and v.s.writes() == []
    assert f"would swap {bad}" in text and "999" in text and "Good Sub" in text
    assert "cart has unavailable items" not in text


def test_place_swaps_after_confirmation_then_places():
    v, bad = oos_setup()
    subs = FakeSubs(v, DOC)
    res, text = run(v, CFG, place=True, ask=lambda q: "place", subs=subs)
    assert subs.swapped == [(bad, "999", 3)]
    assert "Cart changed" in text and res["orderId"] == "123456789"


def test_declined_prompt_does_not_swap():
    v, bad = oos_setup()
    subs = FakeSubs(v, DOC)
    run(v, CFG, place=True, ask=lambda q: "no", subs=subs)
    assert subs.swapped == [] and v.removed == ()


def test_no_candidate_removes_the_item():
    v, bad = oos_setup()
    _, text = run(v, CFG, place=True, yes=True, subs=FakeSubs(v, None))
    assert [str(x) for x in v.removed] == [bad] and "no in-stock substitute" in text


def test_search_failure_refuses_without_changes():
    v, bad = oos_setup()
    subs = FakeSubs(v, DOC)
    subs.candidates = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("blocked"))
    with pytest.raises(co.CheckoutError, match="finding a substitute failed"):
        run(v, CFG, place=True, yes=True, subs=subs)
    assert v.s.writes() == [] and v.removed == ()


def test_list_slots_starts_today():
    import datetime as _dt
    asked = []

    class FakeApi:
        def slots(self, day):
            asked.append(day)
            return {}

        def sleep(self, s):
            pass
    co.list_slots(FakeApi(), days=2, today=_dt.date(2026, 11, 12))
    assert asked == [_dt.date(2026, 11, 12), _dt.date(2026, 11, 13)]
