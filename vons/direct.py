"""Proof of concept: product search with no app, by speaking like the Vons Android app.

Found 2026-10-29 by intercepting the app (mitmproxy, CA in the emulator's system store):
the app calls the very same `pgmsearch/v1/search/products` endpoint that hangs for scripts.
What gets it through Imperva:

- **HTTP/2.** Over HTTP/1.1 (`requests`) the request is dropped every time, even with the app's
  exact headers. The app's OkHttp speaks HTTP/2.
- **The app's headers and query string.** Its own apim key, `user-agent: okhttp/4.12.0`,
  `accept-encoding: gzip` and its swy_* headers. The bot token (`x-d-token`) and the Okta access
  token were not needed in the tests.
- **A good window.** Even with all of the above, the drop comes and goes: some minutes every
  request answers in ~1 s, other minutes every request hangs. So `search()` retries.

Usage: venv/bin/python -m vons.direct fage 2% greek yogurt [--add N] [--pick K]
"""
import argparse
import random
import time
import uuid
from functools import lru_cache
from urllib.parse import quote, urlencode

import httpx

from . import config

SEARCH = "https://www.vons.com/abs/pub/xapi/pgmsearch/v1/search/products"
APP_KEY_SEARCH = "a3a9feaeeaef49f0bf5c191f95c74093"  # from the app's traffic (2026.38.0); may rotate
# The app's own headers and query, as captured, minus its two tokens (x-d-token, x-access-token).
# Trimming further to just key + user-agent + accept-encoding was dropped again, so keep them all.
APP_HEADERS = {
    "banner": "vons", "appversion": "2026.38.0", "platform": "android", "storeid": None,
    "x-swy_banner": "vons", "swy_api_key": "0fdb13ac50972b700f8a9e352d8ea123414ae1f1.safeway.j4u.android",
    "swy_timestamp": None, "accept": "application/json",
    "x-swy_api_key": "0fdb13ac50972b700f8a9e352d8ea123414ae1f1.vons.j4u.android",
    "enablenewflexuma": "true", "ocp-apim-subscription-key": APP_KEY_SEARCH,
    "x-sid": None, "content-type": "application/json",
    "accept-encoding": "gzip", "user-agent": "okhttp/4.12.0"}
APP_PARAMS = [
    ("url", "https://www.vons.com"), ("request-id", None), ("search-uid", None), ("storeid", None),
    ("pageurl", "https://www.vons.com"), ("pagename", "search"), ("search-type", "keyword"),
    ("featured", "true"), ("sort", ""), ("zipcode", None), ("timezone", None),
    ("visitorId", None), ("widget-id", ""), ("facet", "true"),
    ("pgm", "merch-banner,dynamic-tiles"), ("availabilityCheck", "true"), ("dvid", "app"), ("q", None),
    ("banner", "vons"), ("includeOffer", "true"), ("isSellerCarouselMarketplaceItem", "only"),
    ("featuredsessionid", ""), ("wineshopstoreid", None), ("wineshopwidgetid", ""),
    ("user_id", None), ("userid", None), ("pp", "true"), ("channel", "delivery"),
    ("start", "0"), ("variant", "ACIP226468_a,ACIP466747_a"), ("rows", None),
    ("uuid", None)]


@lru_cache(maxsize=None)
def _ids():
    """Your store/ZIP/app ids from config.yaml; unset app ids get a random value (stable for this run)."""
    c = config.load()
    return {"storeid": config.require("store_id"), "zipcode": config.require("zip"), "timezone": c["timezone"],
            "visitorId": c["app_visitor_id"] or str(uuid.uuid4()), "uuid": c["app_uuid"] or str(uuid.uuid4()),
            "wineshopstoreid": str(c["wineshop_store_id"] or ""),
            "user_id": str(c["app_user_id"] or ""), "userid": str(c["app_user_id"] or ""),
            "x-sid": c["app_sid"] or f"|MCMID|{random.randrange(10**37, 10**38)}|"}


def _request(q, rows):
    now = int(time.time() * 1000)
    fill = {"request-id": str(now), "search-uid": f"uid=dacae12aee4f4f71:v=2026.38.0:ts={now}:hc=2",
            "q": q, "rows": str(rows), **_ids()}
    query = urlencode([(k, fill.get(k, v)) for k, v in APP_PARAMS], quote_via=quote)  # %20, like OkHttp
    ids = _ids()
    headers = {k: (str(now) if k == "swy_timestamp" else ids.get(k, v)) for k, v in APP_HEADERS.items()}
    return SEARCH + "?" + query, headers


class SearchBlocked(Exception):
    pass


def search(q, rows=10, tries=6, timeout=10, wait=30, log=print):
    """[doc] for q, straight from the API. Each doc has pid (the cart's itemId), name, price.
    Store, zip and app ids come from config.yaml (vons/config.py)."""
    for i in range(tries):
        url, headers = _request(q, rows)
        try:
            with httpx.Client(http2=True, timeout=timeout) as c:  # fresh connection each try
                r = c.get(url, headers=headers)
            r.raise_for_status()
            return r.json()["primaryProducts"]["response"]["docs"]
        except (KeyError, TypeError, ValueError) as e:   # 200 with no result list: seen once, fine on retry
            log(f"try {i + 1}/{tries}: reply without search results ({e!r})"
                + (", retrying in 3 s" if i + 1 < tries else ""))
            if i + 1 < tries:
                time.sleep(3)
        except httpx.TimeoutException:
            log(f"try {i + 1}/{tries}: dropped (no reply in {timeout} s)"
                + (f", retrying in {wait} s" if i + 1 < tries else ""))
            if i + 1 < tries:
                time.sleep(wait)
    raise SearchBlocked(f"search dropped {tries} times in a row")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("query", nargs="+")
    ap.add_argument("--add", type=int, metavar="QTY", help="put result --pick into the cart at this quantity")
    ap.add_argument("--pick", type=int, default=1, metavar="K", help="which result to add (1-based)")
    a = ap.parse_args()
    docs = search(" ".join(a.query))
    for i, d in enumerate(docs, 1):
        print(f"{i:3}  {d['pid']:>10}  ${d.get('price', 0):>6}  {d['name']}")
    if a.add:
        from .client import Vons, cart_items
        d = docs[a.pick - 1]
        v = Vons()
        cart = v.set_qty(d["pid"], a.add)
        line = next((it for it in cart_items(cart) if str(it.get("itemId")) == str(d["pid"])), None)
        print(f"cart: {d['name']} x{line['qty']}" if line
              else f"added {d['pid']}, but it is not in the returned cart")


if __name__ == "__main__":
    main()
