"""vons/calendar_events.py with a fake Calendar API. No network."""
import json
from datetime import datetime, timedelta, timezone

from vons import calendar_events as ce
from vons import calendar_slots as cs

TZ = timezone(timedelta(hours=-8))
NOW = datetime(2026, 11, 4, 12, tzinfo=TZ)


def order(n="100000001", start="2026-11-05T10:00:00", end="2026-11-05T11:00:00", **kw):
    return {"orderNumber": n, "storeNumber": "2345", "serviceType": "DELIVERY", "isPastOrder": False,
            "event": "CREATED", "slotStartTimeLocal": start, "slotEndTimeLocal": end,
            "itemCount": 59, "orderTotal": "169.61", **kw}


class FakeApi:
    def __init__(self, events=()):
        self.events = {e["id"]: e for e in events}
        self.log, self.seq = [], 0

    def list_vons(self, time_min):
        return list(self.events.values())

    def insert(self, body):
        self.seq += 1
        e = {**body, "id": f"e{self.seq}"}
        self.events[e["id"]] = e
        self.log.append("insert")

    def patch(self, eid, body):
        self.events[eid].update(body)
        self.log.append("patch")

    def delete(self, eid):
        del self.events[eid]
        self.log.append("delete")


def sync(orders, api, **kw):
    return ce.sync(orders, api, now=NOW, out=lambda s: None, **kw)


def test_event_body_fields_and_no_secrets():
    b = ce.event_body(order(cardLast4="1234"))
    assert b["summary"] == "Vons delivery (#100000001)"
    assert b["start"]["dateTime"] == "2026-11-05T10:00:00" and b["end"]["dateTime"] == "2026-11-05T11:00:00"
    assert b["transparency"] == "transparent"
    assert b["extendedProperties"]["private"] == {"vons_source": "vonsapi", "vons_order": "100000001"}
    d = b["description"]
    assert "59 items" in d and "$169.61" in d and "....1234" in d and "100000001" in d and "vons.com" in d


def test_sync_is_idempotent():
    api = FakeApi()
    assert [a[0] for a in sync([order()], api)] == ["create"]
    assert sync([order()], api) == [] and api.log == ["insert"]
    assert len(api.events) == 1


def test_slot_change_moves_event():
    api = FakeApi()
    sync([order()], api)
    acts = sync([order(start="2026-11-06T14:00:00", end="2026-11-06T15:00:00")], api)
    assert [a[0] for a in acts] == ["update"]
    (e,) = api.events.values()
    assert e["start"]["dateTime"] == "2026-11-06T14:00:00" and len(api.events) == 1


def test_cancelled_order_removes_event():
    api = FakeApi()
    sync([order()], api)
    sync([order(event="CANCELLED")], api)
    assert api.events == {}


def test_vanished_upcoming_order_removed_but_fresh_event_kept():
    api = FakeApi()
    sync([order()], api)
    (e,) = api.events.values()
    e["updated"] = (NOW - timedelta(minutes=5)).isoformat()   # just created, API may lag
    assert sync([], api) == []
    e["updated"] = (NOW - timedelta(hours=2)).isoformat()
    assert [a[0] for a in sync([], api)] == ["delete"]


def test_past_orders_and_events_untouched():
    api = FakeApi()
    past = order("1", "2026-10-30T14:00:00", "2026-10-30T15:00:00", isPastOrder=True)
    assert sync([past], api) == []
    old = ce.event_body(past) | {"id": "old"}
    api.events["old"] = old
    assert sync([], api) == [] and "old" in api.events


def test_duplicate_events_collapsed():
    api = FakeApi()
    sync([order()], api)
    (e,) = api.events.values()
    api.events["dup"] = {**e, "id": "dup"}
    sync([order()], api)
    assert len(api.events) == 1


def test_dry_run_writes_nothing():
    api = FakeApi()
    assert [a[0] for a in sync([order()], api, dry_run=True)] == ["create"]
    assert api.log == []


def test_record_placed_creates_event_and_never_raises():
    from datetime import datetime as dt
    review = {"slot": {"start": dt(2099, 11, 5, 10, tzinfo=TZ), "end": dt(2099, 11, 5, 11, tzinfo=TZ)},
              "quantity": 59, "total": 169.61, "card": "AMEX ....1234 exp 12/30 (saved card)"}
    api = FakeApi()
    msgs = []
    ce.record_placed({"orderId": "100000001", "status": "PLACED"}, review, api=api, out=msgs.append)
    (e,) = api.events.values()
    assert e["summary"] == "Vons delivery (#100000001)" and "....1234" in e["description"]

    class Boom(FakeApi):
        def list_vons(self, t):
            raise RuntimeError("no token")
    ce.record_placed({"orderId": "1"}, review, api=Boom(), out=msgs.append)   # no raise
    assert any("could not add" in m for m in msgs)


def test_checkout_hook_called_after_place_only():
    import tests.test_checkout as tc
    called = []
    hook = lambda resp, rev, out=None: called.append((resp["orderId"], rev["total"]))
    tc.run(tc.FakeVons(), tc.CFG, on_placed=hook)           # dry run
    assert called == []
    s = tc.fx("checkout_summary.json")
    after = tc.reserved(s, tc.FIRST_SLOT)
    after["wysiwygOrderSummary"]["tipAmount"] = 5
    tc.run(tc.FakeVons(s, after_reserve=after), tc.CFG, place=True, yes=True, on_placed=hook)
    assert called and called[0][0] == "123456789"


def test_own_delivery_event_does_not_make_slot_busy():
    """Slot ranking skips transparent events; the body we create is transparent. And if one
    slipped through as busy, slot ranking would veto it, so the transparency is what matters."""
    body = ce.event_body(order())
    assert body["transparency"] == "transparent"
    # freeBusy response without the (transparent) delivery event => window stays free
    resp = {"calendars": {"primary": {"busy": []}}}
    busy = cs.parse_freebusy(resp)
    s = datetime(2026, 11, 5, 10, tzinfo=TZ)
    status, why = cs.classify((s, s + timedelta(hours=1)), busy, (), dict(cs.DEFAULTS), NOW)
    assert status == "free"
    assert cs.SCOPE.split()[0].endswith("calendar.readonly")   # slot picking keeps its readonly scope
