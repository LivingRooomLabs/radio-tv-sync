"""Which game is on, and which Dispatcharr channel shows it.

1. ESPN's per-team schedule gives today's game and every broadcast of it, each
   tagged National, Home or Away (works for every league, no filters needed).
2. Each broadcast name ("FOX", "ESPN+", "CARNHL", "MNMT2"...) is matched to a
   channel in Dispatcharr's M3U, or to an entry in the `networks` overrides.
   `dispatcharr_m3u` may list several playlists (e.g. Dispatcharr profiles), so
   only the channels in those profiles are searched; each one's guide is used.
3. TV networks found that way are tried in order: the team's own local feed,
   then national, then the opponent's local feed.
4. Otherwise (streaming services and team feeds usually play on rotating event
   channels) Dispatcharr's guide is searched for a programme naming both teams
   that is on now or starts within 30 minutes.
   Next, `dispatcharr_events` playlists (big event lists such as Dispatcharr's
   LiveTV profile) are filtered to the team's league games that name one of the
   channel's `event_words` ("Canes, Hurricanes, Carolina"); all are reported, and
   the one naming tonight's opponent (and not dated another day) is used.
5. Then a Dispatcharr channel named like a streaming service on the list, a
   channel whose name carries both teams, and finally `default_network`.
"""
import datetime as dt
import json
import re
import threading
import time
import urllib.request

UA = {"User-Agent": "GameRadioSync"}
ESPN = "https://site.api.espn.com/apis/site/v2/sports"

# Sports offered in the settings page's team picker (ESPN API paths).
SPORTS = {
    "football/nfl": "NFL",
    "football/college-football": "College football",
    "basketball/nba": "NBA",
    "basketball/wnba": "WNBA",
    "basketball/mens-college-basketball": "Men's college basketball",
    "basketball/womens-college-basketball": "Women's college basketball",
    "hockey/nhl": "NHL",
    "baseball/mlb": "MLB",
    "soccer/usa.1": "MLS",
}

_cache = {}
_cache_lock = threading.Lock()


def _get_json(url, ttl):
    with _cache_lock:
        hit = _cache.get(url)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
        data = json.load(r)
    with _cache_lock:
        _cache[url] = (time.monotonic(), data)
    return data


def _get_text(url, ttl):
    with _cache_lock:
        hit = _cache.get(url)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
        text = r.read().decode("utf-8", errors="replace")
    with _cache_lock:
        _cache[url] = (time.monotonic(), text)
    return text


def clear_cache():
    with _cache_lock:
        _cache.clear()


# --------------------------------------------------------------------------
# Channel names
# --------------------------------------------------------------------------
_NOISE = {"HD", "FHD", "UHD", "4K", "SD", "HEVC", "H264", "H265", "1080P", "720P",
          "60FPS", "LIVE", "EAST", "E", "FEED"}
_COUNTRY = r"(?:US|USA|UK|CA|CAN)"


def tokens(name):
    """Upper-case words of a channel name, minus IPTV decoration:
    'US: ESPN 2 HD' -> ['ESPN', '2'];  '123 | ESPN+' -> ['ESPN', 'PLUS']."""
    s = name.upper()
    s = re.sub(r"^\s*\d+\s*[|:.\-]\s*", "", s)          # "123 | " channel number
    s = re.sub(rf"^\s*{_COUNTRY}\s*[|:\-]\s*", "", s)   # "US: " / "US | "
    s = re.sub(rf"^\s*{_COUNTRY}\s+(?!NETWORK\b)(?=\S)", "", s)  # "USA TBS" (but not "USA NETWORK")
    s = re.sub(r"^\s*GO\s*:\s*", "", s)                  # "GO: NHL NETWORK"
    s = re.sub(r"\((?:[^)]*)\)|\[(?:[^\]]*)\]", " ", s)  # "(East)", "[Backup]"
    s = s.replace("+", " PLUS ").replace("&", " AND ")
    return [t for t in re.findall(r"[A-Z0-9]+", s) if t not in _NOISE]


def norm(name):
    return "".join(tokens(name))


# Short names ESPN uses -> the longer names IPTV lists often use instead.
_ALIASES = {
    "FS1": ["FOX SPORTS 1"], "FS2": ["FOX SPORTS 2"],
    "CBSSN": ["CBS SPORTS NETWORK", "CBS SPORTS"],
    "BTN": ["BIG TEN NETWORK", "BIG 10 NETWORK", "BIG TEN"], "YES": ["YES NETWORK"],
    "SECN": ["SEC NETWORK"], "ACCN": ["ACC NETWORK"], "ESPNU": ["ESPN U"],
    "NFL NET": ["NFL NETWORK"], "NFLN": ["NFL NETWORK"], "MLB NET": ["MLB NETWORK"],
    "MLBN": ["MLB NETWORK"], "NHL NET": ["NHL NETWORK"], "NBA TV": ["NBATV"],
    "USA NET": ["USA NETWORK", "USA"], "TRUTV": ["TRU TV"], "GOLF": ["GOLF CHANNEL"],
    "PAC12": ["PAC 12 NETWORK"], "TENNIS": ["TENNIS CHANNEL"], "CW": ["THE CW"],
}
_ALIAS_NORM = {}
for _k, _vs in _ALIASES.items():
    for _a in [_k] + _vs:
        _ALIAS_NORM.setdefault(norm(_a), set()).update(norm(x) for x in [_k] + _vs)


def _norms(name):
    n = norm(name)
    return _ALIAS_NORM.get(n, set()) | {n} if n else set()


# --------------------------------------------------------------------------
# Dispatcharr M3U
# --------------------------------------------------------------------------
def parse_m3u(text):
    out, info = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', line))
            title = line.rsplit(",", 1)[-1].strip() if "," in line else ""
            info = dict(name=attrs.get("tvg-name") or title, title=title,
                        group=attrs.get("group-title", ""), number=attrs.get("tvg-chno", ""),
                        tvg_id=attrs.get("tvg-id", ""))
        elif line and not line.startswith("#") and info is not None:
            info["url"] = line
            out.append(info)
            info = None
    return out


def load_m3u(url, ttl=300):
    if not url:
        return []
    return parse_m3u(_get_text(url, ttl))


def _urls(value):
    """A setting that may hold several URLs, separated by spaces, commas or newlines."""
    return [u for u in re.split(r"[\s,]+", value or "") if u]


def m3u_urls(gcfg):
    return _urls(gcfg.get("dispatcharr_m3u"))


def load_all_m3u(gcfg, ttl=300):
    """Channels from every Dispatcharr playlist in the settings (e.g. a few
    profiles), as one list; a channel listed twice is kept once."""
    out, seen = [], set()
    for url in m3u_urls(gcfg):
        for c in load_m3u(url, ttl):
            if c.get("url") not in seen:
                seen.add(c.get("url"))
                out.append(c)
    return out


# --------------------------------------------------------------------------
# Dispatcharr guide (XMLTV): finds games on rotating event channels
# --------------------------------------------------------------------------
_epg_locks = {}


def epg_urls(gcfg):
    """Guide URLs: set explicitly, or each playlist's own Dispatcharr guide
    (/output/m3u -> /output/epg, /output/m3u/NHL -> /output/epg/NHL)."""
    if gcfg.get("dispatcharr_epg"):
        return _urls(gcfg["dispatcharr_epg"])
    out = []
    for u in m3u_urls(gcfg):
        m = re.match(r"(.*)/output/m3u(/[^/?#]+)?/?(?:[?#].*)?$", u)
        if m and (g := f"{m.group(1)}/output/epg{m.group(2) or ''}") not in out:
            out.append(g)
    return out


def epg_url(gcfg):
    """The guide URL(s) as one string, for the settings page."""
    return " ".join(epg_urls(gcfg)) or None


def _xmltv_time(s):
    s = s.strip()
    return dt.datetime.strptime(s, "%Y%m%d%H%M%S %z") if " " in s else \
        dt.datetime.strptime(s[:14], "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)


def parse_epg(src, now, before=dt.timedelta(hours=2), after=dt.timedelta(hours=36)):
    """Read XMLTV from a file object, keeping only programmes near `now`
    (Dispatcharr's guide is tens of MB). Returns {"names": {channel id:
    display name}, "progs": [(channel id, start, stop, title)]}."""
    import xml.etree.ElementTree as ET
    names, progs = {}, []
    lo, hi = now - before, now + after
    for _, el in ET.iterparse(src, events=("end",)):
        if el.tag == "programme":
            try:
                start, stop = _xmltv_time(el.get("start")), _xmltv_time(el.get("stop"))
            except (TypeError, ValueError):
                start = stop = None
            if start and stop > lo and start < hi:
                t = el.findtext("title")
                if t:
                    progs.append((el.get("channel"), start, stop, t))
            el.clear()
        elif el.tag == "channel":
            names[el.get("id")] = el.findtext("display-name") or ""
            el.clear()
    return dict(names=names, progs=progs)


def load_epg(url, ttl=900):
    with _cache_lock:
        lock = _epg_locks.setdefault(url, threading.Lock())
    with lock:                                   # one download at a time per guide
        key = ("epg", url)
        with _cache_lock:
            hit = _cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            data = parse_epg(r, dt.datetime.now(dt.timezone.utc))
        with _cache_lock:
            _cache[key] = (time.monotonic(), data)
        return data


def load_all_epg(urls, log=lambda m: None):
    """Every guide in `urls`, merged. A guide that fails is logged and skipped,
    so one broken profile doesn't hide the others; raises only if all fail."""
    names, progs, errors = {}, [], []
    for url in urls:
        try:
            d = load_epg(url)
        except Exception as e:
            errors.append(e)
            log(f"Dispatcharr guide {url}: {e}")
            continue
        names.update(d["names"])
        progs += d["progs"]
    if errors and len(errors) == len(urls):
        raise errors[0]
    return dict(names=names, progs=progs)


def _spans(names, title):
    out = []
    for n in names:
        for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", title, re.I):
            out.append(m.span())
    return out


def _both_teams(game, title):
    """True if the title names our team and the opponent in separate places
    (so 'Virginia Tech' doesn't count as both Virginia and Virginia Tech)."""
    a, b = (_spans(n, title) for n in game["teams"])
    return any(x[1] <= y[0] or y[1] <= x[0] for x in a for y in b)


def guide_search(game, epg, m3u, now, soon=dt.timedelta(minutes=30)):
    """The Dispatcharr channel whose guide shows this game now (or within
    `soon`). Returns (m3u entry, programme title) or (None, None)."""
    if not game or len(game.get("teams", [])) != 2 or not epg:
        return None, None
    gstart = dt.datetime.fromisoformat(game["start"].replace("Z", "+00:00"))
    by_id = {c["tvg_id"]: c for c in m3u if c.get("tvg_id")}
    by_name = {c["title"].lower(): c for c in m3u}
    best = None
    for chan, start, stop, title in epg["progs"]:
        if not (start <= now + soon and stop > now):
            continue
        head = title.lstrip().lower()
        ended = head.startswith("ended")
        if ended and game.get("state") != "in":   # a game in overtime can outrun its guide slot
            continue
        dates = re.findall(r"\b(20\d\d-\d\d-\d\d)\b", title)
        if dates and all(abs((dt.date.fromisoformat(d) - gstart.date()).days) > 1 for d in dates):
            continue                              # a placeholder for another day's game
        if not _both_teams(game, title):
            continue
        c = by_id.get(chan) or by_name.get(epg["names"].get(chan, "").lower())
        if not c:
            continue
        score = (ended, head.startswith("upcoming"), abs((start - gstart).total_seconds()), c["title"])
        if best is None or score < best[0]:
            best = (score, c, title)
    return (best[1], best[2]) if best else (None, None)


def _find_channel(name, m3u):
    """A Dispatcharr channel named `name`: exact title first, then by norm()."""
    low = name.strip().lower()
    for c in m3u:
        if c["title"].lower() == low or c["name"].lower() == low:
            return c
    ns = _norms(name)
    if not ns:
        return None
    for c in m3u:
        if norm(c["title"]) in ns or norm(c["name"]) in ns:
            return c
    return None


def resolve(name, overrides, m3u):
    """URL for a network name, or None. `overrides` maps names to a stream URL
    or to a Dispatcharr channel name; anything else is matched by name."""
    n = norm(name)
    for k, v in (overrides or {}).items():
        if k.strip().lower() == name.strip().lower() or (n and norm(k) == n):
            if not v:
                return None, None                 # explicitly "don't use"
            if re.match(r"https?://", v):
                return v, f"{k} (URL)"
            c = _find_channel(v, m3u)
            return (c["url"], c["title"]) if c else (None, None)
    c = _find_channel(name, m3u)
    return (c["url"], c["title"]) if c else (None, None)


# --------------------------------------------------------------------------
# ESPN schedule
# --------------------------------------------------------------------------
def team_list(sport):
    path = f"{ESPN}/{sport}/teams?limit=1000"
    if "college" in sport:
        path += "&groups=" + ("80" if sport.startswith("football") else "50")
    data = _get_json(path, 24 * 3600)
    out = []
    for lg in data.get("sports", [{}])[0].get("leagues", []):
        for t in lg.get("teams", []):
            t = t.get("team", t)
            out.append(dict(id=t.get("id"), name=t.get("displayName"),
                            abbr=t.get("abbreviation", "")))
    return sorted(out, key=lambda t: t["name"] or "")


def _team_names(team):
    return [x for x in {team.get("shortDisplayName"), team.get("location"),
                        team.get("nickname"), team.get("name"),
                        team.get("abbreviation")} if x and len(x) > 2]


def parse_game(data, team_id, now):
    """Today's (or the live) game for team_id from an ESPN schedule response."""
    best = None
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        mine = [c for c in comp.get("competitors", [])
                if str(c.get("id") or c.get("team", {}).get("id")) == str(team_id)]
        if not mine:
            continue
        state = comp.get("status", ev.get("status", {})).get("type", {}).get("state")
        start = dt.datetime.fromisoformat(ev["date"].replace("Z", "+00:00"))
        if state == "post" or start - now > dt.timedelta(hours=6) \
                or now - start > dt.timedelta(hours=8):
            continue
        side = mine[0].get("homeAway", "")
        bcs = []
        for b in comp.get("broadcasts", []):
            m = b.get("market")
            market = (m.get("type") if isinstance(m, dict) else m or "").lower()
            nm = b.get("media", {}).get("shortName") or ", ".join(b.get("names", []))
            if nm:
                bcs.append(dict(name=nm, market=market,
                                kind=b.get("type", {}).get("shortName", "")))
        teams = [_team_names(c.get("team", {})) for c in comp.get("competitors", [])]
        g = dict(name=ev.get("name", ""), start=ev["date"], state=state, side=side,
                 broadcasts=bcs, teams=teams)
        if state == "in":
            return g
        if best is None or start < dt.datetime.fromisoformat(best["start"].replace("Z", "+00:00")):
            best = g
    return best


def find_game(espn, now=None, ttl=60):
    url = f"{ESPN}/{espn['sport']}/teams/{espn['team_id']}/schedule"
    data = _get_json(url, ttl)
    return parse_game(data, espn["team_id"], now or dt.datetime.now(dt.timezone.utc))


def _ordered(game):
    """Own local feed first, then national, then the opponent's local feed."""
    rank = {game["side"]: 0, "national": 1}
    return sorted(game["broadcasts"], key=lambda b: rank.get(b["market"], 2))


def _dated_elsewhere(text, start):
    """True if `text` carries dates and none is within a day of `start` (a
    leftover event channel from another day's game)."""
    dates = re.findall(r"\b(20\d\d-\d\d-\d\d)\b", text)
    return bool(dates) and all(abs((dt.date.fromisoformat(d) - start.date()).days) > 1 for d in dates)


def _event_channel(game, m3u):
    """A Dispatcharr channel whose name mentions both teams (and isn't dated
    another day)."""
    if len(game["teams"]) != 2:
        return None
    gstart = dt.datetime.fromisoformat(game["start"].replace("Z", "+00:00"))
    for c in m3u:
        raw = c["title"] or c["name"]
        if _dated_elsewhere(raw, gstart):
            continue
        title = " ".join(tokens(raw))
        if all(any(re.search(rf"\b{re.escape(' '.join(tokens(n)))}\b", title) for n in names)
               for names in game["teams"]):
            return c
    return None


# --------------------------------------------------------------------------
# Event playlists: big lists of rotating event channels (ESPN+, Peacock...)
# searched only for the team's games, by words in the channel name
# --------------------------------------------------------------------------
LEAGUE_TAGS = {
    "hockey/nhl": ["NHL"], "basketball/nba": ["NBA"], "basketball/wnba": ["WNBA"],
    "football/nfl": ["NFL"], "baseball/mlb": ["MLB"], "soccer/usa.1": ["MLS"],
    "football/college-football": ["NCAAF", "College Football"],
    "basketball/mens-college-basketball": ["NCAAB", "NCAAM", "Men's College Basketball"],
    "basketball/womens-college-basketball": ["NCAAW", "Women's College Basketball"],
}


def _words_re(words):
    words = [w for w in words if w]
    if not words:
        return None
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(w) for w in words) + r")(?![A-Za-z0-9])",
                      re.I)


def event_words(ccfg):
    """The channel's event words ("Canes, Hurricanes, Carolina") as a list."""
    v = ccfg.get("event_words") or ""
    return [w.strip() for w in (v if isinstance(v, list) else re.split(r"[,;\n]+", v)) if w.strip()]


def league_games(channels, words, sport, teams=None):
    """Channels naming any of `words` that are games in `sport`'s league: the
    name says the league ("NHL: 07 - Senators @ Hurricanes") or names one of
    its teams in full ("Ottawa Senators vs. Carolina Hurricanes"). So
    "Carolina" finds the Hurricanes but not the Carolina Panthers or Western
    Carolina, and "Hurricanes" not the Miami Hurricanes."""
    hit = _words_re(words)
    if not hit:
        return []
    league = _words_re(LEAGUE_TAGS.get(sport, []) + [t.get("name") for t in teams or []])
    out = []
    for c in channels:
        text = f"{c.get('title', '')} {c.get('name', '')}"
        if hit.search(text) and (league is None or league.search(text)):
            out.append(c)
    return out


def find_events(ccfg, gcfg, log=lambda m: None):
    """All channels in the event playlists that are this team's league games."""
    words, urls = event_words(ccfg), _urls(gcfg.get("dispatcharr_events"))
    sport = ccfg.get("espn", {}).get("sport")
    if not (words and urls):
        return []
    pool, seen = [], set()
    for u in urls:
        for c in load_m3u(u):
            if c.get("url") not in seen:
                seen.add(c.get("url"))
                pool.append(c)
    try:
        teams = team_list(sport) if sport else []
    except Exception as e:                       # league tag alone still works
        log(f"ESPN team list for {sport}: {e}")
        teams = []
    return league_games(pool, words, sport, teams)


def plan(ccfg, gcfg, now=None, m3u=None, game=None, epg=None, events=None, log=lambda m: None):
    """Work out the source for a channel. Returns a dict for the status and
    settings pages; `url` is None if nothing could be found."""
    overrides = dict(gcfg.get("networks", {}))
    overrides.update(ccfg.get("networks", {}))
    out = dict(game=None, candidates=[], network=None, channel=None, url=None, error=None,
               guide=None, events=[])
    if m3u is None:
        try:
            m3u = load_all_m3u(gcfg)
        except Exception as e:
            out["error"] = f"Dispatcharr playlist: {e}"
            log(out["error"])
            m3u = []
    if game is None and ccfg.get("espn", {}).get("team_id"):
        try:
            game = find_game(ccfg["espn"], now)
        except Exception as e:
            out["error"] = f"ESPN schedule lookup failed: {e}"
            log(out["error"])
    if events is None:
        try:
            events = find_events(ccfg, gcfg, log)
        except Exception as e:
            out["error"] = f"Dispatcharr event playlist: {e}"
            log(out["error"])
            events = []
    out["events"] = [c["title"] for c in events]
    if events:
        log(f"event channels for {', '.join(event_words(ccfg))}: {len(events)}: "
            + "; ".join(out["events"]))
    if game:
        out["game"] = dict(name=game["name"], start=game["start"], state=game["state"])
        found = []
        for b in _ordered(game):
            url, ch = resolve(b["name"], overrides, m3u)
            out["candidates"].append(dict(b, channel=ch, found=bool(url)))
            if url:
                found.append((b, ch, url))
        # A TV network found in Dispatcharr is used as is. Streaming services and
        # team feeds usually play on rotating event channels, so the guide is
        # searched before falling back to a static channel of the same name.
        tv = [f for f in found if f[0].get("kind", "").lower() != "streaming"]
        if tv:
            b, ch, url = tv[0]
            out.update(network=b["name"], channel=ch, url=url)
        else:
            gurls = epg_urls(gcfg)
            if (gurls or epg is not None) and m3u:
                try:
                    epg = epg if epg is not None else load_all_epg(gurls, log)
                    c, title = guide_search(game, epg, m3u, now or dt.datetime.now(dt.timezone.utc))
                    out["guide"] = dict(channel=c and c["title"], title=title)
                    if c:
                        out.update(network="guide", channel=c["title"], url=c["url"])
                except Exception as e:
                    out["error"] = f"Dispatcharr guide: {e}"
                    log(out["error"])
            if not out["url"] and events:            # e.g. today's ESPN+ slot for the game
                c = _event_channel(game, events)
                if c:
                    out.update(network="event channel", channel=c["title"], url=c["url"])
        if not out["url"] and found:
            b, ch, url = found[0]
            out.update(network=b["name"], channel=ch, url=url)
        if not out["url"]:
            c = _event_channel(game, m3u)
            if c:
                out.update(network="event channel", channel=c["title"], url=c["url"])
    if not out["url"]:
        d = ccfg.get("default_network")
        if d:
            url, ch = resolve(d, overrides, m3u)
            if url:
                out.update(network=d + " (default)", channel=ch, url=url)
    return out


def describe(p):
    g = p["game"]
    head = g["name"] if g else "no game found today"
    if g and p["candidates"]:
        head += " on " + ", ".join(c["name"] for c in p["candidates"])
    return head
