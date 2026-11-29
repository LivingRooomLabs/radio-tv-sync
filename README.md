# Radio TV Sync

Watch a game on TV with your **local radio call** in place of the TV announcers,
automatically lined up with the picture.

Radio play-by-play is often better than the national TV call, but the radio web
stream usually runs 5 to 60+ seconds away from the TV picture. Radio TV Sync
measures that gap by matching arena sound (horns, buzzers, PA music, crowd) that
both broadcasts pick up, and keeps the radio locked to the video. There is no
manual nudging.

It comes in two modes:

| | **Channel mode** (recommended) | **Browser mode** |
|---|---|---|
| You watch on | Any IPTV player: Channels DVR, Jellyfin, Plex (through Dispatcharr), TiviMate, VLC | A TV streaming from your PC with Sunshine and Moonlight, or the PC itself |
| Video comes from | An IPTV stream you already have, for example from [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) | Any site that plays in a browser |
| Runs on | Docker (Linux, NAS, VM), or Python on Windows, macOS or Linux | Windows only |
| Output | A new channel (M3U) with the radio on audio track 1 and the TV audio on track 2 | The radio, played to an audio device, in sync with the browser |

Radio TV Sync does not host or provide any video or audio. You bring your own TV
service and the radio station's public web stream, and everything is processed
locally on your own network.

---

## How the sync works

- Both feeds are cut down to 8 kHz mono and compared with GCC-PHAT
  cross-correlation, over the TV's full mix and its side channel (L−R, which
  removes centre-panned TV announcers).
- It **only locks once the same delay holds across about a minute** of separate
  measurements, so an ad that airs on both feeds can't fool it.
- It re-checks every few seconds and follows any shift, for example after a stream
  hiccup.
- **Until it's locked you hear the TV audio**, so you never get out-of-sync radio.
- **When the radio is behind the TV**:
  - Channel mode holds the video back once, by just enough.
  - Browser mode pauses the browser video briefly through Windows media
    controls.
- In channel mode all timing is by sample count on the stream's own timeline. On a
  known-answer test, the output tracks line up to within a millisecond.

---

## Channel mode (Docker)

Radio TV Sync reads a TV stream (for example ESPN from Dispatcharr), adds the
synced radio, and serves the result as a new channel. Add its playlist to your
IPTV player and tune to it.

```
IPTV stream (video + TV audio) ──► Radio TV Sync ──► http://HOST:8766/channels.m3u
Radio station web stream ───────►  (sync engine)       9001 "UVA + Radio", ...
```

The video is passed through untouched. The output has:
- **Audio track 1, "Radio":** the synced radio call (AAC). It plays the TV audio
  until sync is locked.
- **Audio track 2, "TV":** the original TV audio.

### Setup

You need Docker and a Dispatcharr server. No other files are needed: the
published image is pulled from `ghcr.io/livingrooomlabs/radio-tv-sync` (amd64
and arm64).

1. **Get the compose file** onto your Docker host, in a new folder:
   ```sh
   mkdir radio-tv-sync && cd radio-tv-sync
   curl -O https://raw.githubusercontent.com/LivingRooomLabs/radio-tv-sync/main/docker-compose.yml
   ```
   Or clone the repo (`git clone https://github.com/LivingRooomLabs/radio-tv-sync.git`)
   to build the image yourself with `docker compose build`.
2. **Start it:**
   ```sh
   docker compose up -d
   ```
   On first start it creates empty settings files in `./data`.
3. **Open the settings page** at `http://HOST:8766/settings`, where HOST is your
   Docker host's LAN address. **Create a settings password** when it asks (any
   user name works when your browser asks for it later).
4. **Fill in the settings** (see [Settings page](#settings-page)):
   - **Server:** your Docker host's LAN address, which goes in the playlist so
     your IPTV player can reach the channels.
   - **TV source:** Dispatcharr's playlist, `http://DISPATCHARR:9191/output/m3u`,
     or, to search only some channels, one or more Dispatcharr profile playlists
     separated by spaces (`…/output/m3u/Sports …/output/m3u/NHL`).
   - **Radio stations:** see [Finding radio stream URLs](#finding-radio-stream-urls).
   - **Channels:** one per team.
5. **Add the playlist** `http://HOST:8766/channels.m3u` to your IPTV player.
   - In Channels DVR: **Settings → Sources → Add Source → Custom Channels**, format
     **MPEG-TS**, and choose to prefer channel numbers from the M3U. For listings,
     set the source's **XMLTV guide** to `http://HOST:8766/epg.xml` (see
     [TV guide](#tv-guide)).
6. **Check the status page** at `http://HOST:8766/`, which also works on a
   phone. Tune the channel a few minutes before the game; it shows **Listening
   for a match** and then **Synced**, usually within a minute or two of game
   action.

To update later: `docker compose pull && docker compose up -d`. Your settings
in `./data` are kept.

### Settings page

`http://HOST:8766/settings` works on a phone or a computer. Changes are saved to
`data/config.json` and `data/channels.json` and take effect without a restart.

- **Channels:** one per team. Pick the team by name (sport, then start typing),
  its radio station, and a channel name and number. Changing a channel's station
  switches the radio right away. **Today's game** shows the game ESPN lists, each
  network it's on, which Dispatcharr channel each one matched, and any event
  channels found. **Event channel words** (e.g. `Canes, Hurricanes, Carolina`)
  pick the team's games out of the event playlists (see
  [How games are matched](#how-games-are-matched-to-channels)).
- **Channel numbers:** every channel's number in one place, such as `9001` or
  `1.1`. Two channels can't share one. Refresh the playlist in your IPTV player
  afterwards.
- **Radio stations:** add, edit or delete stations. **Test stream** checks that
  a URL plays before you save it. Editing a station's URL reconnects every
  channel using it.
- **TV source:** the Dispatcharr playlist (one or more) and guide URLs, optional
  event playlists, and any network mappings (below).
- **Server:** the address used in the playlist, and the settings password.

The settings page always needs a password. You create it on your first visit,
and it's stored hashed in `data/channels.json`. To set it from Docker instead,
put it in `GRS_ADMIN_PASSWORD` in `docker-compose.yml`. Forgot it? Delete the
`admin_password_hash` line from `data/channels.json` and restart; the page asks
for a new one. The status page, playlist and channel streams don't need the
password, so IPTV players can reach them.

### TV guide

`http://HOST:8766/epg.xml` is an XMLTV guide for the channels, built from each
team's ESPN schedule for the next two weeks; the playlist points to it
(`url-tvg`), and Channels DVR can read it as the source's XMLTV guide.

- **Games** are titled by sport (`NHL Hockey`, `College Basketball`) with the
  matchup as the episode (`Ottawa Senators at Carolina Hurricanes`), and list
  the radio station and TV networks. A game still on past its slot (overtime)
  keeps its block.
- **Between games** the blocks are titled with the next game, so the guide grid
  shows it: `Next: Hurricanes at Rangers, Mon 11/30 7:00 PM` (US Eastern). With
  no game in the two weeks, they show the channel name.
- ESPN is re-read at most every 30 minutes; the guide is rebuilt every 15.

### Finding radio stream URLs

A station's stream URL is the direct link to its audio, not the web page with
the player on it. It usually ends in `.aac`, `.mp3` or `.m3u8`, or has `/stream`
or `/live` in it. Some ways to find one:

- **Team radio networks.** Many teams' websites have a "Listen live" or radio
  page. These streams are often the most reliable source, since local stations
  sometimes black out game audio online.
- **The station's own site.** Open its "Listen live" player, then your browser's
  developer tools (F12) → **Network** tab, filter by **Media**, and press play.
  The request that keeps downloading is the stream; copy its URL.
- **Directories:** [radio-browser.info](https://www.radio-browser.info/) lists
  direct stream URLs for many stations.
- **Streaming platforms** such as iHeartRadio, Audacy or TuneIn often don't
  publish a direct URL, and their links can expire. Check whether the station
  also has its own stream.

Paste the URL into **Radio stations** on the settings page and press **Test
stream**. If it plays there, the app can use it.

### How games are matched to channels

1. The app reads the team's ESPN schedule and finds today's game (live, or
   starting within 6 hours). ESPN lists every broadcast of it: national TV,
   local broadcast, regional sports networks and streaming services, each tagged
   **National**, **Home** or **Away**.
2. Each broadcast name is looked up in your Dispatcharr channel list. Matching
   ignores IPTV decoration such as `US:`, channel-number prefixes and `HD`, so
   ESPN's `ESPN2` matches a Dispatcharr channel called `US: ESPN 2 HD`.
3. For TV networks found that way, your team's own local feed is tried first,
   then the national broadcast, then the opponent's local feed.
4. If no TV network is found (typical for streaming services, league packages
   and team feeds, which play on rotating event channels such as `NHL 07`), the
   app searches **Dispatcharr's guide** for a programme naming both teams that is
   on now or starts within 30 minutes, and uses that channel. Guide entries
   marked `Upcoming:` or `Ended:`, or dated another day, rank lower or are
   skipped.
5. Next, the **event playlists** (`dispatcharr_events`, e.g. a Dispatcharr
   profile holding thousands of ESPN+ or Peacock event channels) are searched by
   name: every channel that names one of the channel's **event words** and is a
   game in the team's league (its name says the league, like `NHL`, or names one
   of its teams in full, like `Ottawa Senators`) is listed, and the one that also
   names today's opponent, and isn't dated another day, is used. So the words
   `Canes, Hurricanes, Carolina` find `US (ESPN+ 280): Ottawa Senators vs.
   Carolina Hurricanes` but not the Miami Hurricanes or the Carolina Panthers.
6. If that fails too: a Dispatcharr channel named like the streaming service, a
   channel whose name mentions both teams, then the channel's
   `default_network`.

The guide is read from each playlist's own Dispatcharr guide
(`…/output/m3u/NHL` → `…/output/epg/NHL`; the full playlist → `…/output/epg`),
unless you set other URLs (`dispatcharr_epg`). It's large, so it's kept for 15
minutes between reads; the first tune after that waits a few seconds for it.

Names ESPN uses that don't match your Dispatcharr channel names on their own,
usually local stations and regional networks, go under **Network mappings**
(`networks` in `channels.json`):

```json
"networks": {
  "FOX": "YOUR LOCAL FOX STATION",
  "MNMT2": "Monumental Sports Network 2"
}
```

The value is a Dispatcharr channel name, or a stream URL. An empty value tells
the app never to use that network. **Today's game** on the settings page shows
ESPN's exact names and has a **Map it** button for any that didn't match. A
channel can also have its own `networks` that override the shared ones.

### Different games, different feeds

Nothing about one game's feed is remembered for the next. Each time a channel is
tuned, the lookup starts again from that day's ESPN broadcast list, your current
Dispatcharr channels and the current guide. So the same team channel can play
ESPN one night, a local station the next, and a league-package event channel
(`NHL 07` tonight, `NHL 03` next week) after that, with nothing to change.

| How the game is shown | What happens |
|---|---|
| National TV (ESPN, TNT, ABC, FOX…) | Matched to your Dispatcharr channel by name. Map it once if your channel names are unusual. |
| Local broadcast station | Used if you've mapped ESPN's name for it once; otherwise usually found through the guide. |
| Streaming service, league package, team feed | Found through the guide on whichever event channel has it that day. |
| A feed your provider doesn't carry | Nothing matches, so the channel's `default_network` plays (probably the wrong game). |

The guide search needs:
- **Both teams named** in the guide entry, by nickname (`Hurricanes`), city
  (`Carolina`) or a 3+ letter abbreviation (`CAR`). Two-letter abbreviations
  such as `VT` aren't used.
- **An entry on now or within 30 minutes.** Some providers only label event
  channels close to game time.
- **The team's league on ESPN**, for the schedule.

**Known limit:** the source is chosen when the stream starts, and again only if
it drops or stalls for 20 seconds. If you tune in well before the game, before
the event channel shows up in the guide, the channel falls back to
`default_network` and stays there until it reconnects. Tune in within about 30
minutes of the start, or re-tune once the game is near.

### Finding ESPN team IDs

The settings page looks these up for you. To edit `channels.json` by hand: a
team's page on espn.com shows its ID in the URL. For example,
`https://www.espn.com/mens-college-basketball/team/_/id/258/virginia-cavaliers`
gives `258`.

The sport path is the part of the ESPN API path, for example:
- `basketball/mens-college-basketball`
- `hockey/nhl`
- `football/nfl`
- `basketball/nba`

### Running without Docker

You need Python 3.11+ and ffmpeg on the PATH. Then (settings files are created
next to the code on first start):

```sh
pip install -r requirements-channel.txt
python -m radiosync.channel
```

On Windows, `start_channels.bat` does the same thing from a `.venv` folder.

---

## Browser mode (Windows)

Play the game in a browser on a Windows PC. Radio TV Sync captures the browser's
audio, plays the synced radio in its place, and you watch on the PC or stream it
to a TV with [Sunshine](https://github.com/LizardByte/Sunshine) and
[Moonlight](https://moonlight-stream.org/).

```
Browser (game, fullscreen) ──audio──► virtual cable A (silent) ──► Radio TV Sync
Radio web stream ──► 5-min buffer ──►      (sync engine)      ──► virtual cable B
PC screen + cable B audio ──► Sunshine ──network──► Moonlight on the TV
Phone browser ──► remote page (station, volume, status)
```

### Setup

1. **Two virtual audio devices.**
   - [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) works, or Steam's
     "Steam Streaming Microphone/Speakers" if Steam is installed.
   - Clone the repo, copy `config.example.json` to `config.json`, and put the
     devices' names in it under `devices`:
     - **`tv_capture`:** the device the browser plays into.
     - **`radio_output`:** the device the app plays the radio to.
2. **Route the browser's sound** to `tv_capture`: **Windows Settings → System →
   Sound → Volume mixer → your browser → Output device**. Use a browser you
   dedicate to games, so normal browsing isn't affected.
3. **Install the app:**
   - Python 3.11+, then `py -m venv .venv` and
     `.venv\Scripts\pip install -r requirements.txt`.
   - ffmpeg on the PATH (`winget install ffmpeg`).
4. **Streaming to a TV (optional):**
   - Install Sunshine and set its audio sink to `radio_output`.
   - On the TV, install Moonlight and pair it, and leave **Play audio on PC** off.

### Game day

1. Run `start.bat`. When Windows Firewall asks, allow Python on **private
   networks**, so your phone can reach the remote.
2. On your phone, open the address it prints (e.g. `http://192.168.1.50:8765/`)
   and pick the station.
3. Open the game in the browser, fullscreen.
4. The remote shows **Finding sync** (you hear TV audio meanwhile), then
   **Synced**.

The remote's controls:
- **Edit stations:** add, edit, test or delete radio stations. Saved to
  `config.json`.
- **Radio volume.**
- **Crowd from TV:** blends in TV arena sound with the centre-panned TV announcers
  removed.
- **Manual override** (collapsed): earlier/later controls and **Start sync
  over**, for the rare case you need them.

---

## Notes and limits

- **Radio blackouts:** some stations replace game audio on their web stream for
  rights reasons. If you hear filler instead of the game, the web stream is
  blacked out for that game. Team or league radio-network streams are often the
  most reliable source.
- **Shared sound is needed:** matching needs some arena sound in both feeds. If
  it can't lock, you keep hearing the TV audio rather than out-of-sync radio.
- **How far behind the radio can be:** channel mode holds the video back up to
  `max_feed_delay_s` (150 s by default). Browser mode buffers 5 minutes of radio
  (`buffer_seconds`).
- **Trademarks:** network and team names in the examples are for illustration
  only. This project isn't affiliated with any broadcaster, league or team.

## Tests

- `python tests/test_lookup.py`: game lookup and Dispatcharr channel matching,
  offline.
- `python tests/test_epg.py`: the XMLTV guide, offline.
- `python tests/test_settings.py`: settings checks such as channel numbers.
- `python tests/test_sync_offline.py <dir>`: matcher accuracy on recordings.
- `python tests/e2e_sim.py <tv_delay> <radio_delay> [--pause-test]`: end-to-end
  alignment test of browser mode, using virtual devices.

## License

[GNU AGPL-3.0](LICENSE). You may use, change and share this software, but if you distribute it, or run a modified version as a network service, you must publish your full source code under the same license.
