"""Pick a delivery window from Google Calendar. Deterministic, no AI. Optional: checkout falls back
to the earliest slot when this isn't set up.

Rule: the earliest window you can take it. Available = no busy event, or a `home_helpers` person
(e.g. a housekeeper or family member) is there the whole window, which is best: on the earliest
available day a window inside their visit beats an earlier free one. Event titles are read only to
match helper names. Auth: a calendar token (readonly + events) kept at
~/.config/vons/calendar_token.json, made with your own Google OAuth "desktop app" client
(config.yaml `google_oauth_client`, path to its JSON).

  venv/bin/python -m vons slots --auth-url          # open the link, approve
  venv/bin/python -m vons slots --exchange 'http://localhost/?code=...'
  venv/bin/python -m vons slots --pick              # ranked windows with reasons

Config: ~/.config/vons/delivery.yaml, mapping `slots:` (other keys belong to other tools).
Interface for checkout: rank_windows(windows) -> [(window, score, reasons)], best first.
"""
import json
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

from . import config as user_config

CONFIG_DIR = user_config.CONF
CONFIG_FILE = CONFIG_DIR / "delivery.yaml"
TOKEN_FILE = CONFIG_DIR / "calendar_token.json"
# readonly: events for slot picking; events: calendar_events.py writes the delivery events.
# One token holds both. (A token with only the first still works for `slots --pick`.)
SCOPE = ("https://www.googleapis.com/auth/calendar.readonly "
         "https://www.googleapis.com/auth/calendar.events")
REDIRECT_URI = "http://localhost"

DEFAULTS = {
    "earliest_hour": 9,          # window may not start before this (unless a helper is home)
    "latest_hour": 20,           # window must end by this
    "away_busy_hours": 10,       # busy this many hours of a day (all-day event, travel) = not home
    "home_helpers": [],          # event titles naming someone who can take the delivery (case-insensitive)
    "horizon_days": 7,
    "calendar_id": "primary",
}
LOCAL_TZ = ZoneInfo(user_config.get("timezone"))
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

Window = tuple  # (start: datetime, end: datetime), tz-aware


def load_config(path=None):
    path = Path(path) if path else CONFIG_FILE
    cfg = dict(DEFAULTS)
    try:
        cfg.update((yaml.safe_load(path.read_text()) or {}).get("slots") or {})
    except FileNotFoundError:
        pass
    return cfg


def ensure_default_config(path=None):
    """Add a `slots:` block to delivery.yaml if missing, keeping every other key."""
    path = Path(path) if path else CONFIG_FILE
    data = yaml.safe_load(path.read_text()) if path.exists() else None
    data = data or {}
    if "slots" not in data:
        data["slots"] = {k: v for k, v in DEFAULTS.items() if k != "calendar_id"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data, sort_keys=False))


# ---- auth / fetch -------------------------------------------------------------------------

def _client():
    path = user_config.path("google_oauth_client")
    if path is None:
        raise RuntimeError("calendar features are off: set `google_oauth_client:` in ~/.config/vons/config.yaml")
    return json.loads(path.read_text())["installed"]


def auth_url():
    c = _client()
    return "https://accounts.google.com/o/oauth2/auth?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": c["client_id"], "redirect_uri": REDIRECT_URI,
        "scope": SCOPE, "access_type": "offline", "prompt": "consent"})


def exchange(redirect_url):
    code = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url).query)["code"][0]
    c = _client()
    r = requests.post(c["token_uri"], timeout=30, data={
        "code": code, "client_id": c["client_id"], "client_secret": c["client_secret"],
        "redirect_uri": REDIRECT_URI, "grant_type": "authorization_code"})
    r.raise_for_status()
    t = r.json()
    t["expires_at"] = time.time() + t.get("expires_in", 3600) - 60
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(t))
    TOKEN_FILE.chmod(0o600)


def access_token():
    if not TOKEN_FILE.exists():
        raise RuntimeError("no calendar token: run `vons slots --auth-url`, open it, then `vons slots --exchange URL`")
    t = json.loads(TOKEN_FILE.read_text())
    if t["expires_at"] < time.time():
        c = _client()
        r = requests.post(c["token_uri"], timeout=30, data={
            "client_id": c["client_id"], "client_secret": c["client_secret"],
            "refresh_token": t["refresh_token"], "grant_type": "refresh_token"})
        r.raise_for_status()
        t.update(r.json())
        t["expires_at"] = time.time() + t.get("expires_in", 3600) - 60
        TOKEN_FILE.write_text(json.dumps(t))
    return t["access_token"]


def _dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def parse_freebusy(resp, calendar_id="primary"):
    """Google freeBusy response -> sorted busy [(start, end)] (test fixtures; ranking reads events)."""
    cal = resp["calendars"][calendar_id]
    if cal.get("errors"):
        raise RuntimeError(f"freebusy error: {cal['errors']}")
    return sorted((_dt(b["start"]), _dt(b["end"])) for b in cal.get("busy", []))


# ---- events -> busy / someone-home spans ----------------------------------------------------

EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{cal}/events"


def fetch_events(start, end, calendar_id="primary"):
    """Raw events (single instances) overlapping [start, end): only start, end, summary, transparency,
    status and attendees' self/responseStatus are requested."""
    out, page = [], None
    while True:
        r = requests.get(EVENTS_URL.format(cal=urllib.parse.quote(calendar_id)), timeout=30,
                         headers={"Authorization": "Bearer " + access_token()},
                         params={"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                                 "orderBy": "startTime", "maxResults": 250, "pageToken": page or "",
                                 "fields": "nextPageToken,items(start,end,summary,transparency,status,"
                                           "attendees(self,responseStatus))"})
        r.raise_for_status()
        j = r.json()
        out += j.get("items", [])
        page = j.get("nextPageToken")
        if not page:
            return out


def _event_time(t):
    if "dateTime" in t:
        return _dt(t["dateTime"])
    return datetime.fromisoformat(t["date"]).replace(tzinfo=LOCAL_TZ)   # all-day: local midnight


def split_events(events, helpers):
    """-> (busy [(start, end)], home [(start, end, name)]). An event whose title names a helper (someone
    who can take a delivery, e.g. the housekeeper) is a someone-home span, not busy. Free (transparent),
    cancelled and declined events are neither."""
    busy, home = [], []
    names = [h.lower() for h in helpers or ()]
    for e in events:
        if e.get("status") == "cancelled" or e.get("transparency") == "transparent":
            continue
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in e.get("attendees") or ()):
            continue
        span = (_event_time(e["start"]), _event_time(e["end"]))
        title = (e.get("summary") or "").lower()
        who = next((h for h in names if h in title), None)
        if who:
            home.append((*span, who.title()))
        else:
            busy.append(span)
    return sorted(busy), sorted(home)


# ---- ranking ------------------------------------------------------------------------------
# Rule: always the earliest slot you can take it. Someone home (a home_helpers person) counts as
# available and is the best option (they put the groceries away): on the earliest available day, a
# window inside their visit beats an earlier free one. Windows outside earliest_hour..latest_hour only if nothing else.

def _busy_hours_on(day, busy):
    """Hours of busy time on a local calendar day (tz of `day`)."""
    d0 = datetime(day.year, day.month, day.day, tzinfo=day.tzinfo)
    d1 = d0 + timedelta(days=1)
    return sum(max(0, (min(e, d1) - max(s, d0)).total_seconds()) for s, e in busy) / 3600


def classify(window, busy, home=(), cfg=None, now=None):
    """-> (status, reasons). status: 'home' (a helper is there the whole window), 'free', 'off-hours'
    (free but outside earliest_hour..latest_hour), 'busy' or 'past'."""
    cfg = {**DEFAULTS, **(cfg or {})}
    s, e = window
    if now is not None and s <= now:
        return "past", ["in the past"]
    who = next((n for hs, he, n in home if hs <= s and he >= e), None)
    if who:
        return "home", [f"{who} is home"]
    if any(bs < e and be > s for bs, be in busy):
        return "busy", ["calendar busy during window"]
    if _busy_hours_on(s, busy) >= cfg["away_busy_hours"]:
        return "busy", ["mostly busy/away that day"]
    if s.hour < cfg["earliest_hour"] or e.hour + (e.minute > 0) > cfg["latest_hour"] or e.date() != s.date():
        return "off-hours", [f"free, but outside {cfg['earliest_hour']}:00-{cfg['latest_hour']}:00"]
    return "free", ["free"]


def rank_windows(windows, busy=None, cfg=None, now=None, home=None):
    """windows: [(start, end)] tz-aware. Returns [(window, score, reasons)], best first; score -1000 =
    not available. busy=None reads the live calendar (read-only events list)."""
    cfg = {**load_config(), **(cfg or {})}
    windows = list(windows)
    if not windows:
        return []
    if busy is None:
        events = fetch_events(min(w[0] for w in windows) - timedelta(days=1),
                              max(w[1] for w in windows) + timedelta(days=1), cfg["calendar_id"])
        busy, home = split_events(events, cfg.get("home_helpers"))
    rows = [(w, *classify(w, busy, home or (), cfg, now)) for w in windows]
    order = {"home": 0, "free": 0, "off-hours": 1}
    rows.sort(key=lambda r: (order.get(r[1], 2), r[0][0].date(), r[1] != "home", r[0][0]))
    n = len(rows)
    return [(w, -1000.0 if st in ("busy", "past") else float(n - i), why) for i, (w, st, why) in enumerate(rows)]


def candidate_windows(cfg=None, now=None):
    """Hour-long windows over the next horizon_days, inside the allowed hours."""
    cfg = {**load_config(), **(cfg or {})}
    now = now or datetime.now().astimezone()
    out = []
    for i in range(cfg["horizon_days"] + 1):
        d = now + timedelta(days=i)
        for h in range(cfg["earliest_hour"], cfg["latest_hour"]):
            s = datetime(d.year, d.month, d.day, h, tzinfo=now.tzinfo)
            if s > now:
                out.append((s, s + timedelta(hours=1)))
    return out


def cli(args):
    """args: argparse namespace-like with auth_url, exchange, pick, n."""
    if args.auth_url:
        print(auth_url()); return
    if args.exchange:
        exchange(args.exchange); print(f"saved {TOKEN_FILE}"); return
    ensure_default_config()
    try:
        ranked = rank_windows(candidate_windows(), now=datetime.now().astimezone())
    except RuntimeError as ex:
        print(ex); return
    for (s, e), score, why in ranked[: args.n or 10]:
        print(f"  {s:%a %b %d %H:%M}-{e:%H:%M}  {score:6.0f}  {'; '.join(why)}")
