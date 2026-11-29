"""Offline tests for the XMLTV guide (/epg.xml).

Run:  python tests/test_epg.py
The ESPN data below follows the shape of the real team-schedule API.
"""
import datetime as dt
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radiosync import epg  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 28, 23, 0, tzinfo=UTC)


def team(tid, name, side, location=None, short=None):
    t = dict(id=tid, displayName=name, logos=[dict(href=f"http://logo/{tid}.png")])
    if location:
        t.update(location=location, shortDisplayName=short)
    return dict(id=tid, homeAway=side, team=t)


def event(date, state, name, comps, bcs):
    return dict(name=name, date=date, competitions=[dict(
        status=dict(type=dict(state=state)), competitors=comps,
        broadcasts=[dict(media=dict(shortName=b)) for b in bcs])])


CANES = dict(events=[
    event("2026-11-26T00:00Z", "post", "Flyers at Hurricanes",
          [team("7", "Carolina Hurricanes", "home"), team("15", "Philadelphia Flyers", "away")], ["TNT"]),
    event("2026-11-29T00:00Z", "in", "Ottawa Senators at Carolina Hurricanes",
          [team("7", "Carolina Hurricanes", "home", "Carolina", "Hurricanes"),
           team("14", "Ottawa Senators", "away", "Ottawa", "Senators")],
          ["ESPN+", "CARNHL"]),
    event("2026-12-01T00:00Z", "pre", "Carolina Hurricanes at New York Rangers",
          [team("7", "Carolina Hurricanes", "away", "Carolina", "Hurricanes"),
           team("13", "New York Rangers", "home", "New York", "Rangers")],
          ["ESPN+", "MSG", "CARNHL"]),
    event("2027-01-30T00:00Z", "pre", "Too far ahead",
          [team("7", "Carolina Hurricanes", "home"), team("1", "Boston Bruins", "away")], []),
])
UVA = dict(events=[
    event("2026-12-03T00:15Z", "pre", "Kentucky Wildcats at Virginia Cavaliers",
          [team("258", "Virginia Cavaliers", "home", "Virginia", "Virginia"),
           team("96", "Kentucky Wildcats", "away", "Kentucky", "Kentucky")], ["ESPN"]),
])
CHANNELS = [
    dict(key="canes", name="Canes + Radio", sport="hockey/nhl", team_id="7", station="99.9 The Fan"),
    dict(key="uva", name="UVA + Radio", sport="basketball/mens-college-basketball", team_id="258",
         station="WINA"),
    dict(key="none", name="No Team", sport=None, team_id=None, station=None),
]


def schedules(sport, team_id):
    return {"7": CANES, "258": UVA}[team_id]


def parse(xml):
    root = ET.fromstring(xml)
    t = lambda s: dt.datetime.strptime(s, "%Y%m%d%H%M%S %z")
    progs = {}
    for p in root.iter("programme"):
        progs.setdefault(p.get("channel"), []).append(dict(
            start=t(p.get("start")), stop=t(p.get("stop")), title=p.findtext("title"),
            sub=p.findtext("sub-title"), desc=p.findtext("desc"),
            cats=[c.text for c in p.findall("category")], live=p.find("live") is not None))
    return root, progs


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n      got  {got!r}\n      want {want!r}"))
    return ok


def contiguous(ps):
    return all(a["stop"] == b["start"] for a, b in zip(ps, ps[1:])) and all(p["stop"] > p["start"] for p in ps)


def main():
    root, progs = parse(epg.build(CHANNELS, schedules, NOW))
    canes, uva, none = progs["grs-canes"], progs["grs-uva"], progs["grs-none"]
    games = [p for p in canes if p["sub"]]
    tonight = games[0]
    uva_game_start = [p for p in uva if p["sub"]][0]["start"]
    late = NOW.replace(hour=2) + dt.timedelta(days=1, minutes=50)   # 02:50 UTC, game still on
    _, p_ot = parse(epg.build(CHANNELS[:1], schedules, late))
    ot = [p for p in p_ot["grs-canes"] if p["sub"] and "Senators" in p["sub"]][0]
    failed = []
    _, p_fail = parse(epg.build(CHANNELS[:1], lambda s, t: 1 / 0, NOW, failed.append))
    results = [
        check("channel ids match the playlist", sorted(c.get("id") for c in root.iter("channel")),
              ["grs-canes", "grs-none", "grs-uva"]),
        check("channel names", root.find("channel[@id='grs-canes']/display-name").text, "Canes + Radio"),
        check("games in the window (old and far-off ones left out)", [p["sub"] for p in games],
              ["Ottawa Senators at Carolina Hurricanes", "Carolina Hurricanes at New York Rangers"]),
        check("game title by sport", (tonight["title"], [p for p in uva if p["sub"]][0]["title"]),
              ("NHL Hockey", "College Basketball")),
        check("NHL block is 3 h from puck drop", (tonight["start"], tonight["stop"] - tonight["start"]),
              (dt.datetime(2026, 11, 29, 0, 0, tzinfo=UTC), dt.timedelta(hours=3))),
        check("college basketball block is 2 h", [p["stop"] - p["start"] for p in uva if p["sub"]],
              [dt.timedelta(hours=2)]),
        check("sports categories and live tag", (tonight["cats"], tonight["live"]),
              (["Sports", "Sports event", "Hockey"], True)),
        check("description names radio and TV", tonight["desc"],
              "Ottawa Senators at Carolina Hurricanes. Radio call: 99.9 The Fan. TV: ESPN+, CARNHL."),
        check("filler is titled with the next game (pro: nicknames), then the channel name",
              list(dict.fromkeys(p["title"] for p in canes if not p["sub"])),
              ["Next: Senators at Hurricanes, Sat 11/28 7:00 PM",
               "Next: Hurricanes at Rangers, Mon 11/30 7:00 PM", "Canes + Radio"]),
        check("college filler title uses school names",
              {p["title"] for p in uva if not p["sub"] and p["start"] < uva_game_start},
              {"Next: Kentucky at Virginia, Wed 12/2 7:15 PM"}),
        check("filler says what's next", [p["desc"] for p in canes if not p["sub"]][0].startswith(
              "No game on. Next: Ottawa Senators at Carolina Hurricanes"), True),
        check("neutral site is 'vs.'", epg._matchup(dict(neutralSite=True, competitors=[
              team("258", "Virginia Cavaliers", "home", "Virginia", "Virginia"),
              team("96", "Kentucky Wildcats", "away", "Kentucky", "Kentucky")]),
              "basketball/mens-college-basketball"), "Kentucky vs. Virginia"),
        check("no short names from ESPN: full names", epg._matchup(dict(competitors=[
              team("7", "Carolina Hurricanes", "home"), team("15", "Philadelphia Flyers", "away")]),
              "hockey/nhl"), "Philadelphia Flyers at Carolina Hurricanes"),
        check("no gaps or overlaps (canes)", contiguous(canes), True),
        check("no gaps or overlaps (uva)", contiguous(uva), True),
        check("filler blocks are at most 4 h",
              max(p["stop"] - p["start"] for p in canes if not p["sub"]) <= dt.timedelta(hours=4), True),
        check("guide covers 12 h back to 14 days ahead", (canes[0]["start"], canes[-1]["stop"]),
              (NOW - dt.timedelta(hours=12), NOW + dt.timedelta(days=14))),
        check("channel without a team gets filler only", ({p["title"] for p in none}, contiguous(none)),
              ({"No Team"}, True)),
        check("a game running long keeps its block", ot["stop"] > late, True),
        check("ESPN failure: filler only, logged", ({p["title"] for p in p_fail["grs-canes"]}, len(failed)),
              ({"Canes + Radio"}, 1)),
    ]
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
