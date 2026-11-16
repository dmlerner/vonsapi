"""Vons session: cookies borrowed from the automation Chrome, plus passwordless (emailed code) login.

Every API call is plain `requests` with the browser's cookies. The cookies come from the
automation Chrome (config.yaml `chrome_cdp`, default :9333), which stays signed in to vons.com. We read them over raw CDP (Playwright's connect_over_cdp hangs on
that Chrome, which has dozens of tabs) and cache them in ~/.config/vons/cookies.json.
"""
import itertools
import json
import os
import re
import subprocess
import time
import urllib.request
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import websocket

from . import config

CDP = config.get("chrome_cdp").rstrip("/")
CONF = config.CONF
COOKIES = CONF / "cookies.json"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36"
BASE = "https://www.vons.com"


class NotSignedIn(Exception):
    pass


# ---- raw CDP ---------------------------------------------------------------

class Tab:
    """One Chrome tab driven over its own CDP websocket."""

    def __init__(self, ws):
        self.ws = ws
        self._ids = itertools.count(1)

    @classmethod
    def find_or_open(cls, match="vons.com", url=BASE + "/"):
        targets = json.load(urllib.request.urlopen(CDP + "/json/list", timeout=10))
        t = next((t for t in targets if t["type"] == "page" and match in t["url"]), None)
        if t is None:
            req = urllib.request.Request(CDP + "/json/new?" + url, method="PUT")
            t = json.load(urllib.request.urlopen(req, timeout=10))
            time.sleep(6)
        return cls(websocket.create_connection(t["webSocketDebuggerUrl"], timeout=60, suppress_origin=True))

    def call(self, method, **params):
        i = next(self._ids)
        self.ws.send(json.dumps({"id": i, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == i:
                if "error" in m:
                    raise RuntimeError(m["error"])
                return m.get("result", {})

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def goto(self, url, wait=6):
        self.call("Page.navigate", url=url)
        time.sleep(wait)

    def wait_for(self, expr, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expr):
                return True
            time.sleep(0.5)
        return False

    def type_into(self, selector, text):
        self.js(f"document.querySelector({json.dumps(selector)}).focus()")
        self.call("Input.insertText", text=text)

    def click_button(self, label):
        return self.js(
            "(() => { const b = [...document.querySelectorAll('button')]"
            f".find(b => b.innerText.trim() === {json.dumps(label)} && !b.disabled);"
            " if (b) { b.click(); return true } return false })()")

    def cookies(self):
        return self.call("Network.getCookies", urls=[BASE + "/", "https://ciam.albertsons.com/"])["cookies"]

    def close(self):
        self.ws.close()


# ---- cookies ---------------------------------------------------------------

def save_cookies(cookies):
    CONF.mkdir(parents=True, exist_ok=True)
    COOKIES.write_text(json.dumps(cookies))
    os.chmod(COOKIES, 0o600)


def cookies_from_chrome():
    tab = Tab.find_or_open()
    try:
        ck = tab.cookies()
    finally:
        tab.close()
    save_cookies(ck)
    return ck


def http_session(cookies):
    s = requests.Session()
    s.headers["User-Agent"] = UA
    for c in cookies:
        s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
    return s


def userinfo(s):
    """Returns the userinfo dict (incl. SWY_SHOP_TOKEN, a ~1 h bearer token) or raises NotSignedIn."""
    r = s.get(BASE + "/bin/safeway/unified/userinfo", params={"banner": "vons"}, timeout=20)
    r.raise_for_status()
    d = r.json()
    if not d.get("SWY_SHOP_TOKEN") or str(d.get("userType", "")).upper() not in ("R", "C"):
        raise NotSignedIn(d.get("userType"))
    return d


def open_session(login_if_needed=True):
    """(requests.Session, userinfo). Tries cached cookies, then Chrome's, then an emailed-code login."""
    attempts = []
    if COOKIES.exists():
        attempts.append(lambda: json.loads(COOKIES.read_text()))
    attempts.append(cookies_from_chrome)
    if login_if_needed:
        attempts.append(lambda: (login(), cookies_from_chrome())[1])
    last = None
    for get in attempts:
        try:
            s = http_session(get())
            return s, userinfo(s)
        except (NotSignedIn, requests.HTTPError, ValueError) as e:
            last = e
    raise NotSignedIn(f"could not get a signed-in Vons session ({last!r})")


# ---- login (emailed one-time code, read back from the mailbox) -------------

def mail_command():
    """The configured mail CLI (`mail_command`), or None if it isn't installed."""
    p = config.path("mail_command")
    return p if p and p.exists() else None


def _code_since(t0):
    gmail = mail_command()
    out = subprocess.run([str(gmail), "search", "from:groceries.albertsons.com newer_than:1h", "-n", "3"],
                         capture_output=True, text=True).stdout
    for mid, date in re.findall(r"^([0-9a-f]{16})\s+thread \S+\s+(.*)$", out, re.M):
        if parsedate_to_datetime(date.replace(" (UTC)", "")).timestamp() < t0 - 30:
            continue
        body = subprocess.run([str(gmail), "show", mid], capture_output=True, text=True).stdout
        m = re.search(r"code for verification: (\d{6})", body)
        if m:
            return m.group(1)
    return None


def wait_for_code(t0, timeout=180):
    """The emailed 6-digit code: read from the mailbox if `mail_command` is set up, else typed in."""
    if mail_command() is None:
        return input("Vons emailed you a sign-in code; type it here: ").strip() or None
    code = None
    while not code and time.time() - t0 < timeout:
        time.sleep(5)
        code = _code_since(t0)
    return code


def login(email=None, timeout=180):
    """Sign the automation Chrome in to vons.com with an emailed code (no password stored)."""
    tab = Tab.find_or_open()
    try:
        tab.goto(BASE + "/account/sign-in.html", wait=4)
        if not tab.wait_for("!!document.querySelector('#enterUsername')"):
            if "sign-in" not in tab.js("location.href"):
                return  # already signed in; sign-in page redirected away
            raise RuntimeError("sign-in form did not appear")
        t0 = time.time()
        tab.type_into("#enterUsername", email or config.require("account_email"))
        time.sleep(1)
        if not tab.click_button("Sign in without a password"):
            raise RuntimeError("'Sign in without a password' button not clickable")
        code = wait_for_code(t0, timeout)
        if not code:
            raise RuntimeError("no verification code arrived")
        tab.wait_for("!!document.querySelector('input:not([type=hidden]):not(#enterUsername)')")
        tab.js("(() => { const i = [...document.querySelectorAll('input')]"
               ".find(i => i.offsetParent && i.type !== 'hidden'); i.focus(); })()")
        tab.call("Input.insertText", text=code)
        time.sleep(1)
        tab.click_button("Sign In")
        if not tab.wait_for("!location.href.includes('sign-in')", timeout=30):
            raise RuntimeError("still on sign-in page after entering the code: "
                               + tab.js("document.body.innerText.slice(0, 300)"))
    finally:
        tab.close()
