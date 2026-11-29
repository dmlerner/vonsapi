"""In-page transport for walmart.com: every call is a `fetch()` run INSIDE a walmart.com tab of the
automation Chrome (CDP :9333), over raw CDP like vons/session.py.

Why not plain HTTP with the browser's cookies (what `vons` does)? walmart.com sits behind
PerimeterX. Replaying the cookies from outside the browser (requests, curl_cffi) is answered with
HTTP 412 / "Robot or human?" and flags the live browser session for ~15-20 minutes. A fetch() made
by the page itself carries the page's own PerimeterX state and goes through. So:

- NEVER copy cookies out of the browser, never call walmart.com from Python HTTP.
- One tab of our own, found again on the next run by its target id (CONF/tab.json), never closed.
  Other tabs are never touched.
- Pacing: at least MIN_GAP seconds (plus jitter) between calls, also across separate CLI runs
  (CONF/last_call).
- Any 412 / 403 / "Robot or human" / px-captcha page: write CONF/cooldown (now + 30 min), raise
  Blocked, and refuse every further call until the cooldown is over. No retries.
"""
import itertools
import json
import os
import random
import time
import urllib.request
from pathlib import Path

CDP = os.environ.get("WALMART_CDP", "http://localhost:9333")
CONF = Path(os.environ.get("WALMART_HOME") or Path.home() / ".config" / "walmart")
BASE = "https://www.walmart.com"
START_PATH = "/cart"          # the page our tab sits on; a normal page the site loads for every shopper
MIN_GAP = 2.0
JITTER = 1.2
PAGE_GAP = 9.0       # full page loads (search, /ip, /orders) are what PerimeterX counts: ~12 in 40 s got a wall
PAGE_JITTER = 4.0
COOLDOWN_S = 30 * 60
BLOCK_MARKERS = ("Robot or human", "px-captcha", "Press & Hold", "Press &amp; Hold", "/blocked?url=")


class Blocked(Exception):
    """PerimeterX said no (or we are inside the cooldown it caused). Stop calling walmart.com."""


class TransportError(Exception):
    pass


def block_marker(status, text):
    """Why this answer is a PerimeterX block (a short reason), or None: HTTP 412/403/429, or its challenge
    page text in the start of the body."""
    if status in (412, 403, 429):
        return f"HTTP {status}"
    head = (text or "")[:6000]
    return next((f"marker {m!r}" for m in BLOCK_MARKERS if m in head), None)


def is_blocked(status, text):
    return block_marker(status, text) is not None


# ---- cooldown and pacing (files, so separate CLI runs share them) -----------------------------

def cooldown_until(conf=None):
    p = (conf or CONF) / "cooldown"
    try:
        return float(p.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def cooldown_remaining(now=None, conf=None):
    return max(0.0, cooldown_until(conf) - (time.time() if now is None else now))


def start_cooldown(reason, now=None, conf=None, seconds=COOLDOWN_S):
    conf = conf or CONF
    conf.mkdir(parents=True, exist_ok=True)
    until = (time.time() if now is None else now) + seconds
    (conf / "cooldown").write_text(f"{until:.0f} {reason}\n")
    return until


def check_cooldown(now=None, conf=None):
    left = cooldown_remaining(now, conf)
    if left > 0:
        raise Blocked(f"walmart.com blocked us earlier (PerimeterX); cooling down, {left / 60:.0f} min left "
                      f"(file {(conf or CONF) / 'cooldown'}). No calls until then.")


def pace(sleep=time.sleep, clock=time.time, rand=random.uniform, conf=None, gap=None, jitter=None):
    """Wait until MIN_GAP + jitter has passed since the last call (any process), then stamp now."""
    conf = conf or CONF
    conf.mkdir(parents=True, exist_ok=True)
    p = conf / "last_call"
    try:
        last = float(p.read_text())
    except (OSError, ValueError):
        last = 0.0
    wait = last + (MIN_GAP if gap is None else gap) + rand(0, JITTER if jitter is None else jitter) - clock()
    if wait > 0:
        sleep(wait)
    p.write_text(f"{clock():.3f}")


# ---- the tab -------------------------------------------------------------------------------------

_FETCH_JS = """(async (spec) => {
  const r = await fetch(spec.url, {method: spec.method, credentials: 'include',
                                   headers: spec.headers, body: spec.body});
  let text = await r.text();
  const out = {status: r.status, len: text.length};
  if (spec.mode === 'nextdata') {
    const m = text.match(/<script id="__NEXT_DATA__"[^>]*>([\\s\\S]*?)<\\/script>/);
    out.blocked_head = text.slice(0, 6000);
    out.text = m ? m[1] : null;
  } else {
    out.text = text;
  }
  return JSON.stringify(out);
})(%s)"""


class Tab:
    """Our own walmart.com tab over its own CDP websocket."""

    def __init__(self, ws):
        self.ws = ws
        self._ids = itertools.count(1)

    def call(self, method, **params):
        i = next(self._ids)
        self.ws.send(json.dumps({"id": i, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == i:
                if "error" in m:
                    raise TransportError(f"{method}: {m['error']}")
                return m.get("result", {})

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise TransportError(json.dumps(r["exceptionDetails"])[:400])
        return r["result"].get("value")

    def info(self):
        return self.js("JSON.stringify({href: location.href, title: document.title, "
                       "head: (document.body ? document.body.innerText : '').slice(0, 400)})")

    @classmethod
    def attach(cls, conf=None, log=lambda *a: None):
        """Reuse our tab (id in tab.json) or open a new one on START_PATH. Never touches other tabs."""
        import websocket
        conf = conf or CONF
        conf.mkdir(parents=True, exist_ok=True)
        targets = json.load(urllib.request.urlopen(CDP + "/json/list", timeout=10))
        tf = conf / "tab.json"
        want = None
        try:
            want = json.loads(tf.read_text()).get("id")
        except (OSError, ValueError):
            pass
        t = next((t for t in targets if t["type"] == "page" and t["id"] == want), None)
        fresh = False
        if t is None:
            req = urllib.request.Request(CDP + "/json/new?" + BASE + START_PATH, method="PUT")
            t = json.load(urllib.request.urlopen(req, timeout=10))
            tf.write_text(json.dumps({"id": t["id"]}))
            fresh = True
            log("opened our walmart tab")
        tab = cls(websocket.create_connection(t["webSocketDebuggerUrl"], timeout=60, suppress_origin=True))
        if fresh:
            time.sleep(8)
        return tab


class Transport:
    """Paced, block-aware `fetch()` inside our tab. One instance per CLI run."""

    def __init__(self, tab=None, sleep=time.sleep, clock=time.time, conf=None, log=lambda *a: None):
        self._tab = tab
        self.sleep, self.clock, self.conf, self.log = sleep, clock, conf or CONF, log
        self.calls = 0

    @property
    def tab(self):
        if self._tab is None:
            check_cooldown(conf=self.conf)
            self._tab = Tab.attach(self.conf, self.log)
            self._ensure_page()
        return self._tab

    def _ensure_page(self):
        """The tab must be a normal walmart.com page, not a PerimeterX wall or some other site."""
        info = json.loads(self._tab.info())
        if is_blocked(200, info.get("head", "") + info.get("title", "")):
            start_cooldown("our tab shows the PerimeterX wall", conf=self.conf)
            raise Blocked("our walmart tab shows the 'Robot or human' wall; cooling down 30 min")
        if "walmart.com" not in info["href"]:
            pace(self.sleep, self.clock, conf=self.conf)
            self._tab.call("Page.navigate", url=BASE + START_PATH)
            self.sleep(8)

    def request(self, path, method="GET", headers=None, body=None, mode="text"):
        """(status, text) of one in-page fetch. mode 'nextdata' returns only the page's __NEXT_DATA__ JSON."""
        check_cooldown(conf=self.conf)
        tab = self.tab
        page = mode == "nextdata"
        pace(self.sleep, self.clock, conf=self.conf, gap=PAGE_GAP if page else None, jitter=PAGE_JITTER if page else None)
        spec = {"url": path if path.startswith("http") else BASE + path, "method": method,
                "headers": headers or {}, "body": body, "mode": mode}
        raw = tab.js(_FETCH_JS % json.dumps(spec))
        self.calls += 1
        r = json.loads(raw)
        probe = r.get("blocked_head") if mode == "nextdata" else r.get("text")
        why = block_marker(r["status"], probe)
        # A real page that merely mentions a marker carries its __NEXT_DATA__; a challenge page doesn't.
        if why and mode == "nextdata" and r["status"] == 200 and r.get("text"):
            why = None
        if why:
            start_cooldown(f"{why} on {path[:60]} (len {r['len']})", conf=self.conf)
            raise Blocked(f"PerimeterX blocked {path[:60]} ({why}). Stopped; cooldown 30 min.")
        return r["status"], r["text"]
