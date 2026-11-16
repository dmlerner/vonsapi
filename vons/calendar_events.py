"""Every Vons delivery goes on your primary Google Calendar (optional; needs calendar_slots.py's auth).

  venv/bin/python -m vons calendar-sync            # create/move/remove events to match the order API
  venv/bin/python -m vons calendar-sync --dry-run  # show what it would do

Idempotent: each event carries private extendedProperties {vons_source: vonsapi, vons_order: <n>},
so reruns never duplicate. A changed slot moves the event, a cancelled (or vanished) upcoming
order removes it. Events are `transparent` (show as free), so calendar_slots.py's slot ranking never
counts your own delivery as busy. Past events are never touched. No card number or CVV is ever
written; the description has only the last 4 digits of the card.

Auth: the token of calendar_slots.py (scopes calendar.readonly + calendar.events).
"""
import argparse
from datetime import datetime, timedelta, timezone

import requests

from . import calendar_slots as cs
from . import config

API = "https://www.googleapis.com/calendar/v3/calendars/{cal}/events"
TZ = config.get("timezone")
SOURCE = "vonsapi"
ORDER_URL = "https://www.vons.com/erums/order/edit/cart/{store}/{n}"
GRACE = timedelta(minutes=30)  # a just-created event may not be in the order list yet
CANCELLED = ("CANCEL",)


# ---- building events ---------------------------------------------------------------------

def _local(s):
    return s[:19]  # "2026-11-05T10:00:00", the order API's local wall time


def event_body(order):
    """Calendar event for one order-API record. Pure."""
    n = str(order["orderNumber"])
    store = order.get("storeNumber") or config.get("store_id") or ""
    lines = []
    if order.get("itemCount") is not None:
        lines.append(f"{order['itemCount']} items")
    if order.get("orderTotal") is not None:
        lines.append(f"total ${float(order['orderTotal']):.2f}")
    if order.get("cardLast4"):
        lines.append(f"card ....{str(order['cardLast4'])[-4:]}")
    desc = [f"Vons order #{n}", ", ".join(lines)] if lines else [f"Vons order #{n}"]
    desc.append(order.get("orderUrl") or ORDER_URL.format(store=store, n=n))
    return {
        "summary": f"Vons delivery (#{n})",
        "description": "\n".join(d for d in desc if d),
        "start": {"dateTime": _local(order["slotStartTimeLocal"]), "timeZone": TZ},
        "end": {"dateTime": _local(order["slotEndTimeLocal"]), "timeZone": TZ},
        "transparency": "transparent",   # free, so slot picking ignores it
        "reminders": {"useDefault": True},
        "extendedProperties": {"private": {"vons_source": SOURCE, "vons_order": n}},
    }


def order_from_placed(resp, review):
    """Order-API-shaped record from checkout's place response + review (None if no order number)."""
    o = resp.get("order") or resp
    n = o.get("orderId") or o.get("orderNumber")
    slot = review.get("slot")
    if not n or not slot:
        return None
    card = review.get("card") or ""
    last4 = card.split("....")[1][:4] if "...." in card else None
    return {"orderNumber": str(n), "storeNumber": None,
            "slotStartTimeLocal": slot["start"].replace(tzinfo=None).isoformat(timespec="seconds"),
            "slotEndTimeLocal": slot["end"].replace(tzinfo=None).isoformat(timespec="seconds"),
            "itemCount": review.get("quantity") or review.get("item_count"),
            "orderTotal": review.get("total"), "cardLast4": last4}


def is_upcoming(order, now):
    if order.get("serviceType") not in (None, "DELIVERY") or order.get("isPastOrder"):
        return False
    if not order.get("slotStartTimeLocal"):
        return False
    return datetime.fromisoformat(_local(order["slotEndTimeLocal"])) > now.replace(tzinfo=None)


def is_cancelled(order):
    text = " ".join([str(order.get("event", ""))] + [str(m) for m in order.get("message") or []]
                    + [str(order.get("displayStatus", ""))]).upper()
    return any(c in text for c in CANCELLED)


# ---- sync ---------------------------------------------------------------------------------

def _same(event, body):
    return (event.get("summary") == body["summary"] and event.get("description") == body["description"]
            and event.get("transparency") == "transparent"
            and _wall(event["start"]) == _wall(body["start"]) and _wall(event["end"]) == _wall(body["end"]))


def _wall(t):
    return (t.get("dateTime") or t.get("date") or "")[:19]


def plan(orders, events, now):
    """-> [(action, order_number, event_id|None, body|None)], action in create/update/delete.
    orders: order-API records; events: our existing vons events (any time)."""
    now_naive = now.replace(tzinfo=None)
    by_order = {}
    for e in events:
        n = ((e.get("extendedProperties") or {}).get("private") or {}).get("vons_order")
        if n:
            by_order.setdefault(n, []).append(e)
    acts, seen = [], set()
    for o in orders:
        n = str(o["orderNumber"])
        if not is_upcoming(o, now):
            continue
        seen.add(n)
        have = by_order.get(n, [])
        if is_cancelled(o):
            acts += [("delete", n, e["id"], None) for e in have]
            continue
        body = event_body(o)
        if not have:
            acts.append(("create", n, None, body))
            continue
        keep, dupes = have[0], have[1:]
        acts += [("delete", n, e["id"], None) for e in dupes]
        if not _same(keep, body):
            acts.append(("update", n, keep["id"], body))
    for n, evs in by_order.items():  # upcoming events whose order is gone
        if n in seen:
            continue
        for e in evs:
            if e.get("status") == "cancelled" or datetime.fromisoformat(_wall(e["end"])) <= now_naive:
                continue
            upd = e.get("updated")
            if upd and now - datetime.fromisoformat(upd.replace("Z", "+00:00")) < GRACE:
                continue
            acts.append(("delete", n, e["id"], None))
    return acts


class CalendarApi:
    """Thin Google Calendar v3 client (events.list/insert/patch/delete)."""

    def __init__(self, calendar_id="primary", session=None, token=cs.access_token):
        self.url = API.format(cal=calendar_id)
        self.s, self.token = session or requests.Session(), token

    def _call(self, method, url, **kw):
        r = self.s.request(method, url, headers={"Authorization": "Bearer " + self.token()}, timeout=30, **kw)
        r.raise_for_status()
        return r.json() if r.content else {}

    def list_vons(self, time_min):
        out, page = [], None
        while True:
            params = {"privateExtendedProperty": f"vons_source={SOURCE}", "timeMin": time_min.isoformat(),
                      "singleEvents": "true", "maxResults": 250, **({"pageToken": page} if page else {})}
            d = self._call("GET", self.url, params=params)
            out += d.get("items", [])
            page = d.get("nextPageToken")
            if not page:
                return out

    def insert(self, body):
        return self._call("POST", self.url, json=body)

    def patch(self, event_id, body):
        return self._call("PATCH", f"{self.url}/{event_id}", json=body)

    def delete(self, event_id):
        return self._call("DELETE", f"{self.url}/{event_id}")


def apply(api, actions, out=print):
    for action, n, eid, body in actions:
        if action == "create":
            api.insert(body)
        elif action == "update":
            api.patch(eid, body)
        else:
            api.delete(eid)
        out(f"  {action:6s} order #{n}" + (f"  {body['start']['dateTime']} - {body['end']['dateTime'][11:16]}" if body else ""))


def sync(orders, api, now=None, dry_run=False, out=print):
    """Make the calendar match `orders` (the order API's list). Returns the planned actions."""
    now = now or datetime.now(timezone.utc).astimezone()
    actions = plan(orders, api.list_vons(now - timedelta(days=1)), now)
    if not actions:
        out("calendar already matches the open orders")
    elif dry_run:
        for action, n, _, body in actions:
            out(f"  would {action} order #{n}" + (f"  {body['start']['dateTime']}" if body else ""))
    else:
        apply(api, actions, out)
    return actions


def record_placed(resp, review, api=None, out=print):
    """Called by checkout after a successful place: upsert that order's event. Never raises
    (the order is already placed); the cron `calendar-sync` repairs anything missed."""
    try:
        order = order_from_placed(resp, review)
        if not order:
            out("calendar: no order number in the response; calendar-sync will add it")
            return
        api = api or CalendarApi()
        sync([{**order, "serviceType": "DELIVERY"}], _OnlyThis(api, order["orderNumber"]), out=out)
    except Exception as e:  # noqa: BLE001
        out(f"calendar: could not add the delivery event ({e}); run `vons calendar-sync`")


class _OnlyThis:
    """Restricts a sync to one order so a single-order list can't delete the others."""

    def __init__(self, api, n):
        self.api, self.n = api, n

    def list_vons(self, time_min):
        return [e for e in self.api.list_vons(time_min)
                if e["extendedProperties"]["private"].get("vons_order") == self.n]

    def __getattr__(self, k):
        return getattr(self.api, k)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vons calendar-sync", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--auth-url", action="store_true", help="print the consent URL (calendar.readonly + events)")
    ap.add_argument("--exchange", help="redirect URL from the consent; saves the token")
    a = ap.parse_args(argv)
    if a.auth_url:
        print(cs.auth_url()); return
    if a.exchange:
        cs.exchange(a.exchange); print(f"saved {cs.TOKEN_FILE}"); return
    from .client import Vons
    sync(Vons().orders(), CalendarApi(), dry_run=a.dry_run)
