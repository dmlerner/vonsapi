"""Vons (Albertsons) web API client: past orders, cart, product search.

Endpoints and the ocp-apim-subscription-key values were read off vons.com's own JS and
network traffic on 2026-10-29. The keys are public (shipped to every browser) but can rotate;
if calls start returning 401, re-read them from window.SWY.CONFIGSERVICE / the page JS.
"""
import time

from .session import BASE, open_session

KEY_CART = "c645e9387c654aa8ae253045f648bfac"
KEY_SEARCH = "5e790236c84e46338f4290aa1050cdd4"
KEY_AUTOSUGGEST = "e914eec9448c4d5eb672debf5011cf8f"
CART = BASE + "/abs/pub/erums/cartservice/api/v2/cart/"
CART_CATEGORIES = "1P,3P_MARKETPLACE,1P_Wine"


class Vons:
    def __init__(self, login_if_needed=True):
        self.s, self.user = open_session(login_if_needed)
        self.gid = self.user["customerId"]
        self.store = self.user["shopStoreId"]
        self.zip = self.user["shopZipcode"]

    @property
    def token(self):
        # SWY_SHOP_TOKEN lives ~1 h; userinfo mints a fresh one from the session cookies.
        if int(self.user.get("expireTime", 0)) / 1000 < time.time() + 60:
            from .session import userinfo
            self.user = userinfo(self.s)
        return self.user["SWY_SHOP_TOKEN"]

    # ---- purchase history ------------------------------------------------

    def orders(self):
        """Online orders from roughly the last 90 days (the API returns nothing older)."""
        r = self.s.post(BASE + "/order-account/api/order", timeout=30,
                        headers={"token": "Bearer " + self.token},
                        json={"customerGuid": self.gid, "includeSpecialHandoffOrders": True,
                              "includeWineOrders": True, "pageNo": 1})
        r.raise_for_status()
        return r.json().get("orders", [])

    def order(self, order_number):
        """Line items for one order (description, bpnNum, quantities; no per-item prices)."""
        r = self.s.get(f"{BASE}/order-account/api/order/{order_number}", params={"version": "v2"},
                       headers={"token": "Bearer " + self.token}, timeout=30)
        r.raise_for_status()
        return r.json()

    def order_lines(self, order_number):
        """[(bpn, qty, description)] for an order: all lines from the detail call, with quantities
        from the order list (which only carries some of the lines; the rest default to 1)."""
        listed = next((o for o in self.orders() if o["orderNumber"] == str(order_number)), {})
        qty = {it["bpnNum"]: it.get("orderedQuantity") or 1 for it in listed.get("items", [])}
        return [(it["bpnNum"], qty.get(it["bpnNum"], 1), it["itemDescription"])
                for it in self.order(order_number)["orderItems"]]

    def instore_receipts(self):
        r = self.s.post(BASE + "/order-account/api/instore", timeout=30,
                        json={"params": {"clubcard": self.user["clubCardNumber"], "client-section": "purchase"},
                              "token": self.token})
        return [] if r.status_code == 404 else r.json()

    # ---- cart --------------------------------------------------------------

    def _cart_call(self, method, path, items=None, timeout=30):
        body = {"preferenceList": [{"cartCategory": "1P_WINE", "storeId": self.user.get("wfcStoreId") or self.store}]}
        if items is not None:
            body.update(cartItemsList=items, cartCategory="abs")
        r = self.s.request(method, CART + path, json=body, timeout=timeout,
                           params={"storeId": self.store, "serviceType": "Delivery", "zipCode": self.zip,
                                   "cartCategoryList": CART_CATEGORIES},
                           headers={"authorization": "Bearer " + self.token, "ocp-apim-subscription-key": KEY_CART,
                                    "accept": "application/json", "sort-order": "date", "slotsrequired": "true"})
        r.raise_for_status()
        return r.json()

    def cart(self):
        return self._cart_call("POST", "customer/" + self.gid)

    def set_qty(self, bpn, qty, by_weight=False):
        """Add an item or set its quantity (lb for sold-by-weight items). bpn = product id (bpnNum)."""
        return self._cart_call("POST", "items", [{"itemId": str(bpn), "selectedWeight" if by_weight else "qty": qty}])

    def remove(self, bpn):
        return self._cart_call("DELETE", "items", [{"itemId": str(bpn)}])

    def clear_cart(self):
        for item in cart_items(self.cart()):
            self.remove(item["itemId"])

    # ---- products ----------------------------------------------------------

    def search(self, q, rows=20, start=0, channel="delivery", timeout=20):
        """Keyword product search. (On 2026-10-29 this endpoint hung for everyone; see docs/.)"""
        r = self.s.get(BASE + "/abs/pub/xapi/pgmsearch/v1/search/products", timeout=timeout,
                       headers={"ocp-apim-subscription-key": KEY_SEARCH, "accept": "application/json"},
                       params={"pageurl": BASE, "url": BASE, "request-id": str(int(time.time() * 1000)),
                               "pagename": "search", "rows": rows, "start": start, "search-type": "keyword",
                               "storeid": self.store, "q": q, "dvid": "web-4.1search", "channel": channel,
                               "banner": "vons", "includeOffer": "true"})
        r.raise_for_status()
        return r.json().get("primaryProducts", {}).get("response", {}).get("docs", [])

    def autosuggest(self, q):
        r = self.s.get(BASE + "/abs/pub/xapi/search/autosuggest", timeout=20,
                       headers={"ocp-apim-subscription-key": KEY_AUTOSUGGEST},
                       params={"q": q, "storeId": self.store, "banner": "vons"})
        r.raise_for_status()
        return [x["q"] for x in r.json().get("response", {}).get("suggestions", [])]


def cart_items(cart_json):
    return [it for c in cart_json.get("carts", []) for it in c.get("cartItemsList", [])]
