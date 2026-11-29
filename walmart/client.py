"""walmart.com client: cart, add/remove, search, slots, item lookup. All calls go through the in-page
transport (walmart/transport.py). Parsing lives in walmart/parse.py (pure functions, unit tested).

Orchestra GraphQL (persisted queries, hashes in OPS below, override/refresh via ops.json):
    GET  /orchestra/{home|cartxo}/graphql/<op>/<sha256>?variables=<json>
    POST /orchestra/{home|cartxo}/graphql/<op>/<sha256>   {"variables": {...}}
Search is the server-rendered /search?q=... page; its __NEXT_DATA__ holds the items.
"""
import json
import secrets
import urllib.parse
from importlib import resources

from . import parse
from .transport import CONF, Blocked, Transport, start_cooldown  # noqa: F401  (Blocked re-exported)

# op -> (graphql surface, sha256). Hashes rotate with site deploys; `walmart refresh-ops` re-learns
# them into CONF/ops.json, which wins over these defaults (captured 2026-11-15).
OPS = {
    "getCart": ("home", "32916edc957f7da0d7670308d81873169b7e2ba44d8c708cdafa4322b9ea88ac"),
    "updateItems": ("cartxo", "b30082a02ec068e0351926fabd248b52f51b18e4d66d3205900ad3959fee6360"),
    "getSlots": ("cartxo", "439ba3e04fdfda26874c6bfafbf301e684b674d819a4c7d9b03e0c348d9cdf18"),
    "MergeAndGetCart": ("cartxo", "9265a26529023e761a444ea0e2fe12563482b99ba9e28dc2ff79802f86e5552d"),
    "PostCartLoadPage": ("home", "d4c303a597625c8a74a477263a84e2d32e4014f4a8f6d3687001d160d2270bb2"),
    "getHeartedItems": ("home", "772115dadcbd33291ca5b094ea2ce3c626b24c822a5a7ff4e04975a9793c5444"),
    "getSFL": ("cartxo", "489d56c88fda28cc7e64d002c01e936a12d5fc6f06de4fcf4f1accc136cc33d0"),
}
MUTATIONS = {"updateItems", "MergeAndGetCart"}
PLATFORM_VERSION = "usweb-1.326.7-9a0c1c5471c678e0566691ed2c3502439fa0a7b3-O61131r"
OFFERS = CONF / "offers.json"      # usItemId -> {offerId, name}: updateItems needs the offerId
OPS_FILE = CONF / "ops.json"


class WalmartError(Exception):
    pass


def gqlvars():
    return json.loads(resources.files("walmart").joinpath("gqlvars.json").read_text())


def load_ops(path=None):
    """(ops table, platform version): code defaults overlaid with ops.json."""
    ops, ver = dict(OPS), PLATFORM_VERSION
    try:
        o = json.loads((path or OPS_FILE).read_text())
        for k, v in o.get("ops", {}).items():
            ops[k] = tuple(v)
        ver = o.get("platform_version") or ver
    except (OSError, ValueError):
        pass
    return ops, ver


def gql_headers(op, surface, page="/cart", platform_version=PLATFORM_VERSION):
    cid = secrets.token_urlsafe(27)[:36]
    verb = "mutation" if op in MUTATIONS else "query"
    return {"accept": "application/json", "content-type": "application/json", "tenant-id": "elh9ie",
            "wm_mp": "true", "x-apollo-operation-name": op, "x-o-bu": "WALMART-US", "x-o-mart": "B2C",
            "x-o-platform": "rweb", "x-o-platform-version": platform_version, "x-o-segment": "oaoh",
            "x-o-ccm": "server", "x-o-gql-query": f"{verb} {op}", "x-o-correlation-id": cid,
            "wm_qos.correlation_id": cid, "wm_page_url": "https://www.walmart.com" + page}


def _load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


class Walmart:
    def __init__(self, transport=None, log=print):
        self.t = transport or Transport(log=lambda *a: None)
        self.log = log
        self._cart_id = None

    # ---- GraphQL ---------------------------------------------------------------------------------

    def gql(self, op, variables, _retried=False):
        ops, ver = load_ops()
        surface, sha = ops[op]
        path = f"/orchestra/{surface}/graphql/{op}/{sha}"
        hdr = gql_headers(op, surface, platform_version=ver)
        if op in MUTATIONS:
            status, text = self.t.request(path, "POST", hdr, json.dumps({"variables": variables}))
        else:
            status, text = self.t.request(path + "?variables=" + urllib.parse.quote(json.dumps(variables, separators=(",", ":"))),
                                          "GET", hdr)
        try:
            r = json.loads(text)
        except ValueError:
            raise WalmartError(f"{op}: HTTP {status}, not JSON: {text[:150]!r}")
        errs = r.get("errors") or []
        if any("PersistedQueryNotFound" in json.dumps(e) for e in errs):
            if _retried:
                raise WalmartError(f"{op}: persisted query hash is stale even after refresh-ops")
            from . import ops as opsmod
            opsmod.refresh(self)
            return self.gql(op, variables, _retried=True)
        if errs and not r.get("data"):
            raise WalmartError(f"{op}: {json.dumps(errs)[:300]}")
        return r

    # ---- cart --------------------------------------------------------------------------------------

    def cart(self):
        v = gqlvars()["getCart"]
        r = self.gql("getCart", v)
        c = parse.parse_cart(r)
        self._cart_id = c["id"]
        self._remember(c["items"])
        return c

    def _remember(self, items):
        offers = _load(OFFERS)
        for it in items:
            if it.get("offerId"):
                offers[str(it["usItemId"])] = {"offerId": it["offerId"], "name": it["name"]}
        CONF.mkdir(parents=True, exist_ok=True)
        OFFERS.write_text(json.dumps(offers, indent=1))

    def offer_for(self, us_item_id, name=None):
        """offerId for a usItemId: cache, else search by the id (then by the name)."""
        us = str(us_item_id)
        hit = _load(OFFERS).get(us)
        if hit:
            return hit["offerId"], hit["name"]
        for q in (us, name):
            if not q:
                continue
            for it in self.search(q, n=40):
                if it["usItemId"] == us:
                    return it["offerId"], it["name"]
        raise WalmartError(f"can't find the offer for item {us}; search for it first, or `walmart map`/`pick`")

    def set_qty(self, us_item_id, qty, name=None, offer_id=None, fresh=True):
        """Set the quantity of an item in the cart (0 removes it). Returns the new parsed cart: re-read with
        getCart when `fresh` (updateItems' own answer lacks availability and its totals read $0), else the
        updateItems answer (good enough for lines and quantities, for bulk adds that re-read once at the end)."""
        us = str(us_item_id)
        if offer_id is None:
            offer_id, name = self.offer_for(us, name)
        if self._cart_id is None:
            self.cart()
        v = gqlvars()["updateItems"]
        v["input"]["cartId"] = self._cart_id
        v["input"]["items"] = [{"offerId": offer_id, "quantity": qty, "usItemId": us,
                                "name": name or us, "isQSRItem": False}]
        r = self.gql("updateItems", v)
        raw = (r.get("data") or {}).get("updateItems")
        if not raw:
            raise WalmartError(f"updateItems returned no cart: {json.dumps(r.get('errors'))[:300]}")
        c = parse.parse_cart({"data": {"cart": raw}})
        self._cart_id = c["id"]
        return self.cart() if fresh else c

    def remove(self, us_item_id, fresh=True):
        return self.set_qty(us_item_id, 0, fresh=fresh)

    # ---- search, items -----------------------------------------------------------------------------

    def search(self, q, n=10):
        status, text = self.t.request("/search?q=" + urllib.parse.quote_plus(q), mode="nextdata")
        if status != 200 or not text:
            raise WalmartError(f"search '{q}': HTTP {status}, no __NEXT_DATA__")
        items = parse.parse_search(json.loads(text))
        self._remember(items)
        return items[:n]

    def lookup(self, us_item_id):
        """One item by usItemId, from its product page (price, offerId, stock, delivery)."""
        status, text = self.t.request(f"/ip/{us_item_id}", mode="nextdata")
        it = parse.parse_product_page(json.loads(text)) if status == 200 and text else None
        if not it:
            raise WalmartError(f"item {us_item_id}: no product page data (HTTP {status})")
        self._remember([it])
        return it

    def slots(self):
        if self._cart_id is None:
            self.cart()
        v = gqlvars()["getSlots"]
        v["cartId"] = self._cart_id
        return parse.parse_slots(self.gql("getSlots", v))

    # ---- orders ------------------------------------------------------------------------------------

    def orders_page(self, path="/orders"):
        """__NEXT_DATA__ of /orders (or /orders/<n>), as parsed JSON, or None."""
        status, text = self.t.request(path, mode="nextdata")
        return json.loads(text) if status == 200 and text else None
