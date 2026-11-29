"""XMLTV guide for the Radio Sync channels: each team's games, from ESPN.

Served at /epg.xml next to the playlist. Every channel gets its team's games
for the next two weeks (title like "NHL Hockey", episode "Ottawa Senators at
Carolina Hurricanes"), with filler blocks in between, titled with the next game
("Next: Hurricanes at Rangers, Mon 11/30 7:00 PM"), so the guide never shows a
gap and the grid always says when the team plays next. Channel ids match the playlist's tvg-id ("grs-<key>").
"""
import datetime as dt
import threading
import time
import xml.etree.ElementTree as ET

from . import lookup

# Guide title and how long a game block lasts, per ESPN sport path.
SPORT_INFO = {
    "hockey/nhl": ("NHL Hockey", "Hockey", 180),
    "basketball/nba": ("NBA Basketball", "Basketball", 150),
    "basketball/wnba": ("WNBA Basketball", "Basketball", 120),
    "basketball/mens-college-basketball": ("College Basketball", "Basketball", 120),
    "basketball/womens-college-basketball": ("Women's College Basketball", "Basketball", 120),
    "football/nfl": ("NFL Football", "Football", 210),
    "football/college-football": ("College Football", "Football", 210),
    "baseball/mlb": ("MLB Baseball", "Baseball", 180),
    "soccer/usa.1": ("MLS Soccer", "Soccer", 120),
}
DEFAULT_INFO = ("Sports", "Sports", 180)
DAYS_AHEAD = 14
HOURS_BEHIND = 12
FILLER_MAX = dt.timedelta(hours=4)
SCHEDULE_TTL = 1800          # ESPN schedules are re-read at most every 30 min
GUIDE_TTL = 900              # the built guide is kept for 15 min


def _t(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _hour_floor(d):
    return d.replace(minute=0, second=0, microsecond=0)


def team_games(data, team_id, sport, lo, hi):
    """Games for team_id from an ESPN team-schedule response that overlap [lo, hi).
    Each: dict(start, stop, name, state, broadcasts, logo)."""
    title, _, minutes = SPORT_INFO.get(sport, DEFAULT_INFO)
    out = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        comps = comp.get("competitors", [])
        mine = [c for c in comps if str(c.get("id") or c.get("team", {}).get("id")) == str(team_id)]
        if not mine or not ev.get("date"):
            continue
        start = dt.datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
        stop = start + dt.timedelta(minutes=minutes)
        state = comp.get("status", ev.get("status", {})).get("type", {}).get("state")
        if stop <= lo or start >= hi:
            continue
        bcs = []
        for b in comp.get("broadcasts", []):
            nm = b.get("media", {}).get("shortName") or ", ".join(b.get("names", []))
            if nm and nm not in bcs:
                bcs.append(nm)
        logos = mine[0].get("team", {}).get("logos") or []
        out.append(dict(start=start, stop=stop, name=ev.get("name", ""), state=state,
                        short=_matchup(comp, sport) or ev.get("name", ""),
                        broadcasts=bcs, logo=logos[0].get("href") if logos else None))
    out.sort(key=lambda g: g["start"])
    return out


def _matchup(comp, sport):
    """'Kentucky at Virginia' (college: school name) or 'Hurricanes at Rangers'
    (pro: nickname, since 'New York' alone is ambiguous); 'vs.' at a neutral site."""
    field = "location" if "college" in (sport or "") else "shortDisplayName"
    side = {}
    for c in comp.get("competitors", []):
        t = c.get("team", {})
        side[c.get("homeAway")] = t.get(field) or t.get("shortDisplayName") or t.get("displayName")
    if not (side.get("home") and side.get("away")):
        return None
    return f"{side['away']} {'vs.' if comp.get('neutralSite') else 'at'} {side['home']}"


def _eastern(d):
    """d in US Eastern (what ESPN schedules use) and its label; UTC if tzdata is missing."""
    try:
        from zoneinfo import ZoneInfo
        return d.astimezone(ZoneInfo("America/New_York")), "ET"
    except Exception:
        return d.astimezone(dt.timezone.utc), "UTC"


def _local(d):
    """'Mon 11/30 7:00 PM ET'."""
    d, tz = _eastern(d)
    return d.strftime("%a %m/%d %I:%M %p").replace(" 0", " ") + f" {tz}"


def _short_time(d):
    """'Wed 12/2 7:15 PM', for guide titles (Eastern time, no zone, to stay short)."""
    d, _ = _eastern(d)
    return f"{d:%a} {d.month}/{d.day} {d.hour % 12 or 12}:{d:%M %p}"


def _sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, {k.replace("_", "-"): v for k, v in attrs.items()})
    if text is not None:
        el.text = text
    return el


def build(channels, schedules, now, log=lambda m: None):
    """XMLTV bytes for `channels`, a list of dict(key, name, sport, team_id, station).
    `schedules(sport, team_id)` returns the ESPN team-schedule JSON (or raises)."""
    lo = _hour_floor(now - dt.timedelta(hours=HOURS_BEHIND))
    hi = _hour_floor(now + dt.timedelta(days=DAYS_AHEAD))
    tv = ET.Element("tv", {"generator-info-name": "Radio TV Sync"})
    progs = []
    for ch in channels:
        cid = f"grs-{ch['key']}"
        c = _sub(tv, "channel", id=cid)
        _sub(c, "display-name", ch["name"])
        games = []
        if ch.get("team_id") and ch.get("sport"):
            try:
                games = team_games(schedules(ch["sport"], ch["team_id"]), ch["team_id"],
                                   ch["sport"], lo, hi)
            except Exception as e:
                log(f"[{ch['key']}] guide: ESPN schedule failed: {e}")
        if games and games[0]["logo"]:
            _sub(c, "icon", src=games[0]["logo"])
        title, genre, _ = SPORT_INFO.get(ch.get("sport"), DEFAULT_INFO)
        t = lo
        for i, g in enumerate(games):
            start, stop = max(g["start"], t), g["stop"]
            # A game running long (overtime) keeps its block until it's over.
            if g["state"] == "in" and stop < now + dt.timedelta(minutes=15):
                stop = _hour_floor(now) + dt.timedelta(hours=1)
            nxt = games[i + 1]["start"] if i + 1 < len(games) else None
            if nxt and stop > nxt:
                stop = nxt
            progs += _filler(cid, ch["name"], t, start, g)
            if stop > start:
                progs.append((cid, start, stop, dict(
                    title=title, sub=g["name"], genre=genre, live=g["state"] != "post",
                    icon=g["logo"], desc=_game_desc(g, ch))))
            t = max(t, stop)
        progs += _filler(cid, ch["name"], t, hi, None)
    for cid, start, stop, p in progs:
        el = _sub(tv, "programme", start=_t(start), stop=_t(stop), channel=cid)
        _sub(el, "title", p["title"], lang="en")
        if p.get("sub"):
            _sub(el, "sub-title", p["sub"], lang="en")
        _sub(el, "desc", p["desc"], lang="en")
        if p.get("genre"):
            for cat in ("Sports", "Sports event", p["genre"]):
                _sub(el, "category", cat, lang="en")
        if p.get("icon"):
            _sub(el, "icon", src=p["icon"])
        if p.get("live"):
            _sub(el, "live")
            _sub(el, "new")
    ET.indent(tv)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(tv, encoding="utf-8")


def _game_desc(g, ch):
    parts = [f"{g['name']}."]
    if ch.get("station"):
        parts.append(f"Radio call: {ch['station']}.")
    if g["broadcasts"]:
        parts.append("TV: " + ", ".join(g["broadcasts"]) + ".")
    return " ".join(parts)


def _filler(cid, name, a, b, next_game):
    """Blocks of at most FILLER_MAX covering [a, b); the last one ends at b.
    Titled with the next game so the guide grid shows it, else the channel name."""
    out = []
    if next_game:
        title = f"Next: {next_game['short']}, {_short_time(next_game['start'])}"
        desc = f"No game on. Next: {next_game['name']}, {_local(next_game['start'])}."
    else:
        title, desc = name, "No game scheduled in the next two weeks."
    while a < b:
        end = min(b, a + FILLER_MAX)
        if b - end < dt.timedelta(minutes=30):       # no sliver blocks before a game
            end = b
        out.append((cid, a, end, dict(title=title, desc=desc)))
        a = end
    return out


class Guide:
    """Builds the guide on request, cached for GUIDE_TTL."""

    def __init__(self, log=lambda m: None):
        self.log = log
        self.lock = threading.Lock()
        self.cached = None          # (monotonic time, key, bytes)

    def xml(self, channels):
        key = repr(sorted((c["key"], c["name"], c.get("sport"), c.get("team_id"), c.get("station"))
                          for c in channels))
        with self.lock:
            if self.cached and self.cached[1] == key and time.monotonic() - self.cached[0] < GUIDE_TTL:
                return self.cached[2]
            body = build(channels, self._schedule, dt.datetime.now(dt.timezone.utc), self.log)
            self.cached = (time.monotonic(), key, body)
            return body

    @staticmethod
    def _schedule(sport, team_id):
        return lookup._get_json(f"{lookup.ESPN}/{sport}/teams/{team_id}/schedule", SCHEDULE_TTL)
