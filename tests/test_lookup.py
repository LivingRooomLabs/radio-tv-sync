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


def main():
    g = L.parse_game(SCHED, "7", NOW)
    p_local = L.plan(CH, {"networks": {"CARNHL": "Canes Team Feed"}}, m3u=M, game=g)
    p_event = L.plan(CH, {"networks": {}}, m3u=M, game=g)
    p_off = L.plan(CH, {"networks": {"CARNHL": ""}}, m3u=M, game=g)
    p_none = L.plan(CH, {"networks": {}}, m3u=M, game=None)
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
    ] + guide_tests()
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
