"""Checkout: delivery slot, tip, saved card, full review; places the order only on request.

    venv/bin/python -m vons checkout                 # dry run: cart, slots, chosen slot, review
    venv/bin/python -m vons checkout --slot 3        # use slot 3 of the list instead of the pick
    venv/bin/python -m vons checkout --place         # reserve slot, set tip, (CVV), review, confirm, place
    venv/bin/python -m vons checkout --place --yes   # same with no prompt (for an approved cron)

Default is a dry run: only GETs (checkout summary, slot list). Nothing is reserved, tipped or
placed. `--place` is the only path to a state-changing call.

Endpoints, read off the vons.com checkout app (erums/checkout main + lazy chunks) on 2026-10-29;
see docs/checkout-api.md. Reserve and tip work live. The pre-order payment + placeOrder flow is copied from the real
Android app's successful checkout (docs/captures); verified live 2026-11-04 (first real order placed with it).

Config: ~/.config/vons/delivery.yaml, key `checkout:` (other keys belong to other tools).
`tip` must be set (0 is fine) or `--place` refuses. CVV: ~/.config/vons/secrets.yaml `card_cvv`,
read only when Vons asks to confirm it (`displayCVV`), sent only to the card-tokenize endpoint,
never printed or logged.
"""
import argparse
import json
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import config
from .session import BASE

TZ = ZoneInfo(config.get("timezone"))
CONF = config.CONF
DELIVERY = CONF / "delivery.yaml"
SECRETS = CONF / "secrets.yaml"
LOG = CONF / "checkout.jsonl"

CHECKOUT = BASE + "/abs/pub/xapi/erums/checkoutservice/api/v1/checkout"
PLACE_ORDER = BASE + "/abs/pub/erums/orderservice/api/v2/orders/placeOrder"
PREORDER_PAYMENT = BASE + "/abs/int/ospg/payments/preorder/createPreOrderPayment"
TOKENIZE_CARD = BASE + "/abs/int/ospg/tokenvault/wallet/card/tokenize"
KEY_CHECKOUT = "0550188475574504983fa3949e886cd7"   # checkoutApiConfig.apimSubscriptionKeyValueXapi
KEY_ORDER = "095d5468d6eb4df0a2a522a2e55ac745"      # orderServiceApiConfig.apimSubscriptionKeyValue
KEY_PREORDER = "d0a399bb746a478597d91c4171228d44"   # createPreOrderPayment, from the app's capture
KEY_WALLET = "0fa1435d95894cb08e5461e86cc666fb"     # payments module, prod API_HEADERS_GET_V1

DEFAULT_CONFIG = """
# vons checkout (vons/checkout.py).
checkout:
  tip: 4          # driver tip in dollars (0 = no tip)
  slot_type: ONEHR   # ONEHR, TWOHR or FOURHR delivery windows
  days: 3            # days of slots to list, starting today (one GET per day)
  max_total:         # optional: refuse to place if the final total is above this
"""


class CheckoutError(Exception):
    pass


# ---- config ------------------------------------------------------------------------------

def ensure_config(path=DELIVERY):
    """Append a commented `checkout:` block to delivery.yaml if it has none. Never rewrites
    what's there (the `slots:` block belongs to vons/calendar_slots.py)."""
    path = Path(path)
    text = path.read_text() if path.exists() else ""
    if "checkout" in (yaml.safe_load(text) or {}):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + ("\n" if text else "") + DEFAULT_CONFIG.lstrip("\n"))
    return True


def load_config(path=DELIVERY):
    cfg = {"tip": 4, "slot_type": "ONEHR", "days": 3, "max_total": None}
    try:
        cfg.update((yaml.safe_load(Path(path).read_text()) or {}).get("checkout") or {})
    except FileNotFoundError:
        pass
    return cfg


def read_cvv(path=SECRETS):
    """The saved card's CVV. Only for the tokenize call; never print or log the result."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    cvv = str(data.get("card_cvv") or "").strip()
    if not cvv.isdigit() or len(cvv) not in (3, 4):
        raise CheckoutError(f"no usable card_cvv in {path}")
    return cvv


# ---- API -----------------------------------------------------------------------------------

class Api:
    """The checkout calls. `vons` is a vons.client.Vons (or a fake with .s, .token, .gid, .user).
    GETs are reads; every other method changes the cart/checkout or places the order."""

    def __init__(self, vons, sleep=time.sleep, h2_post=None):
        self.v = vons
        self.sleep = sleep
        self.h2_post = h2_post or _httpx_h2_post

    def _h(self, key=KEY_CHECKOUT, **extra):
        # driver-tip-enabled: the app sends it on every checkout call. Without it the summary says
        # isDriverTippingEnabled=false and updateDriverTip answers 412 "Driver Tipping is not enabled".
        return {"Authorization": "Bearer " + self.v.token, "Ocp-Apim-Subscription-Key": key,
                "accept": "application/json, text/plain, */*", "content-type": "application/json",
                "driver-tip-enabled": "true", "drivertiprounding": "true", **extra}

    def _json(self, r):
        r.raise_for_status()
        return r.json()

    # reads
    def cart(self):
        """The cart (quantities and prices per line; the checkout summary has names only)."""
        return self.v.cart()

    def summary(self):
        """Checkout summary: order summary (subtotal, tax, fees, tip), tender, reserved slot.
        Sent without the browser's `isAutoallocate` header, so it stays a plain read."""
        return self._json(self.v.s.get(CHECKOUT, headers=self._h(), timeout=30))

    def slots(self, day, slot_type=None):
        """Slots for one date (the API fills only the requested date)."""
        r = self.v.s.get(CHECKOUT + "/slots", headers=self._h(), timeout=30, params={
            "slotPlan": "STANDARD", "slotDate": day.isoformat(), "deliveryType": "ATTENDED",
            "serviceType": "DELIVERY", "sort": "START-TIME", "premium": "false"})
        return self._json(r)

    # writes (only reached through --place)
    def reserve(self, cart_id, slot_id, slot_info_request_id):
        body = {"slotInfoRequestId": slot_info_request_id} if slot_info_request_id else {}
        r = self.v.s.post(f"{CHECKOUT}/slot/booking/{cart_id}/{slot_id}", params={"deliveryType": "ATTENDED"},
                          json=body, headers=self._h(**{"X-API-VERSION": "2"}), timeout=30)
        return self._json(r)

    def set_tip(self, cart_id, amount):
        body = {"tipPercentage": "Other", "tipAmount": amount}
        return self._json(self.v.s.post(f"{CHECKOUT}/updateDriverTip/{cart_id}", json=body,
                                        headers=self._h(), timeout=30))

    def confirm_cvv(self, tender, cvv, holder_name, billing_zip):
        """The site's "Confirm CVV" form: re-verify the saved card. cvv never leaves this call."""
        u = self.v.user
        body = {"billingZip": billing_zip, "saveCardFlag": False, "cardHolderName": holder_name,
                "uid": u.get("UUID") or u.get("uuid"), "customerId": self.v.gid, "module": "Checkout",
                "banner": "vons", "tenderId": tender.get("tenderId") or tender.get("id"),
                "paymentInstrument": {"card": {"cardBrand": (tender.get("paymentSubType") or "").lower(),
                                               "ccAccountNum": tender.get("tokenNumber"),
                                               "ccExp": tender.get("expiryDate")}},
                "cardholderVerification": {"ccCardVerifyNum": cvv}}
        h = {"Authorization": "Bearer " + self.v.token, "Accept": "application/vnd.safeway.v1+json",
             "Content-Type": "application/vnd.safeway.v1+json", "x-swy-banner": "Vons",
             "x-swy-client-id": "web-portal", "x-swy-client-name": "web-portal",
             "x-swy-request-id": str(uuid.uuid4()), "x-swy-correlation-id": str(uuid.uuid4()),
             "storeId": str(u.get("shopStoreId", "")), "Ocp-Apim-Subscription-Key": KEY_WALLET,
             "platform": "web-portal", "issuer": "chase", "card_verification": "true", "gid": self.v.gid}
        r = self.v.s.post(TOKENIZE_CARD, json=body, headers=h, timeout=30)
        if r.status_code >= 400:  # don't let raise_for_status echo anything about the request
            raise CheckoutError(f"CVV confirmation failed: HTTP {r.status_code}")
        return True

    def preorder_payment(self, summary, slot, total):
        """Register the payment with PaymentService before placeOrder (the real app does; without it
        placeOrder gets 412 ORD-PMT-002). Exactly the app's call: no bearer, no cookies, just the apim
        key and three headers, so nothing here needs the emulator. Sent over HTTP/2 like the app
        (HTTP/1.1 is what Imperva drops for the wallet and search). Returns the response JSON."""
        body = preorder_payment_body(summary, slot, total, self.v.gid)
        h = {"Ocp-Apim-Subscription-Key": KEY_PREORDER, "banner": "vons", "platform": "android",
             "storeid": str(body["storeId"]), "content-type": "application/vnd.safeway.v1+json",
             "accept": "application/json"}
        return self._json(self.h2_post(PREORDER_PAYMENT, json=body, headers=h, timeout=30))

    def place(self, summary, slot_id):
        """placeOrder with the web-style headers (they got through to PaymentService on 2026-10-29,
        so the /abs/pub/erums path is not walled the way the wallet is) and the app's query/body."""
        body = place_order_body(summary, slot_id)
        fds = self.v.s.cookies.get("signifyd_sessionId") if hasattr(self.v.s, "cookies") else None
        h = self._h(KEY_ORDER, **{"Ocp-Apim-Trace": "true", "x-fds-id": fds or str(uuid.uuid4())})
        params = {"storeId": summary.get("storeId"), "deliveryZipCode": delivery_zip(summary)}
        return self._json(self.v.s.post(PLACE_ORDER, params=params, json=body, headers=h, timeout=60))


def _httpx_h2_post(url, json=None, headers=None, timeout=30):
    import httpx
    with httpx.Client(http2=True, timeout=timeout) as c:
        return c.post(url, json=json, headers=headers)


def delivery_zip(summary):
    return ((summary.get("orderDeliveryInformation") or {}).get("residentialAddress") or {}).get("zipCode")


PREORDER_DATA_KEYS = ("cobrandCCSavingAmount", "cobrandCCSavingPercent", "fdCustomerId", "isCobrandCCAddedToWallet",
                      "isCobrandCCEnrolled", "isCobrandCCUsed", "maxAllowedEBTCash", "maxAllowedSnapEBT",
                      "totalBannerCashAmount", "totalBannerCashAvailableAmount", "totalBannerCashDeltaAmount",
                      "totalBannerCashRefundAmount")


def preorder_payment_body(summary, slot, total, customer_id):
    """The app's createPreOrderPayment body (docs/captures/app-checkout-2026-10-29.redacted.json),
    built from the checkout summary. `total` is the current order total (after reserve + tip)."""
    funds = (summary.get("customerPreferences") or {}).get("fundsAllocation") or {}
    t = tender(summary)
    if not t:
        raise CheckoutError("no saved card allocated; cannot register the payment")
    amount = f"{float(total):.2f}"
    data = {k: "" if funds.get("data", {}).get(k) is None else str(funds["data"][k])
            for k in PREORDER_DATA_KEYS}
    start = slot["start"]
    return {"banner": "vons", "cartId": summary["cartId"], "customerId": customer_id,
            "data": data, "environment": "PROD", "fulfillmentDate": f"{start:%m/%d/%Y}",
            "fulfillmentType": (summary.get("serviceType") or "DELIVERY").upper(), "orderTotal": amount, "source": "shop",
            "storeId": int(summary["storeId"]), "subscriptionEnabled": 0,
            "tenderAllocationSummary": [{
                "amount": amount, "data": {}, "email": (summary.get("orderDeliveryInformation") or {}).get("email"),
                "expiryDate": t.get("expiryDate"), "flexInfo": "", "paymentSubType": t.get("paymentSubType"),
                "paymentType": t.get("paymentType"), "tokenNumber": t.get("tokenNumber")}],
            "version": "1"}


def place_order_body(summary, slot_id):
    """The app's placeOrder body: cartId, the slot (other deliveryInfo fields empty strings),
    targetPreferences.isSCPEnabled. Terms are added only when the summary asks for them."""
    body = {"cartId": summary["cartId"],
            "deliveryInfo": {"deliveryCharge": "", "deliveryDate": "", "deliveryType": "", "instructions": "",
                             "locationType": "", "orderCutOffTime": "", "slotInfo": {"slotId": slot_id}},
            "targetPreferences": {"isSCPEnabled": bool(summary.get("isSCPEnabled"))}}
    prefs = summary.get("customerPreferences") or {}
    if prefs.get("currentTermsAndCondition"):
        body["customerPreferences"] = {
            "termsChecked": prefs["currentTermsAndCondition"] == prefs.get("lastAgreedTermsAndCondition"),
            "termsCheckedVersionId": prefs["currentTermsAndCondition"]}
    return body


# ---- slots ---------------------------------------------------------------------------------

def parse_slots(resp, slot_type="ONEHR"):
    """-> [slot dict + start/end (tz-aware local)], earliest first, only slot_type windows."""
    out = []
    for day in resp.get("availableSlots") or []:
        for v in day.values():
            for s in v.get("slots") or []:
                if slot_type and s.get("slotType") != slot_type:
                    continue
                start = datetime.fromisoformat(s["displayStartTS"]).replace(tzinfo=TZ)
                end = datetime.fromisoformat(s["displayEndTS"]).replace(tzinfo=TZ)
                out.append({**s, "start": start, "end": end,
                            "slotInfoRequestId": resp.get("slotInfoRequestId")})
    return sorted(out, key=lambda s: s["start"])


def list_slots(api, days=3, slot_type="ONEHR", today=None, gap=2.0):
    """Slots for `days` days starting today (Vons lists only what is still bookable), one GET per day, spaced `gap` s."""
    today = today or datetime.now(TZ).date()
    out = []
    for i in range(days):
        if i:
            api.sleep(gap)
        out += parse_slots(api.slots(today + timedelta(days=i)), slot_type)
    return out


def default_ranker(windows, earliest_hour=9):
    """Fallback when vons.calendar_slots can't rank (not set up, no calendar token): the earliest
    window starting at or after earliest_hour, as (window, score, reasons) like rank_windows."""
    late = sorted(w for w in windows if w[0].hour >= earliest_hour)
    early = sorted(w for w in windows if w[0].hour < earliest_hour)
    return ([(w, 0.0, [f"earliest from {earliest_hour}:00 (calendar ranking unavailable)"]) for w in late]
            + [(w, -1.0, ["before 9:00 (calendar ranking unavailable)"]) for w in early])


def calendar_ranker(windows):
    from . import calendar_slots
    return calendar_slots.rank_windows(windows, now=datetime.now(TZ))


def pick_slot(slots, ranker=None, log=print):
    """-> (slot, reasons). ranker: [(start, end)] -> [(window, score, reasons)], best first
    (vons.calendar_slots.rank_windows). Falls back to the earliest slot if it fails."""
    if not slots:
        raise CheckoutError("no delivery slots available")
    windows = [(s["start"], s["end"]) for s in slots]
    try:
        ranked = (ranker or calendar_ranker)(windows)
    except Exception as e:  # calendar not authorized, network, module missing
        log(f"calendar ranking unavailable ({type(e).__name__}: {e}); using the earliest slot")
        ranked = default_ranker(windows)
    by_window = {(s["start"], s["end"]): s for s in slots}
    for item in ranked:
        w, score, reasons = _unpack(item)
        if w in by_window and (score is None or score > -1000):
            return by_window[w], list(reasons or [])
    raise CheckoutError("every slot conflicts with the calendar; pick one with --slot N")


def _unpack(item):
    if isinstance(item, dict):
        return (item["start"], item["end"]), item.get("score"), item.get("reasons", [])
    if len(item) == 2 and isinstance(item[0], datetime):
        return tuple(item), None, []
    return tuple(item[0]), item[1] if len(item) > 1 else None, item[2] if len(item) > 2 else []


# ---- review --------------------------------------------------------------------------------

def tender(summary):
    t = ((summary.get("customerPreferences") or {}).get("fundsAllocation") or {}).get("tenderAllocationSummary") or []
    return t[0] if t else None


def review(summary, slot, tip, reasons=(), cart=None):
    """The numbers the order would go through with, from the checkout summary plus the chosen
    slot and tip (before reserving, the summary has no delivery fee or tip yet)."""
    s = summary.get("wysiwygOrderSummary") or summary.get("orderSummary") or {}
    delivery = 0.0 if slot is None or slot.get("deliveryFeeWaived") else float(slot.get("deliveryCharge") or 0)
    fee = s.get("deliveryFee") or {}
    if fee.get("currentFee") is not None:  # after reserving, the server's own number wins
        delivery = float(fee["currentFee"])
    service = float((s.get("serviceFee") or {}).get("currentFee") or 0)
    tip_now = float(s.get("tipAmount") or 0)
    tip_requested = float(tip or 0)
    tip = tip_requested  # sent even when isDriverTippingEnabled is false (the app does; it works)
    base = float(s.get("totalEstimatedPrice") or 0)  # subtotal + tax (+ fees/tip already applied)
    extra = (0 if fee.get("currentFee") is not None else delivery) + (tip - tip_now)
    t = tender(summary) or {}
    from .client import cart_items
    items = cart_items(cart) if cart else summary.get("cartItems") or []
    return {"items": [(it.get("itemId"), it.get("qty"), it.get("name"), it.get("isAvailable", True) and not it.get("isOOS"),
                       it.get("totalPrice")) for it in items],
            "item_count": s.get("uniqueItemsCount", len(items)), "quantity": s.get("totalItemQuantity"),
            "subtotal": float(s.get("estimatedSubTotal") or 0), "savings": float(s.get("totalSavings") or 0),
            "tax": float((s.get("tax") or {}).get("total") or 0), "service_fee": service,
            "delivery_fee": delivery, "tip": tip, "tip_requested": tip_requested, "total": round(base + extra, 2),
            "slot": slot and {"id": slot["slotId"], "start": slot["start"], "end": slot["end"],
                              "type": slot.get("slotType"), "reasons": list(reasons)},
            "card": t and f"{t.get('paymentSubType') or t.get('paymentType')}"
                         + (f" ....{str(t['tokenNumber'])[-4:]}" if t.get("tokenNumber") else "")
                         + (f" exp {t['expiryDate']}" if t.get("expiryDate") else "") + " (saved card)",
            "cvv_required": bool(t.get("displayCVV")), "card_expired": bool(t.get("cardExpired")),
            "unallocated": float(((summary.get("customerPreferences") or {}).get("fundsAllocation") or {})
                                 .get("unallocatedAmount") or 0),
            "checkout_allowed": s.get("isCheckoutAllowed", True),
            "tipping_enabled": bool(summary.get("isDriverTippingEnabled")),
            "address": _address(summary)}


def _address(summary):
    a = (summary.get("orderDeliveryInformation") or {}).get("residentialAddress") or {}
    return ", ".join(x for x in (a.get("address1"), a.get("city"), a.get("zipCode")) if x)


def format_review(r):
    lines = [f"Items ({r['item_count']} lines, {r['quantity']} units):"]
    for bpn, q, name, ok, price in r["items"]:
        lines.append(f"  {bpn!s:>10}  {q if q is not None else '':>4} x {(name or '')[:58]:58s}"
                     + (f" ${price:7.2f}" if ok and price is not None else "")
                     + ("" if ok else "  [UNAVAILABLE]"))
    sl = r["slot"]
    if sl:
        lines.append(f"Slot:      {sl['start']:%a %b %d %I:%M %p} - {sl['end']:%I:%M %p}  ({sl['type']}, {sl['id']})")
        if sl["reasons"]:
            lines.append("           why: " + "; ".join(sl["reasons"]))
    else:
        lines.append("Slot:      none")
    lines.append(f"Deliver to: {r['address']}")
    lines.append(f"Payment:   {r['card'] or 'NONE ON FILE'}"
                 + ("  (Vons asks to confirm the CVV)" if r["cvv_required"] else "")
                 + ("  [CARD EXPIRED]" if r["card_expired"] else ""))
    lines += [f"Subtotal:  ${r['subtotal']:8.2f}   (savings ${r['savings']:.2f})",
              f"Tax:       ${r['tax']:8.2f}",
              f"Service:   ${r['service_fee']:8.2f}",
              f"Delivery:  ${r['delivery_fee']:8.2f}",
              f"Tip:       ${r['tip']:8.2f}" + ("" if r["tipping_enabled"] or not r["tip_requested"] else
                                                  "   (Vons flags tipping as off for this order; sent anyway, "
                                                  "as the app does)"),
              f"Total:     ${r['total']:8.2f}   (estimate; weighed items settle at delivery)"]
    return "\n".join(lines)


def problems(r, cfg):
    """Reasons not to place. Empty list = OK."""
    out = []
    if cfg.get("tip") is None:  # explicit `tip:` with no value
        out.append(f"tip is not set in {DELIVERY} (checkout: tip:)")
    if not r["slot"]:
        out.append("no slot chosen")
    if not r["card"]:
        out.append("no saved card allocated")
    if r["card_expired"]:
        out.append("saved card is expired")
    if r["unallocated"] > 0:
        out.append(f"${r['unallocated']:.2f} not covered by a payment method")
    if not r["checkout_allowed"]:
        out.append("Vons says checkout is not allowed (minimum basket?)")
    if any(not it[3] for it in r["items"]):
        out.append("cart has unavailable items (run `vons oos`)")
    if cfg.get("max_total") is not None and r["total"] > float(cfg["max_total"]):
        out.append(f"total ${r['total']:.2f} is above max_total ${float(cfg['max_total']):.2f}")
    return out


# ---- flow ----------------------------------------------------------------------------------

def plan_substitutes(cart, subs, out=print):
    """For each unavailable cart line: (item, best in-stock substitute doc or None, qty). Read-only
    (searches only). `subs` is vons.oos or a stand-in with out_of_stock/candidates/swap_qty."""
    from .client import cart_items
    in_cart = [it["itemId"] for it in cart_items(cart)]
    plan = []
    for item in subs.out_of_stock(cart):
        try:
            ranked = subs.candidates(item, in_cart, 1, log=out)
        except Exception as e:  # search wall, network
            raise CheckoutError(f"{item['itemId']} {item['name'][:40]} is unavailable and finding a "
                                f"substitute failed ({type(e).__name__}: {e}); run `vons oos`")
        d = ranked[0][1] if ranked else None
        plan.append((item, d, subs.swap_qty(item, d) if d else 0))
    return plan


def format_plan(plan, applied=False):
    verb = "swapped" if applied else "would swap"
    lines = []
    for item, d, qty in plan:
        old = f"{item['itemId']} {item.get('qty', 1):g} x {item['name'][:45]}"
        lines.append(f"  {verb} {old} -> {d['pid']} {qty} x {d['name'][:45]} (${d.get('price', 0):.2f})" if d
                     else f"  {'removed' if applied else 'would remove'} {old} (no in-stock substitute)")
    return "\n".join(lines)


def apply_plan(api, plan, subs):
    for item, d, qty in plan:
        if d:
            subs.swap(api.v, item, d, qty)  # adds the substitute, removes the original, remembers the pick
        else:
            api.v.remove(item["itemId"])
        _log({"step": "swap", "old": item["itemId"], "new": d and d["pid"], "qty": qty})


def run(api, cfg, place=False, yes=False, slot_index=None, ranker=None, out=print, ask=input,
        cvv_reader=read_cvv, today=None, subs=None, on_placed=None):
    """The whole flow. Dry run unless place=True. Returns the place-order response or None.
    Unavailable items are swapped for their top oos.py substitute (dry run: only proposed).
    on_placed(resp, review, out=) runs after a successful place (the calendar event); it must not raise."""
    if subs is None:
        from . import oos as subs
    summary = api.summary()
    cart = api.cart()
    plan = plan_substitutes(cart, subs, out) if subs.out_of_stock(cart) else []
    slots = list_slots(api, cfg.get("days") or 3, cfg.get("slot_type") or "ONEHR", today=today)
    out(f"{len(slots)} {cfg.get('slot_type') or 'ONEHR'} slots:")
    for i, s in enumerate(slots, 1):
        fee = "free" if s.get("deliveryFeeWaived") else f"${s.get('deliveryCharge', 0):.2f}"
        out(f"  {i:>3}  {s['start']:%a %m/%d %I:%M %p} - {s['end']:%I:%M %p}  {fee}")
    if slot_index:
        if not 1 <= slot_index <= len(slots):
            raise CheckoutError(f"--slot {slot_index}: only {len(slots)} slots")
        slot, reasons = slots[slot_index - 1], ["chosen with --slot"]
    else:
        slot, reasons = pick_slot(slots, ranker, log=out)
    r = review(summary, slot, cfg.get("tip"), reasons, cart)
    out("")
    out(format_review(r))
    bad = [p for p in problems(r, cfg) if not (plan and p.startswith("cart has unavailable"))]
    if plan:
        out("\nUnavailable items, proposed substitutes (applied only on --place, after you confirm):")
        out(format_plan(plan))
    for p in bad:
        out(f"  !! {p}")
    if not place:
        out("\nDry run: nothing swapped, reserved, tipped or placed. Add --place to order.")
        return None
    if bad:
        raise CheckoutError("not placing: " + "; ".join(bad))
    if not yes:
        if ask(f"\nPlace this order for about ${r['total']:.2f}? Type 'place' to confirm: ").strip() != "place":
            out("Not placed.")
            return None
    if plan:
        apply_plan(api, plan, subs)
        out("Cart changed:\n" + format_plan(plan, applied=True))
        summary, cart = api.summary(), api.cart()
        r2 = review(summary, slot, cfg.get("tip"), reasons, cart)
        bad = problems(r2, cfg)
        if r2["total"] > r["total"] + 2:
            bad.append(f"total ${r2['total']:.2f} after swapping is more than $2 above the reviewed ${r['total']:.2f}")
        if bad:
            raise CheckoutError("not placing after swapping substitutes: " + "; ".join(bad))
        r = r2
    _log({"step": "reserve", "slot": slot["slotId"], "cart": summary["cartId"]})
    booked = api.reserve(summary["cartId"], slot["slotId"], slot.get("slotInfoRequestId"))
    got = (((booked or {}).get("slots") or {}).get("reservedSlot") or {}).get("slotId")
    _log({"step": "reserved", "slot": got, "orderId": (booked or {}).get("orderId"),
          "orderVersion": (booked or {}).get("orderVersion")})
    out(f"Reserved {got} (orderId {(booked or {}).get('orderId')}, version {(booked or {}).get('orderVersion')})")
    if got != slot["slotId"]:  # the summary never shows the reservation; the reserve response does
        raise CheckoutError(f"reservation not confirmed: reserve response says slot {got}, wanted {slot['slotId']}")
    tip = float(cfg["tip"])
    if tip:
        _log({"step": "tip", "amount": tip, "tipping_enabled": bool(summary.get("isDriverTippingEnabled"))})
        tip_resp = api.set_tip(summary["cartId"], tip)
        _log({"step": "tip_response", "response": _brief(tip_resp)})
        out(f"Tip ${tip:.2f} sent (isDriverTippingEnabled={bool(summary.get('isDriverTippingEnabled'))}): "
            f"{_brief(tip_resp)}")
    summary = api.summary()
    t = tender(summary) or {}
    if t.get("displayCVV"):  # not seen live; the app never needed it. Kept in case Vons demands it.
        _log({"step": "confirm_cvv"})
        info = summary.get("orderDeliveryInformation") or {}
        api.confirm_cvv(t, cvv_reader(), f"{info.get('firstName', '')} {info.get('lastName', '')}".strip(),
                        (info.get("residentialAddress") or {}).get("zipCode"))
        summary = api.summary()
    final = review(summary, slot, cfg["tip"], reasons, cart)
    out("\nAfter reserving:")
    out(format_review(final))
    bad = problems(final, cfg)
    if final["total"] > r["total"] + 2:
        bad.append(f"total went up from ${r['total']:.2f} to ${final['total']:.2f} after reserving")
    if bad:
        raise CheckoutError("not placing (slot stays reserved; it expires on its own): " + "; ".join(bad))
    pre = api.preorder_payment(summary, slot, final["total"])
    _log({"step": "preorder_payment", "total": final["total"], "response": _brief(pre)})
    if str(pre.get("status")).lower() != "success":
        raise CheckoutError(f"pre-order payment was not accepted, not placing: {_brief(pre)}")
    out(f"Payment pre-registered (preOrderReferenceId {pre.get('preOrderReferenceId')}).")
    _log({"step": "place", "cart": summary["cartId"], "total": final["total"]})
    resp = api.place(summary, slot["slotId"])
    if "ORD-PMT" in str(resp.get("errorCode") or ""):
        raise CheckoutError(f"payment problem placing the order: {resp.get('errorCode')} {resp.get('message', '')}")
    _log({"step": "placed", "response": {k: (resp.get("order") or resp).get(k)
                                         for k in ("orderId", "orderNumber", "status", "totalAmount", "errorCode")}})
    o = resp.get("order") or resp
    slot_info = (o.get("deliveryInfo") or {}).get("slotInfo") or {}
    out(f"\nPlaced: order {o.get('orderId') or o.get('orderNumber')} ({o.get('status')}), "
        f"${o.get('totalAmount')}, {slot_info.get('displayStartTS', '')} - {slot_info.get('displayEndTS', '')}")
    if on_placed:
        on_placed(resp, final, out=out)
    return resp


def _brief(resp):
    """A response reduced to short scalar fields, safe to print and log."""
    if not isinstance(resp, dict):
        return str(resp)[:200]
    return {k: v for k, v in resp.items() if isinstance(v, (str, int, float, bool)) and len(str(v)) < 200}


def _log(rec):
    try:
        with open(LOG, "a") as f:
            f.write(json.dumps({"ts": datetime.now(TZ).isoformat(timespec="seconds"), **rec}) + "\n")
    except OSError:
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vons checkout", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--place", action="store_true", help="actually reserve, tip and place the order")
    ap.add_argument("--yes", action="store_true", help="with --place: no confirmation prompt")
    ap.add_argument("--slot", type=int, metavar="N", help="use slot N of the list instead of the pick")
    ap.add_argument("--days", type=int, help="days of slots to list (default from delivery.yaml, 3)")
    a = ap.parse_args(argv)
    if a.yes and not a.place:
        ap.error("--yes only makes sense with --place")
    if ensure_config():
        print(f"wrote a default checkout: block to {DELIVERY}; set tip there before --place")
    cfg = load_config()
    if a.days:
        cfg["days"] = a.days
    from .calendar_events import record_placed
    from .client import Vons
    try:
        run(Api(Vons()), cfg, place=a.place, yes=a.yes, slot_index=a.slot, on_placed=record_placed)
    except CheckoutError as e:
        print(f"checkout: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
