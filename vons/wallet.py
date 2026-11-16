"""Vons wallet (saved payment methods): list, add a card, set the default.

    venv/bin/python -m vons payment list
    venv/bin/python -m vons payment add [--yes]         # card from config.yaml `card_file`
    venv/bin/python -m vons payment default LAST4       # check LAST4 is the default (Vons makes a newly added card the default)

The card number and security code are read from the card file, encrypted in-process with Chase
Paymentech's page-encryption script (PIE, the same script vons.com loads in the browser; run under
node), and sent only to the wallet's tokenize endpoint. Neither is ever printed or logged; the
output shows the last 4 only. See docs/checkout-api.md ("Wallet").
"""
import json
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import yaml

from . import config
from .checkout import KEY_WALLET, TOKENIZE_CARD, CheckoutError
from .session import BASE

CARD_FILE = config.path("card_file")  # yaml: number, expiry, cvv, name_on_card, billing_zip, network
WALLET = BASE + "/abs/int/ospg/tokenvault/v4/wallet/customers"
PIE_BASE = "https://safetechpageencryption.chasepaymentech.com/pie/v1"
PIE_SUBSCRIBER, PIE_FORMAT = "100000000309", "64"
CONTEXT = "SHOP"

# Runs the PIE scripts' ProtectPANandCVV exactly as vons.com does. Input JSON on stdin
# {scripts, pan, cvv}; output JSON [encPan, encCvv, integrity]. Nothing is printed otherwise.
NODE_PIE = r"""
let s=''; process.stdin.on('data',d=>s+=d).on('end',()=>{
  const i=JSON.parse(s); const window=globalThis; globalThis.window=globalThis;
  (0,eval)(i.scripts);
  const ok=ValidatePANChecksum(i.pan);
  const r=ProtectPANandCVV(i.pan,i.cvv,!ok,!ok);
  process.stdout.write(JSON.stringify(r));
});
"""


def load_card(path=CARD_FILE):
    d = yaml.safe_load(Path(path).read_text())
    return {"pan": "".join(c for c in str(d["number"]) if c.isdigit()), "cvv": str(d["cvv"]),
            "expiry": str(d["expiry"]), "name": d["name_on_card"], "zip": str(d["billing_zip"]),
            "network": str(d.get("network", "")).lower()}


def brand(pan, network=""):
    if network in ("amex", "american express"):
        return "amex"
    return "amex" if pan[:2] in ("34", "37") else "visa" if pan[0] == "4" else \
        "mastercard" if pan[0] == "5" else "discover"


def pie_encrypt(pan, cvv, fetch=None):
    """[encrypted PAN, encrypted CVV, integrity check] from Chase's PIE script, run under node."""
    fetch = fetch or (lambda u: httpx.get(u, timeout=30).raise_for_status().text)
    scripts = fetch(f"{PIE_BASE}/{PIE_FORMAT}{PIE_SUBSCRIBER}/getkey.js") + "\n" + fetch(PIE_BASE + "/encryption.js")
    p = subprocess.run(["node", "-e", NODE_PIE], input=json.dumps({"scripts": scripts, "pan": pan, "cvv": cvv}),
                       capture_output=True, text=True, timeout=60)
    if p.returncode or not p.stdout.strip() or p.stdout.strip() == "null":
        raise CheckoutError("card encryption failed (node PIE script)")
    return json.loads(p.stdout)


def tokenize_body(vons, card, enc, context=CONTEXT):
    """The site's add-card body (wallet 'Add card details'): encrypted PAN + CVV, saveCardFlag true."""
    u = vons.user
    return {"pageEncryption": {"pieSubscriberID": PIE_SUBSCRIBER, "pieFormatID": PIE_FORMAT,
                               "pieIntegrityCheck": enc[2], "pieMode": "EFPE"},
            "cardholderVerification": {"ccCardVerifyNum": enc[1]},
            "paymentInstrument": {"card": {"cardBrand": brand(card["pan"], card["network"]),
                                           "ccAccountNum": enc[0], "ccExp": card["expiry"]}},
            "billingZip": card["zip"], "cardHolderName": card["name"].title(), "saveCardFlag": "true",
            "uid": u.get("UUID") or u.get("uuid"), "customerId": vons.gid, "module": context,
            "banner": "vons"}


class Wallet:
    def __init__(self, vons, send=None):
        self.v = vons
        self.send = send or self._send

    def _h(self, **extra):
        h = {"Authorization": "Bearer " + self.v.token, "Accept": "application/vnd.safeway.v1+json",
             "Content-Type": "application/vnd.safeway.v1+json", "x-swy-banner": "Vons",
             "x-swy-client-id": "web-portal", "x-swy-client-name": "web-portal",
             "x-swy-request-id": str(uuid.uuid4()), "x-swy-correlation-id": "test test",
             "storeId": str(self.v.store), "Ocp-Apim-Subscription-Key": KEY_WALLET, "platform": "web-portal"}
        h.update(extra)
        return h

    def _send(self, method, url, json=None, headers=None):
        # The browser session's cookies over HTTP/1.1, like checkout's CVV tokenize. Without the cookies
        # (plain HTTP/2) Imperva answers the add-card POST with a 403 block page; the list works either way.
        return self.v.s.request(method, url, json=json, headers=headers, timeout=30)

    def list(self, fulfillment_date="01/01/2030"):
        """Saved methods. The site reads them with a POST (checkout flow); the date only has to parse."""
        r = self.send("POST", f"{WALLET}/{self.v.gid}/payment-methods?paymentMethodContext={CONTEXT}"
                              f"&fulfillmentDate={fulfillment_date}", json={"fulfillmentType": "DELIVERY", "orderTotal": 100,
                              "address": {"zipCode": self.v.zip}}, headers=self._h())
        if r.status_code >= 400:
            raise CheckoutError(f"wallet list failed: HTTP {r.status_code}")
        return r.json().get("paymentMethods", [])

    def add(self, card, fetch=None):
        """Save `card` (dict from load_card). Returns the response JSON (masked number only)."""
        body = tokenize_body(self.v, card, pie_encrypt(card["pan"], card["cvv"], fetch))
        r = self.send("POST", TOKENIZE_CARD, json=body,
                      headers=self._h(issuer="chase", gid=self.v.gid))
        if r.status_code >= 400:  # never echo the request
            raise CheckoutError(f"add card failed: HTTP {r.status_code} {_err(r)}")
        return r.json()


def _err(r):
    if "json" not in r.headers.get("content-type", ""):
        return f"({r.headers.get('content-type')}) {r.text[:200]!r}"
    try:
        d = r.json()
        return str({k: d[k] for k in ("code", "errorCode", "message", "errorMessage") if k in d})
    except Exception:
        return ""


def show(methods):
    for m in methods:
        flags = " ".join(f for f in ("DEFAULT" if m.get("defaultAccount") else "",
                                     "expired" if m.get("cardExpired") else "",
                                     "needs-CVV" if m.get("displayCVV") else "") if f)
        print(f"  {m.get('cardType') or m.get('type'):10s} ....{m.get('maskedNumber')}  exp {m.get('expiryDate')}  "
              f"{m.get('holderName')}  {flags}")


def main(argv=None):
    import argparse
    from .client import Vons
    ap = argparse.ArgumentParser(prog="vons payment")
    ap.add_argument("action", choices=["list", "add", "default"])
    ap.add_argument("last4", nargs="?")
    ap.add_argument("--card-file", default=str(CARD_FILE))
    a = ap.parse_args(argv)
    w = Wallet(Vons())
    if a.action == "list":
        show(w.list())
    elif a.action == "add":
        card = load_card(a.card_file)
        have = [m for m in w.list() if m.get("maskedNumber") == card["pan"][-4:]]
        if have:
            print(f"card ....{card['pan'][-4:]} is already in the wallet"); show(have); return
        r = w.add(card)
        print(f"added card ....{card['pan'][-4:]}")
        show(w.list())
    else:
        if not a.last4:
            ap.error("default needs LAST4")
        methods = w.list()
        pick = [m for m in methods if m.get("maskedNumber") == a.last4]
        if not pick:
            sys.exit(f"no saved card ending {a.last4}")
        show(methods)
        if not pick[0].get("defaultAccount"):
            # Vons makes a newly saved card the default; the checkout/wallet JS has no separate setter.
            sys.exit(f"card ....{a.last4} is not the default, and no set-default endpoint is known "
                     "(the website's wallet page is behind an Imperva challenge). Re-adding is the only route.")
        print(f"....{a.last4} is the default")


if __name__ == "__main__":
    main()
