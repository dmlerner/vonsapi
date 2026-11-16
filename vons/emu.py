"""Product search through the Vons Android app in a Genymotion emulator.

Why: vons.com's product search (`pgmsearch`) is silently dropped (request ACKed, no reply, ever)
for every client on the home connection and for every non-browser client anywhere, while the
Android app's search works from home. So `vons search` drives the real app in the "Vons Emulator"
VM (a Genymotion VM with the Vons app installed and signed in) and reads results from the
accessibility tree (`uiautomator dump`): no screenshots, no OCR, no model.

The VM screen is pinned tall (540x4000) so one dump holds ~10 results; scrolling gets more.
Product ids (`bpn`) are not in the app UI. `pick()` taps "Add to cart" for a result and then reads
the account cart over the API, where the new line carries the id; ids are cached in
~/.config/vons/products.json so later `vons add <bpn>` calls need no emulator.
"""
import html
import json
import re
import subprocess
import time
from pathlib import Path

from .session import CONF

SERIAL = "127.0.0.1:6555"
VM_NAME = "Vons Emulator"
PKG = "com.safeway.client.android.vons"
START_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "start_emulator.sh"
PRODUCTS = CONF / "products.json"
LAST_SEARCH = CONF / "last_search.json"
NODE = re.compile(r'<node[^>]*?text="([^"]*)"[^>]*?resource-id="([^"]*)"[^>]*?content-desc="([^"]*)"'
                  r'[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"')


class EmulatorError(Exception):
    pass


def adb(*args, timeout=60):
    r = subprocess.run(["adb", "-s", SERIAL, *args], capture_output=True, text=True, timeout=timeout)
    return r.stdout


def ensure_running():
    if "device" in adb("get-state", timeout=10):
        return
    subprocess.run(["adb", "connect", SERIAL], capture_output=True, timeout=10)
    if "device" in adb("get-state", timeout=10):
        return
    r = subprocess.run([str(START_SCRIPT), VM_NAME], capture_output=True, text=True, timeout=420)
    if "device" not in adb("get-state", timeout=10):
        raise EmulatorError("emulator did not come up:\n" + r.stdout[-800:] + r.stderr[-800:])


def dump():
    """Labelled nodes of the accessibility tree, in document order:
    [{text, id, desc, x1, y1, x2, y2}]. Unlabelled layout nodes are dropped so that the nodes of
    one product card sit next to each other."""
    xml = ""
    for _ in range(4):  # uiautomator refuses to dump while the UI is animating; never read a stale file
        adb("shell", "rm", "-f", "/sdcard/ui.xml")
        if "dumped" in adb("shell", "uiautomator", "dump", "/sdcard/ui.xml"):
            xml = adb("exec-out", "cat", "/sdcard/ui.xml")
            break
        time.sleep(1)
    return [{"text": html.unescape(t), "id": rid.split("/")[-1], "desc": html.unescape(d),
             "x1": int(a), "y1": int(b), "x2": int(c), "y2": int(e)}
            for t, rid, d, a, b, c, e in NODE.findall(xml) if t or d]


def label(n):
    return n["text"] or n["desc"]


def find(nodes, id=None, text=None, desc=None):
    for n in nodes:
        if (id is None or n["id"] == id) and (text is None or n["text"] == text) \
                and (desc is None or desc in n["desc"]):
            return n
    return None


def wait_for(pred, timeout=20, interval=1.0):
    end = time.time() + timeout
    while time.time() < end:
        nodes = dump()
        if pred(nodes):
            return nodes
        time.sleep(interval)
    return None


def tap(n):
    adb("shell", "input", "tap", str((n["x1"] + n["x2"]) // 2), str((n["y1"] + n["y2"]) // 2))


def _go_home():
    """App in the foreground on its Home tab (where the search button lives)."""
    for _ in range(8):
        nodes = dump()
        if find(nodes, desc="Search products, deals, recipes Button"):
            return nodes
        if find(nodes, desc="Sign in") or not find(nodes, desc="Cart"):
            break
        adb("shell", "input", "keyevent", "4")
        time.sleep(1.5)
    adb("shell", "am", "force-stop", PKG)
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    nodes = wait_for(lambda ns: find(ns, desc="Search products, deals, recipes Button"), timeout=40, interval=2)
    if not nodes:
        if find(dump(), text="Let’s get started") or find(dump(), text="Email"):
            raise EmulatorError("the app is signed out; run `vons app-login`")
        raise EmulatorError("app did not reach its home screen")
    return nodes


def _parse_results(nodes):
    """Products on screen. Each card: 'Buy again'?, price, ProductName, size 'snap', deal, AddToCart.
    Labels sit in text or content-desc depending on the widget, so match on either."""
    out = []
    for i, n in enumerate(nodes):
        if n["id"] != "ProductName":
            continue
        p = {"name": n["text"], "price": None, "per_lb": False, "size": None, "deal": None,
             "buy_again": False, "sponsored": False, "add": None}
        for m in nodes[max(0, i - 4):i]:
            t = label(m)
            mm = re.search(r"\$([\d.]+) per (each|lb|pound)", t)
            if mm:
                p["price"] = float(mm.group(1))
                p["per_lb"] = mm.group(2) != "each"
            if t == "Buy again":
                p["buy_again"] = True
            if t == "Sponsored":
                p["sponsored"] = True
        for m in nodes[i + 1:i + 8]:
            t = label(m)
            if t.endswith(" snap"):
                p["size"] = t.removesuffix(" snap")
            if m["id"] == "productCouponScissorIcon":
                p["deal"] = t
            if m["id"] == "AddToCart":
                p["add"] = [m["x1"], m["y1"], m["x2"], m["y2"]]
                break
        out.append(p)
    return out


def search(q, n=10):
    """Type q into the app's search and return up to n products from the result list."""
    ensure_running()
    nodes = _go_home()
    tap(find(nodes, desc="Search products, deals, recipes Button"))
    nodes = wait_for(lambda ns: find(ns, desc="Search field, is editing"), timeout=15)
    if not nodes:
        raise EmulatorError("search field did not open")
    adb("shell", "input", "text", re.sub(r"[^A-Za-z0-9%.,'-]", "", q.replace(" ", "%s")))
    time.sleep(1)
    adb("shell", "input", "keyevent", "66")
    nodes = wait_for(lambda ns: find(ns, id="ProductName") or find(ns, text="No results found")
                     or any("No results" in x["text"] for x in ns), timeout=30, interval=2)
    if not nodes:
        raise EmulatorError("no search results appeared (search may be hanging in the app too)")
    results = _parse_results(nodes)
    seen = {p["name"] for p in results}
    for _ in range(6):
        if len(results) >= n or not results:
            break
        last = results[-1]["add"] or [0, 3500, 0, 3600]
        adb("shell", "input", "swipe", "270", str(min(last[3], 3700)), "270", "400", "600")
        time.sleep(2)
        new = [p for p in _parse_results(dump()) if p["name"] not in seen]
        if not new:
            break
        results += new
        seen |= {p["name"] for p in new}
    results = results[:n]
    CONF.mkdir(parents=True, exist_ok=True)
    LAST_SEARCH.write_text(json.dumps({"q": q, "at": time.time(), "results": results}))
    return results


def pick(index, client):
    """Tap 'Add to cart' for result #index (1-based) of the last search, then find its product id
    in the API cart. Returns (bpn, name). The product is left in the cart with qty 1."""
    last = json.loads(LAST_SEARCH.read_text())
    p = last["results"][index - 1]
    known = load_products()
    if p["name"] in known:
        client.set_qty(known[p["name"]], 1)
        return known[p["name"]], p["name"]
    ensure_running()
    before = {it["itemId"] for it in _cart_items(client)}
    nodes = dump()
    card = find(nodes, id="ProductName", text=p["name"])
    if card is None:  # not on screen any more: redo the search, scroll to it
        search(last["q"], n=index)
        nodes = dump()
        card = find(nodes, id="ProductName", text=p["name"])
        if card is None:
            raise EmulatorError(f"could not find {p['name']!r} on screen again")
    i = nodes.index(card)
    btn = next((m for m in nodes[i:i + 8] if m["id"] == "AddToCart"), None)
    if btn is None or btn["y2"] > 3900:
        adb("shell", "input", "swipe", "270", str(card["y1"]), "270", "300", "500")
        time.sleep(2)
        nodes = dump()
        i = nodes.index(find(nodes, id="ProductName", text=p["name"]))
        btn = next(m for m in nodes[i:i + 8] if m["id"] == "AddToCart")
    time.sleep(1)
    again = find(dump(), id="ProductName", text=p["name"])
    if again is None or (again["y1"], again["y2"]) != (card["y1"], card["y2"]):
        raise EmulatorError("the result list moved while picking; run the search again")
    tap(btn)
    for _ in range(10):
        time.sleep(2)
        new = [it for it in _cart_items(client) if it["itemId"] not in before]
        if new:
            bpn = new[0]["itemId"]
            known[p["name"]] = bpn
            PRODUCTS.write_text(json.dumps(known, indent=1, sort_keys=True))
            return bpn, p["name"]
    raise EmulatorError("tapped Add to cart but no new line showed up in the account cart")


def _cart_items(client):
    from .client import cart_items
    return cart_items(client.cart())


def load_products():
    return json.loads(PRODUCTS.read_text()) if PRODUCTS.exists() else {}


def app_login(email):
    """Sign the app in with the emailed code (same Gmail lookup as the web login)."""
    from .session import wait_for_code
    ensure_running()
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    nodes = wait_for(lambda ns: find(ns, text="Email") or find(ns, desc="Search products, deals, recipes Button"),
                     timeout=40, interval=2)
    if nodes and find(nodes, desc="Search products, deals, recipes Button"):
        return "already signed in"
    tap(find(nodes, text="Email"))
    time.sleep(2)
    nodes = dump()
    field = find(nodes, text="Email")
    tap(field)
    adb("shell", "input", "text", email)
    t0 = time.time()
    tap(find(dump(), text="Submit"))
    nodes = wait_for(lambda ns: find(ns, text="Did you get our email?"), timeout=20)
    if not nodes:
        raise EmulatorError("code screen did not appear")
    code = wait_for_code(t0)
    if not code:
        raise EmulatorError("no verification code arrived")
    adb("shell", "input", "tap", "100", "404")
    adb("shell", "input", "text", code)
    time.sleep(1)
    adb("shell", "input", "tap", "448", "404")
    if not wait_for(lambda ns: find(ns, desc="Search products, deals, recipes Button"), timeout=40, interval=2):
        raise EmulatorError("sign-in did not complete")
    return "signed in"
