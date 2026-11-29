"""`walmart refresh-ops`: re-learn the persisted-query hashes (and the site's platform version) after a
walmart.com deploy rotated them, and save them to CONF/ops.json (code defaults are in client.OPS).

How: with Network events on, load the cart page in our own tab (as a shopper would) and read the
orchestra GETs it fires (getCart, getSlots, ...). Mutations aren't fired by a page load, so for
those the page's JS bundles are searched for the operation name followed by its 64-hex hash.
"""
import json
import re
import time

from .transport import BASE, CONF, Blocked, check_cooldown, is_blocked, pace, start_cooldown

ORCH = re.compile(r"/orchestra/(\w+)/graphql/(\w+)/([0-9a-f]{64})")
# op name, then (within a short span) its sha256, as bundles tend to write persisted-query maps
BUNDLE = r'["\']?%s["\']?\s*[:,=]\s*["\']([0-9a-f]{64})["\']'


def learn_from_events(events):
    """[(op, surface, sha)] and platform version from Network.requestWillBeSent events."""
    ops, ver = {}, None
    for e in events:
        if e.get("method") != "Network.requestWillBeSent":
            continue
        r = e["params"]["request"]
        m = ORCH.search(r["url"])
        if m:
            ops[m.group(2)] = (m.group(1), m.group(3))
            ver = ver or r.get("headers", {}).get("x-o-platform-version")
    return ops, ver


def refresh(client, log=print):
    """Reload the cart page in our tab, capture the orchestra calls, save ops.json. Returns the table."""
    t = client.t
    check_cooldown(conf=t.conf)
    tab = t.tab
    tab.call("Network.enable")
    events = []
    pace(t.sleep, t.clock, conf=t.conf)
    tab.call("Page.navigate", url=BASE + "/cart")
    end = time.time() + 14
    tab.ws.settimeout(1)
    while time.time() < end:
        try:
            events.append(json.loads(tab.ws.recv()))
        except Exception:
            pass
    tab.ws.settimeout(60)
    tab.call("Network.disable")
    info = json.loads(tab.info())
    if is_blocked(200, info.get("head", "") + info.get("title", "")):
        start_cooldown("refresh-ops: wall on cart page", conf=t.conf)
        raise Blocked("the cart page shows the PerimeterX wall; cooling down 30 min")
    ops, ver = learn_from_events(events)
    log(f"learned from page load: {', '.join(sorted(ops)) or 'nothing'}")
    # Mutations (updateItems) don't fire on load: look in the page's JS bundles.
    from .client import OPS, load_ops
    have, _ = load_ops()
    for name in sorted(set(OPS) - set(ops)):
        sha = _bundle_hash(client, name)
        if sha:
            ops[name] = (have[name][0], sha)
            log(f"  {name}: found in the JS bundles")
    saved = {}
    try:
        saved = json.loads((CONF / "ops.json").read_text())
    except (OSError, ValueError):
        pass
    saved.setdefault("ops", {}).update({k: list(v) for k, v in ops.items()})
    if ver:
        saved["platform_version"] = ver
    saved["refreshed"] = time.strftime("%Y-%m-%d %H:%M")
    CONF.mkdir(parents=True, exist_ok=True)
    (CONF / "ops.json").write_text(json.dumps(saved, indent=1))
    return ops


def _bundle_hash(client, name):
    """Search the loaded page's own script files for `name` next to a 64-hex hash."""
    t = client.t
    srcs = t.tab.js("JSON.stringify(Array.from(document.scripts).map(s => s.src)"
                    ".filter(s => s.includes('walmartimages.com') || s.includes('walmart.com')))")
    for src in json.loads(srcs or "[]")[:60]:
        status, text = t.request(src)
        if status == 200 and text:
            m = re.search(BUNDLE % re.escape(name), text)
            if m:
                return m.group(1)
    return None
