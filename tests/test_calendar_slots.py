import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from vons import calendar_slots as cs

TZ = timezone(timedelta(hours=-8))
FIX = json.loads((Path(__file__).parent / "fixtures" / "freebusy_week.json").read_text())
BUSY = cs.parse_freebusy(FIX)
CFG = dict(cs.DEFAULTS)
NOW = datetime(2026, 11, 1, 8, tzinfo=TZ)  # Sunday


def w(day, h):
    s = datetime(2026, 11, day, h, tzinfo=TZ)
    return (s, s + timedelta(hours=1))


def cl(win, home=()):
    return cs.classify(win, BUSY, home, CFG, NOW)[0]


def rank(wins, home=()):
    return cs.rank_windows(wins, busy=BUSY, cfg=CFG, now=NOW, home=list(home))


def test_parse():
    assert len(BUSY) == 7 and BUSY[0][0] < BUSY[-1][0]


def test_classify():
    assert cl(w(3, 12)) == "busy"
    assert cl(w(3, 13)) == "free"                 # right after an event is fine now (no buffer)
    assert cl(w(5, 7)) == "off-hours"
    assert cl(w(4, 23)) == "busy"                 # free hour on a mostly-busy (away) day
    assert cl((NOW - timedelta(hours=2), NOW - timedelta(hours=1))) == "past"


def test_earliest_free_wins():
    r = rank([w(7, 16), w(3, 13), w(5, 10), w(3, 12)])
    assert r[0][0] == w(3, 13)
    assert {x[0] for x in r if x[1] == -1000} == {w(3, 12), w(5, 10)}
    assert [x[1] for x in r] == sorted((x[1] for x in r), reverse=True)


def test_helper_home_beats_earlier_free_same_day_and_overrides_busy_and_hours():
    home = [(datetime(2026, 11, 5, 8, tzinfo=TZ), datetime(2026, 11, 5, 13, tzinfo=TZ), "Robin")]
    assert cl(w(5, 10), home) == "home"           # busy 10-11 on the 5th, but Robin is there
    assert cl(w(5, 8), home) == "home"            # before earliest_hour is fine with her there
    assert cl(w(5, 12), home) == "home" and cl(w(5, 13), home) == "free"   # must be inside her visit
    late = [(datetime(2026, 11, 5, 11, tzinfo=TZ), datetime(2026, 11, 5, 13, tzinfo=TZ), "Robin")]
    r = rank([w(5, 9), w(5, 11), w(6, 9)], late)  # free at 9, Robin from 11: her window wins
    assert r[0][0] == w(5, 11) and r[0][2] == ["Robin is home"]
    assert rank([w(3, 13), w(5, 11)], home)[0][0] == w(3, 13)   # an earlier day still wins


def test_off_hours_only_if_nothing_else():
    assert rank([w(5, 7), w(6, 10)])[0][0] == w(6, 10)
    assert rank([w(5, 7)])[0][1] > -1000


def test_split_events():
    ev = [{"start": {"dateTime": "2026-11-12T08:00:00-08:00"}, "end": {"dateTime": "2026-11-12T12:30:00-08:00"}, "summary": "Robin"},
          {"start": {"dateTime": "2026-11-12T10:00:00-08:00"}, "end": {"dateTime": "2026-11-12T11:00:00-08:00"},
           "summary": "Vons delivery", "transparency": "transparent"},
          {"start": {"dateTime": "2026-11-12T13:00:00-08:00"}, "end": {"dateTime": "2026-11-12T14:30:00-08:00"}, "summary": "ivy"},
          {"start": {"dateTime": "2026-11-12T15:00:00-08:00"}, "end": {"dateTime": "2026-11-12T16:00:00-08:00"}, "summary": "x",
           "attendees": [{"self": True, "responseStatus": "declined"}]},
          {"start": {"date": "2026-11-13"}, "end": {"date": "2026-11-14"}, "summary": "trip"}]
    busy, home = cs.split_events(ev, ["robin"])
    assert [h[2] for h in home] == ["Robin"]
    assert len(busy) == 2 and busy[1][0].hour == 0 and busy[1][0].day == 13


def test_config_merge_keeps_other_keys(tmp_path):
    p = tmp_path / "delivery.yaml"
    p.write_text("tip_percent: 10\n")
    cs.ensure_default_config(p)
    import yaml
    d = yaml.safe_load(p.read_text())
    assert d["tip_percent"] == 10 and d["slots"]["earliest_hour"] == 9
    p.write_text(yaml.safe_dump({**d, "slots": {"earliest_hour": 10}}))
    cs.ensure_default_config(p)
    assert cs.load_config(p)["earliest_hour"] == 10


def test_candidate_windows_in_hours():
    c = cs.candidate_windows(CFG, NOW)
    assert all(9 <= s.hour < 20 and s > NOW for s, _ in c)
