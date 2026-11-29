"""Offline tests for game lookup and Dispatcharr channel matching.

Run:  python tests/test_lookup.py
The ESPN data below follows the shape of the real team-schedule API.
"""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radiosync import lookup as L  # noqa: E402

NOW = dt.datetime(2026, 11, 28, 23, 0, tzinfo=dt.timezone.utc)

M3U = """#EXTM3U
#EXTINF:-1 tvg-chno="5" group-title="Sports",US: ESPN 2 HD
http://d/espn2
#EXTINF:-1 tvg-name="ESPN+ 07" group-title="ESPN+",ESPN+ 07: Senators vs Hurricanes
http://d/eplus7
#EXTINF:-1,Canes Team Feed
http://d/team-feed
#EXTINF:-1,123 | FOX Sports 1
http://d/fs1
#EXTINF:-1,WTTG FOX 5
http://d/wttg
"""


def team(tid, short, loc, side):
    return dict(id=tid, homeAway=side,
                team=dict(id=tid, shortDisplayName=short, location=loc, abbreviation=short[:3].upper()))


def event(date, state, comps, bcs, name="Ottawa Senators at Carolina Hurricanes"):
    return dict(name=name, date=date, competitions=[dict(
        status=dict(type=dict(state=state)), competitors=comps,
        broadcasts=[dict(market=dict(type=m), media=dict(shortName=n), type=dict(shortName=k))
                    for m, n, k in bcs])])


CANES = [team("7", "Hurricanes", "Carolina", "home"), team("14", "Senators", "Ottawa", "away")]
SCHED = dict(events=[
    event("2026-11-26T00:00Z", "post", CANES, [("National", "TNT", "TV")]),
    event("2026-11-29T00:00Z", "pre", CANES,
          [("National", "ESPN+", "Streaming"), ("Away", "OTTNHL", "TV"), ("Home", "CARNHL", "TV")]),
    event("2026-12-01T00:00Z", "pre", CANES, [("National", "ESPN", "TV")]),
])
M = L.parse_m3u(M3U)
CH = dict(espn=dict(sport="hockey/nhl", team_id="7"), default_network="ESPN2")


def check(label, got, want):
    ok = got == want
    print(("ok   " if ok else "FAIL ") + label + ("" if ok else f": got {got!r}, want {want!r}"))
    return ok


# Guide data shaped like Dispatcharr's XMLTV, including the traps seen in a real
# guide: all-day placeholders, stale dated titles, and other sports whose team
# names overlap ("Virginia Tech" contains "Virginia").
EPG = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="2007"><display-name>NHL 07</display-name></channel>
  <programme start="20261128222931 +0000" stop="20261129000000 +0000" channel="2007">
    <title>Upcoming: Senators at Hurricanes (7 PM)</title></programme>
  <programme start="20261129000000 +0000" stop="20261129030000 +0000" channel="2007">
    <title>NHL Hockey: Senators at Hurricanes</title></programme>
  <programme start="20261129030000 +0000" stop="20261129060000 +0000" channel="2007">
    <title>Ended: Senators at Hurricanes</title></programme>
  <programme start="20261128210000 +0000" stop="20261129050000 +0000" channel="282">
    <title>US (ESPN+ 282): Ottawa Senators vs. Carolina Hurricanes (2026-11-28 18:30:25)</title></programme>
  <programme start="20261128200000 +0000" stop="20261129040000 +0000" channel="91">
    <title>US (Peacock 091): Celtics vs. Wizards (2026-11-24 19:00:05)</title></programme>
  <programme start="20261128200000 +0000" stop="20261129040000 +0000" channel="202">
    <title>Volleyball: Virginia Tech vs. Duke</title></programme>
</tv>
"""
GUIDE_M3U = M3U + """#EXTINF:-1 tvg-id="2007" group-title="USA: NHL PACKAGE [1080p]",NHL 07
http://d/nhl07
#EXTINF:-1 tvg-id="282" group-title="ESPN+",ESPN+ 282
http://d/eplus282
#EXTINF:-1 tvg-id="91",Peacock 091
http://d/peacock91
#EXTINF:-1 tvg-id="202",ESPN+ 202
http://d/eplus202
"""


def guide_tests():
    import io
    U = dt.timezone.utc
    epg = L.parse_epg(io.BytesIO(EPG.encode()), dt.datetime(2026, 11, 28, 12, tzinfo=U))
    m = L.parse_m3u(GUIDE_M3U)
    gc = {"dispatcharr_m3u": "http://d/output/m3u", "networks": {}}
    ch = dict(CH, default_network="ESPN2")

    def pick(game, at):
        return L.plan(ch, gc, now=at, m3u=m, game=game, epg=epg)["url"]

    canes = L.parse_game(SCHED, "7", NOW)
    live = dict(canes, state="in")
    wiz = dict(name="Orlando Magic at Washington Wizards", start="2026-11-28T22:00Z", state="pre",
               side="home", broadcasts=[dict(name="MNMT2", market="home", kind="Streaming")],
               teams=[["Wizards", "Washington"], ["Magic", "Orlando"]])
    uva = dict(name="Virginia at Virginia Tech", start="2026-11-28T20:00Z", state="in",
               side="away", broadcasts=[dict(name="CW", market="national", kind="TV")],
               teams=[["Virginia", "Cavaliers"], ["Virginia Tech", "Hokies"]])
    return [
        check("guide URL derived from the M3U URL", L.epg_url(gc), "http://d/output/epg"),
        check("guide: 20 min before, the timed game slot wins",
              pick(canes, dt.datetime(2026, 11, 28, 23, 40, tzinfo=U)), "http://d/nhl07"),
        check("guide: an hour before, an all-day listing is used",
              pick(canes, dt.datetime(2026, 11, 28, 23, 0, tzinfo=U)), "http://d/eplus282"),
        check("guide: 'Ended' slot is skipped once the game is over",
              pick(canes, dt.datetime(2026, 11, 29, 3, 10, tzinfo=U)), "http://d/eplus282"),
        check("guide: 'Ended' slot is kept while ESPN says the game is live (overtime)",
              L.guide_search(live, {"names": {}, "progs": [p for p in epg["progs"] if p[0] == "2007"]},
                             m, dt.datetime(2026, 11, 29, 3, 10, tzinfo=U))[0]["url"], "http://d/nhl07"),
        check("guide: a listing dated another day is ignored (falls back to default)",
              pick(wiz, dt.datetime(2026, 11, 28, 21, 50, tzinfo=U)), "http://d/espn2"),
        check("guide: 'Virginia Tech' alone doesn't count as both teams",
              L.guide_search(uva, epg, m, dt.datetime(2026, 11, 28, 21, tzinfo=U))[0], None),
        check("guide isn't used when a TV network is found",
              L.plan(ch, dict(gc, networks={"CARNHL": "Canes Team Feed"}), m3u=m, game=canes, epg=epg,
                     now=dt.datetime(2026, 11, 28, 23, 40, tzinfo=U))["url"], "http://d/team-feed"),
    ]


# Channel names as they appear in a real Dispatcharr profile.
PROFILE_M3U = """#EXTM3U
#EXTINF:-1,USA TNT(BK)
http://d/tnt
#EXTINF:-1,USA TBS
http://d/tbs
#EXTINF:-1,USA ACC NETWORK
http://d/accn
#EXTINF:-1,GO: NHL NETWORK
http://d/nhlnet
#EXTINF:-1,GO: BIG TEN
http://d/btn
#EXTINF:-1,YES NETWORK
http://d/yes
#EXTINF:-1,USA Network
http://d/usa
"""


def profile_tests():
    m = L.parse_m3u(PROFILE_M3U)
    url = lambda n: (L._find_channel(n, m) or {}).get("url")
    two = {"dispatcharr_m3u": "http://d:9191/output/m3u/Sports, http://d:9191/output/m3u/NHL"}
    pages = {"http://d:9191/output/m3u/Sports": "#EXTM3U\n#EXTINF:-1,USA TBS\nhttp://d/tbs\n",
             "http://d:9191/output/m3u/NHL": "#EXTM3U\n#EXTINF:-1,NHL 07\nhttp://d/nhl07\n"
                                             "#EXTINF:-1,TBS\nhttp://d/tbs\n"}
    real_text, real_epg = L._get_text, L.load_epg
    L._get_text = lambda u, ttl: pages[u]
    guides = {"http://g/ok": dict(names={"1": "NHL 07"}, progs=[("1", NOW, NOW, "NHL Hockey: A at B")])}

    def fake_epg(u):
        if u not in guides:
            raise OSError("guide down")
        return guides[u]
    L.load_epg = fake_epg
    logged = []
    try:
        merged = L.load_all_m3u(two)
        epg = L.load_all_epg(["http://g/down", "http://g/ok"], logged.append)
        try:
            L.load_all_epg(["http://g/down"])
            all_down = "no error"
        except OSError:
            all_down = "raised"
    finally:
        L._get_text, L.load_epg = real_text, real_epg
    return [
        check("'USA TNT(BK)' is TNT", url("TNT"), "http://d/tnt"),
        check("'USA TBS' is TBS", url("TBS"), "http://d/tbs"),
        check("'USA ACC NETWORK' is ACCN", url("ACCN"), "http://d/accn"),
        check("'GO: NHL NETWORK' is NHL NET", url("NHL NET"), "http://d/nhlnet"),
        check("'GO: BIG TEN' is BTN", url("BTN"), "http://d/btn"),
        check("'YES NETWORK' is YES", url("YES"), "http://d/yes"),
        check("'USA Network' keeps its name", (L.tokens("USA Network"), url("USA NET")),
              (["USA", "NETWORK"], "http://d/usa")),
        check("several playlists: one guide per profile", L.epg_urls(two),
              ["http://d:9191/output/epg/Sports", "http://d:9191/output/epg/NHL"]),
        check("explicit guide URL wins", L.epg_urls(dict(two, dispatcharr_epg="http://x/epg")), ["http://x/epg"]),
        check("several playlists merged, duplicates once", [c["url"] for c in merged],
              ["http://d/tbs", "http://d/nhl07"]),
        check("one guide down: the others still used, and logged", (len(epg["progs"]), len(logged)), (1, 1)),
        check("every guide down: error", all_down, "raised"),
    ]


# Event playlist (Dispatcharr's LiveTV profile), real names from 2026-11-28 plus traps.
EVENTS_M3U = """#EXTM3U
#EXTINF:-1,US (ESPN+ 141): Ottawa Senators vs. Carolina Hurricanes Oct 10 7:00PM ET (2026-10-10 19:00:00) [1080p]
http://d/ep141-old
#EXTINF:-1,US (ESPN+ 280): Ottawa Senators vs. Carolina Hurricanes Nov 28 6:30PM ET (2026-11-28 18:30:15) [1080p]
http://d/ep280
#EXTINF:-1,NHL: 07 - 7pm Senators @ Hurricanes [1080p]
http://d/nhl07-event
#EXTINF:-1,NHL TEAM: CAROLINA HURRICANES [1080p]
http://d/canes-team
#EXTINF:-1,US (ESPN+ 300): Miami Hurricanes vs. Duke Blue Devils (2026-11-28 20:00:00) [1080p]
http://d/miami
#EXTINF:-1,US (ESPN+ 301): Carolina Panthers vs. Atlanta Falcons (2026-11-29 13:00:00) [1080p]
http://d/panthers
#EXTINF:-1,US (ESPN+ 302): Western Carolina vs. Virginia (2026-12-13 12:00:00) [1080p]
http://d/wcu
#EXTINF:-1,US (Peacock 090): Canes Corso Dog Show [1080p]
http://d/dogs
"""
NHL_TEAMS = [dict(name="Carolina Hurricanes"), dict(name="Ottawa Senators"), dict(name="New York Rangers")]


def event_tests():
    pool = L.parse_m3u(EVENTS_M3U)
    words = ["Canes", "Hurricanes", "Carolina"]
    nhl = [c["url"] for c in L.league_games(pool, words, "hockey/nhl", NHL_TEAMS)]
    game = L.parse_game(SCHED, "7", NOW)                    # Senators at Hurricanes, 11-29 00:00Z
    ch = dict(CH, event_words="Canes, Hurricanes, Carolina")
    evs = L.league_games(pool, words, "hockey/nhl", NHL_TEAMS)
    p = L.plan(ch, {"networks": {}}, m3u=M[:1], game=game, epg={"names": {}, "progs": []}, events=evs)
    rangers = dict(game, name="Carolina Hurricanes at New York Rangers",
                   teams=[["Hurricanes", "Carolina"], ["Rangers", "New York"]])
    p_none = L.plan(ch, {"networks": {}}, m3u=M[:1], game=rangers, epg={"names": {}, "progs": []}, events=evs)
    return [
        check("event words: NHL games naming Canes/Hurricanes/Carolina, nothing else", nhl,
              ["http://d/ep141-old", "http://d/ep280", "http://d/nhl07-event", "http://d/canes-team"]),
        check("event words from settings text", L.event_words(ch), words),
        check("all matching event channels are reported", len(p["events"]), 4),
        check("today's ESPN+ event is used, not October's", (p["network"], p["url"]),
              ("event channel", "http://d/ep280")),
        check("no event names tonight's opponent: falls back to default", p_none["url"], "http://d/espn2"),
        check("no words set: event playlists ignored", L.find_events(CH, {"dispatcharr_events": "http://x"}), []),
    ]


def main():
    g = L.parse_game(SCHED, "7", NOW)
    p_local = L.plan(CH, {"networks": {"CARNHL": "Canes Team Feed"}}, m3u=M, game=g)
    p_event = L.plan(CH, {"networks": {}}, m3u=M, game=g)
    p_off = L.plan(CH, {"networks": {"CARNHL": ""}}, m3u=M, game=g)
    # No team set, so nothing is looked up (game=None alone would ask ESPN live).
    p_none = L.plan(dict(CH, espn={}), {"networks": {}}, m3u=M, game=None)
    p_url = L.plan(dict(CH, default_network="ESPN"), {"networks": {"ESPN": "http://legacy/espn"}},
                   m3u=[], game=None)
    nat = L.parse_game(dict(events=[event("2026-11-28T22:30Z", "in", CANES,
                                          [("National", "FS1", "TV"), ("Away", "OTTNHL", "TV")])]), "7", NOW)
    p_nat = L.plan(CH, {"networks": {}}, m3u=M, game=nat)
    results = [
        check("skips finished games, picks tonight's", g and g["start"], "2026-11-29T00:00Z"),
        check("own local feed is tried first", [c["name"] for c in p_local["candidates"]],
              ["CARNHL", "ESPN+", "OTTNHL"]),
        check("mapped team feed is used", p_local["url"], "http://d/team-feed"),
        check("event channel naming both teams is the fallback", p_event["url"], "http://d/eplus7"),
        check("empty mapping disables a network", p_off["url"], "http://d/eplus7"),
        check("default network when there's no game", (p_none["url"], p_none["game"]), ("http://d/espn2", None)),
        check("legacy name -> URL networks still work", p_url["url"], "http://legacy/espn"),
        check("national broadcast matched through IPTV decoration", p_nat["url"], "http://d/fs1"),
        check("tokens strip prefixes and HD", L.tokens("US: ESPN 2 HD"), ["ESPN", "2"]),
        check("ESPN+ is not ESPN", L.norm("ESPN+") == L.norm("ESPN"), False),
        check("game too far ahead is ignored",
              L.parse_game(SCHED, "7", dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)), None),
    ] + guide_tests() + profile_tests() + event_tests()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
