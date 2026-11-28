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

1. **Get the code** onto your Docker host:
   ```sh
   git clone https://github.com/LivingRooomLabs/radio-tv-sync.git
   cd radio-tv-sync
   mkdir data
   cp config.example.json data/config.json
   cp channels.example.json data/channels.json
   ```
2. **Edit `data/config.json`:** list your radio stations under `stations`, each
   with a name and a stream URL. The `devices` section is only used by browser
   mode.
3. **Edit `data/channels.json`:**
   - **`public_host`:** your Docker host's LAN IP. It's what your IPTV player uses
     to reach the app.
   - **`networks`:** a stream URL for each TV network. In Dispatcharr these are
     the `/proxy/ts/stream/<uuid>` URLs from its M3U output
     (`http://DISPATCHARR:9191/output/m3u`).
   - **`channels`:** the output channels. Each one has:
     - a name and channel number;
     - a radio station (`station`, a key from `config.json`);
     - a team, given as an ESPN sport path and team ID, so the app can look up
       which network today's game is on;
     - a fallback `default_network`.
4. **Start it:**
   ```sh
   docker compose up -d
   ```
5. **Add the playlist** `http://HOST:8766/channels.m3u` to your IPTV player.
   - In Channels DVR: **Settings → Sources → Add Source → Custom Channels**, format
     **MPEG-TS**, and choose to prefer channel numbers from the M3U.
6. **Check the status page** at `http://HOST:8766/`, which also works on a
   phone. Tune the channel a few minutes before the game; it shows **Listening
   for a match** and then **Synced**, usually within a minute or two of game
   action.

### Finding ESPN team IDs

A team's page on espn.com shows its ID in the URL. For example,
`https://www.espn.com/mens-college-basketball/team/_/id/258/virginia-cavaliers`
gives `258`.

The sport path is the part of the ESPN API path, for example:
- `basketball/mens-college-basketball`
- `hockey/nhl`
- `football/nfl`
- `basketball/nba`

### Running without Docker

You need Python 3.11+ and ffmpeg on the PATH. Then:

```sh
pip install -r requirements-channel.txt
python -m radiosync.channel --config config.json --channels channels.json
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
   - Put their names in `config.json` under `devices`:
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

- `python tests/test_sync_offline.py <dir>`: matcher accuracy on recordings.
- `python tests/e2e_sim.py <tv_delay> <radio_delay> [--pause-test]`: end-to-end
  alignment test of browser mode, using virtual devices.

## License

[GNU AGPL-3.0](LICENSE). You may use, change and share this software, but if you distribute it, or run a modified version as a network service, you must publish your full source code under the same license.
