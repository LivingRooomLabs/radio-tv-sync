"""Channel mode: serve "<team> + Radio" live channels for Channels DVR.

Run:  python -m radiosync.channel [--port 8766]

For each channel, the ESPN stream for the game is pulled from Channels DVR
(Dispatcharr source). Its own audio is used to find the radio offset with the
same matcher as the desktop app, and the stream is re-served with the video
untouched and the synced radio as the first audio track (TV audio kept as a
second track). Until the sync is confirmed, the "radio" track carries the TV
audio, so nothing plays out of step.

Pipeline per channel (all timing is by sample count, not wall clock):

  source TS --HTTP--> feeder (optional hold-back) --stdin--> ffmpeg
      ffmpeg output A: video copy + audio from Python (tcp) --stdout--> clients
      ffmpeg output B: source audio decoded f32le --tcp--> Python matcher
  Python writes, for each block of decoded source audio, the matching block
  of output audio back into ffmpeg (input 1), so output sample n always lines
  up with the video frame at source time n / 48000.

If the radio arrives *behind* the video, the feeder holds the source back
(the picture freezes once, for that long) instead of pausing a browser.
"""
import argparse
import base64
import collections
import hmac
import html
import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

from . import configstore, epg, lookup
from .engine import BLOCK, CH, DEBUG, SR, Engine

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("GRS_DATA", ROOT))   # config + per-channel settings (a volume in Docker)
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PREROLL = SR // 2          # silence written ahead so ffmpeg can open input 1
AAC_PRIME = 1024           # the AAC encoder delays its track by this much (measured): start it early


class _NoTv:
    error = None

    def stop(self):
        pass


# --------------------------------------------------------------------------
# Sync engine fed from the stream's own audio
# --------------------------------------------------------------------------
class ChannelEngine(Engine):
    def __init__(self, cfg, settings_path, station, log_prefix, need_delay):
        super().__init__(cfg, settings_path)
        self.settings["station"] = None
        self.station_key = station
        self.need_delay = need_delay      # callback(seconds) -> seconds actually added
        self._prefix = log_prefix
        base_log = self.log
        self.log = lambda m: base_log(f"[{self._prefix}] {m}")
        self._prev_r = None               # radio index that would continue the last block
        self._prev_radio = False
        self._short = 0                   # frames of locked output the radio couldn't cover

    def start(self):
        self.tv = _NoTv()
        threading.Thread(target=self._sync_loop, daemon=True).start()
        self.set_station(self.station_key)

    def stop(self):
        self._stop.set()
        if self.radio_src:
            self.radio_src.stop()

    def _lat(self):
        return 0

    def new_stream(self):
        """A new source stream starts: keep the radio buffer, drop TV evidence."""
        self.meas.clear()
        self.lock_dc = None
        self.read_pos = None
        self._prev_r = None
        self._prev_radio = False
        self.resume_tv8 = self.tv8.end
        self.diverging = False
        self.behind_s = None
        if self.station and self.settings["auto"]:
            self.state = "acquiring"
            self.message = "Listening for a match"

    def process(self, x):
        """Take a block of decoded source audio; return the output audio for
        exactly the same frames."""
        n = len(x)
        e = self.tv48.end
        self._on_tv(x, time.monotonic())
        s = self.settings
        self.levels["tv"] = float(np.sqrt(np.mean(x ** 2)))

        radio = None
        if self.state == "locked" and self.lock_dc is not None:
            r0 = e + self.lock_dc - int(s["trim_ms"] / 1000 * SR)
            if r0 >= self.radio48.start and r0 + n <= self.radio48.end:
                radio = self.radio48.read(r0, n)
                if self._prev_r is not None and self._prev_r != r0:   # offset moved
                    old = self.radio48.read(self._prev_r, n)
                    f = np.linspace(0, 1, n, dtype=np.float32)[:, None]
                    radio = old * (1 - f) + radio * f
                self._prev_r = r0 + n
                self._short = 0
            else:
                self._short += n
                self._prev_r = None
                if self._short >= SR and r0 + n > self.radio48.end:
                    behind = (r0 + n - self.radio48.end) / SR
                    self._short = 0
                    self.log(f"radio fell {behind:.1f} s behind the video")
                    self._auto_pause(behind + 2.0)
        else:
            self._prev_r = None

        if radio is not None:
            out = radio * s["radio_gain"]
            self.levels["radio"] = float(np.sqrt(np.mean(radio ** 2)))
            if s["crowd_gain"] > 0:
                side = (x[:, 0] - x[:, 1]) * 0.5
                out = out + side[:, None] * s["crowd_gain"]
            if not self._prev_radio:          # TV -> radio: crossfade in
                f = np.linspace(0, 1, n, dtype=np.float32)[:, None]
                out = x * (1 - f) + out * f
            self._prev_radio = True
        else:
            out = x.copy()
            if self._prev_radio:
                self._prev_radio = False
        np.clip(out, -1, 1, out=out)
        return out.astype(np.float32)

    def _auto_pause(self, secs):
        if self.pausing:
            return
        self.pausing = True
        added = self.need_delay(secs)

        def done():
            time.sleep(max(added, 0) + 4.0)   # let the held-back audio reach the matcher
            self.pausing = False
            self.force_sync.set()

        if added <= 0:
            self.message = (f"Radio is about {secs:.0f} s behind the video and the "
                            f"hold-back limit is reached")
        else:
            self.message = f"Radio is behind: holding the picture {added:.0f} s so it can catch up"
            self.log(f"holding the source back {added:.1f} s for the radio")
        threading.Thread(target=done, daemon=True).start()


# --------------------------------------------------------------------------
# Stream pipeline for one channel
# --------------------------------------------------------------------------
class Channel:
    def __init__(self, key, ccfg, gcfg, main_cfg, log):
        self.key, self.ccfg, self.gcfg = key, ccfg, gcfg
        self.engine = ChannelEngine(main_cfg, DATA / f"settings_ch_{key}.json",
                                    ccfg["station"], key, self._need_delay)
        self.log = self.engine.log
        self.clients = []
        self._lock = threading.Lock()
        self.feed_delay = float(gcfg.get("start_feed_delay_s", 0))
        self.max_delay = float(gcfg.get("max_feed_delay_s", 150))
        self.gen = 0                 # pipeline generation; bumps on every (re)start
        self.running = False
        self.source = None
        self.game = None
        self.last_out = 0.0
        self.bytes_out = 0
        self.restarts = 0
        self.idle_since = None

    @property
    def name(self):
        return self.ccfg.get("name") or self.key

    # ---- lifecycle
    def start_engine(self):
        self.engine.start()

    def set_station(self, key):
        self.ccfg["station"] = key
        self.engine.station_key = key
        self.engine.set_station(key)

    def shutdown(self):
        """Channel deleted: drop viewers and stop the radio."""
        with self._lock:
            for q in self.clients:
                q.put(None)
            self.clients.clear()
            self.idle_since = time.monotonic() - 60
        self.engine.stop()

    def add_client(self):
        q = queue.Queue(maxsize=2000)
        with self._lock:
            self.clients.append(q)
            self.idle_since = None
            if not self.running:
                self.running = True
                threading.Thread(target=self._run, daemon=True).start()
        return q

    def remove_client(self, q):
        with self._lock:
            if q in self.clients:
                self.clients.remove(q)
            if not self.clients:
                self.idle_since = time.monotonic()

    def _broadcast(self, data):
        self.last_out = time.monotonic()
        self.bytes_out += len(data)
        with self._lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(data)
                except queue.Full:        # client too slow: drop it
                    self.clients.remove(q)
                    q.put(None)

    def _need_delay(self, secs):
        add = min(secs, self.max_delay - self.feed_delay)
        if add <= 0:
            return 0
        self.feed_delay += add
        return add

    def _pick_source(self):
        p = lookup.plan(self.ccfg, self.gcfg, log=self.log)
        self.game = lookup.describe(p)
        missing = [c["name"] for c in p["candidates"] if not c["found"]]
        if missing:
            self.log(f"no Dispatcharr channel matched: {', '.join(missing)}")
        if not p["url"]:
            raise RuntimeError(f"{self.game}: no source found (set default_network "
                               "or map the network in Settings)")
        if p.get("guide") and p["guide"].get("title"):
            self.log(f"guide: \"{p['guide']['title']}\" on {p['guide']['channel']}")
        label = p["network"] + (f" -> {p['channel']}" if p["channel"] else "")
        self.log(f"game: {self.game}; using {label}")
        return label, p["url"]

    # ---- the pipeline
    def _run(self):
        while True:
            with self._lock:
                if not self.clients and self.idle_since and time.monotonic() - self.idle_since > 30:
                    self.running = False
                    self.log("no viewers for 30 s, stopping the stream")
                    return
            self.gen += 1
            try:
                self._one_generation(self.gen)
            except Exception as e:
                self.log(f"pipeline error: {e!r}")
            self.restarts += 1
            time.sleep(2)

    def _one_generation(self, gen):
        """Two ffmpeg processes, so nothing waits on itself:
        D (decode): source TS -> [stdout] TS copy (video + TV audio)
                                -> [tcp]   TV audio as f32le, on the source timeline
        M (mux):    TS copy from D [stdin] + output audio from Python [tcp]
                    -> [stdout] the channel
        Python turns each block of D's audio into the matching output block and
        writes it to M. M lines both inputs up by timestamp."""
        net, url = self._pick_source()
        self.source = net
        self.engine.new_stream()
        self.feed_delay = float(self.gcfg.get("start_feed_delay_s", 0))
        alive = threading.Event()
        alive.set()
        procs = []
        socks = []

        def listener():
            s = socket.create_server(("127.0.0.1", 0))
            s.settimeout(30)
            socks.append(s)
            return s, s.getsockname()[1]

        ls_dec, p_dec = listener()       # D -> Python: decoded TV audio
        ls_mux, p_mux = listener()       # Python -> M: output audio
        D = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-fflags", "+discardcorrupt", "-f", "mpegts", "-i", "pipe:0",
             "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
             "-f", "mpegts", "pipe:1",
             "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
             "-ar", str(SR), "-ac", str(CH), "-f", "f32le", f"tcp://127.0.0.1:{p_dec}"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NOWIN)
        M = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", "mpegts", "-i", "pipe:0",
             "-f", "f32le", "-ar", str(SR), "-ac", str(CH),
             "-probesize", "32", "-analyzeduration", "0", "-i", f"tcp://127.0.0.1:{p_mux}",
             "-map", "0:v:0", "-map", "1:a:0", "-map", "0:a:0",
             "-c:v", "copy", "-c:a:0", "aac", "-b:a:0", "192k", "-c:a:1", "copy",
             "-metadata:s:a:0", "title=Radio", "-metadata:s:a:1", "title=TV",
             "-disposition:a:0", "default", "-disposition:a:1", "0",
             "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NOWIN)
        procs += [D, M]
        self.log(f"stream starting from {net}")

        pending = collections.deque()          # (arrival time, bytes) from the source
        relay = queue.Queue()                  # D's TS copy, on its way to M
        src_resp = {"r": None}
        cnt = dict(src=0, d_ts=0, d_audio=0, m_out=0)
        self.cnt = cnt

        def run(f):
            def w():
                try:
                    f()
                except Exception as e:
                    if alive.is_set():
                        self.log(f"{f.__name__}: {e!r}")
                alive.clear()
            t = threading.Thread(target=w, daemon=True)
            t.start()
            return t

        def ingest():
            req = urllib.request.Request(url, headers={"User-Agent": "GameRadioSync"})
            r = urllib.request.urlopen(req, timeout=20)
            src_resp["r"] = r
            while alive.is_set():
                data = r.read(65536)
                if not data:
                    self.log("source ended")
                    return
                pending.append((time.monotonic(), data))
                cnt['src'] += len(data)

        def feed_d():
            while alive.is_set():
                if pending and pending[0][0] + self.feed_delay <= time.monotonic():
                    D.stdin.write(pending.popleft()[1])
                else:
                    D.stdin.flush()
                    time.sleep(0.01)

        def d_out():
            while alive.is_set():
                data = D.stdout.read1(65536)
                if not data:
                    return
                relay.put(data)
                cnt['d_ts'] += len(data)

        def feed_m():
            while alive.is_set():
                try:
                    data = relay.get(timeout=1)
                except queue.Empty:
                    continue
                M.stdin.write(data)
                M.stdin.flush()

        m_ready = threading.Event()
        m_conn = {}

        def accept_m():
            # M only connects after it has probed D's TS, so accept it on its own
            c, _ = ls_mux.accept()
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            socks.append(c)
            c.sendall(np.zeros((PREROLL - AAC_PRIME, CH), np.float32).tobytes())
            m_conn["c"] = c
            m_ready.set()
            while alive.is_set():      # run() ends the pipeline when a worker returns
                time.sleep(0.5)

        def audio():
            conn_d, _ = ls_dec.accept()
            socks.append(conn_d)
            backlog = []                       # output made before M connected
            written, base, buf = PREROLL, None, b""
            fb = BLOCK * CH * 4
            while alive.is_set():
                data = conn_d.recv(fb * 4)
                if not data:
                    return
                buf += data
                cnt['d_audio'] += len(data)
                usable = len(buf) - len(buf) % fb
                if not usable:
                    continue
                x = np.frombuffer(buf[:usable], np.float32).reshape(-1, CH)
                buf = buf[usable:]
                if base is None:
                    base = self.engine.tv48.end
                i0 = self.engine.tv48.end - base
                out = self.engine.process(x)
                skip = max(0, written - i0)
                if skip < len(out):
                    if not m_ready.is_set():
                        backlog.append(out[skip:])
                    else:
                        if backlog:
                            m_conn["c"].sendall(np.concatenate(backlog).tobytes())
                            backlog = []
                        m_conn["c"].sendall(out[skip:].tobytes())
                    written = i0 + len(out)

        def m_out():
            while alive.is_set():
                data = M.stdout.read1(65536)
                if not data:
                    return
                self._broadcast(data)
                cnt['m_out'] += len(data)

        def errs(p, tag):
            def f():
                for line in p.stderr:
                    t = line.decode(errors="replace").strip()
                    if t and not any(s in t for s in ("PPS", "no frame", "Last message",
                                                      "Non-monotonic", "Guessed Channel")):
                        self.log(f"ffmpeg {tag}: {t[:200]}")
            threading.Thread(target=f, daemon=True).start()

        errs(D, "decode")
        errs(M, "mux")
        for f in (ingest, feed_d, d_out, feed_m, accept_m, audio, m_out):
            run(f)
        self.last_out = time.monotonic()
        while alive.is_set():
            time.sleep(0.5)
            with self._lock:
                idle = (not self.clients and self.idle_since
                        and time.monotonic() - self.idle_since > 30)
            if idle:
                break
            if DEBUG and int(time.monotonic() * 2) % 10 == 0:
                self.log('flow ' + ' '.join(f'{k}={v // 1000}k' for k, v in cnt.items()))
            stall = time.monotonic() - self.last_out - self.feed_delay
            if stall > 20 and not self.engine.pausing:
                self.log(f"no output for {stall:.0f} s, restarting")
                break
        alive.clear()
        try:
            if src_resp["r"]:
                src_resp["r"].close()
        except Exception:
            pass
        for p in procs:
            try:
                p.kill()
            except Exception:
                pass
        for s in socks:
            try:
                s.close()
            except Exception:
                pass
        for p in procs:
            try:
                p.wait(5)
            except Exception:
                pass

    def status(self):
        e = self.engine.status()
        return dict(key=self.key, number=self.ccfg.get("number", ""),
                    station_key=self.ccfg.get("station"),
                    name=self.name, game=self.game, source=self.source,
                    running=self.running, viewers=len(self.clients),
                    feed_delay_s=round(self.feed_delay, 1), restarts=self.restarts,
                    mb_out=round(self.bytes_out / 1e6, 1),
                    state=e["state"], message=e["message"], station=e["station_name"],
                    radio_connected=e["radio_connected"], buffered_s=e["buffered_s"],
                    evidence_s=e["evidence_s"], last_match=e["last_match"],
                    levels=e["levels"], logs=e["logs"][-6:])


# --------------------------------------------------------------------------
# Settings edited from the browser, applied without a restart
# --------------------------------------------------------------------------
class App:
    def __init__(self, main_cfg, gcfg, config_path, channels_path, log):
        self.main_cfg, self.gcfg = main_cfg, gcfg
        self.config_path, self.channels_path = config_path, channels_path
        self.log = log
        self.lock = threading.RLock()
        self.channels = {k: Channel(k, c, gcfg, main_cfg, log) for k, c in gcfg["channels"].items()}
        self.guide = epg.Guide(log)

    def guide_xml(self):
        """XMLTV for every channel: its team's games from ESPN, filler between."""
        with self.lock:
            chans = []
            for k, c in self.channels.items():
                espn = c.ccfg.get("espn", {})
                st = self.main_cfg["stations"].get(c.ccfg.get("station"), {})
                chans.append(dict(key=k, name=c.name, sport=espn.get("sport"),
                                  team_id=espn.get("team_id"), station=st.get("name")))
        return self.guide.xml(chans)

    # ---- settings password: GRS_ADMIN_PASSWORD, else one chosen on the first
    # visit to /settings (stored hashed in channels.json)
    def password_set(self):
        return bool(os.environ.get("GRS_ADMIN_PASSWORD") or self.gcfg.get("admin_password")
                    or self.gcfg.get("admin_password_hash"))

    def check_password(self, given):
        env = os.environ.get("GRS_ADMIN_PASSWORD")
        if env:
            return hmac.compare_digest(given.encode(), env.encode())
        if self.gcfg.get("admin_password_hash"):
            return configstore.verify_password(given, self.gcfg["admin_password_hash"])
        if self.gcfg.get("admin_password"):          # older plain-text setting
            return hmac.compare_digest(given.encode(), self.gcfg["admin_password"].encode())
        return False

    def set_password(self, pw):
        if os.environ.get("GRS_ADMIN_PASSWORD"):
            raise ValueError("the password is set by GRS_ADMIN_PASSWORD; change it there")
        if not isinstance(pw, str) or len(pw) < 6:
            raise ValueError("use at least 6 characters")
        h = configstore.hash_password(pw)

        def upd(d):
            d["admin_password_hash"] = h
            d.pop("admin_password", None)
        with self.lock:
            configstore.update_json(self.channels_path, upd)
            self.gcfg["admin_password_hash"] = h
            self.gcfg.pop("admin_password", None)
        self.log("settings: password changed")

    def public_host(self):
        h = self.gcfg.get("public_host", "")
        if h.upper().startswith("YOUR_"):              # left as in the example file
            h = ""
        return os.environ.get("GRS_PUBLIC_HOST") or h or lan_ip()

    def save_general(self, req):
        host = str(req.get("public_host") or "").strip()
        if host and not re.match(r"^[A-Za-z0-9.\-]+$", host):
            raise ValueError("server address: an IP address or host name, without http://")

        def upd(d):
            d["public_host"] = host
        with self.lock:
            configstore.update_json(self.channels_path, upd)
            self.gcfg["public_host"] = host
        self.log(f"settings: playlist address {host or '(automatic)'}")

    def snapshot(self):
        with self.lock:
            return list(self.channels.items())

    def settings(self):
        with self.lock:
            return dict(
                stations={k: dict(name=v.get("name", k), url=v.get("url", ""))
                          for k, v in self.main_cfg["stations"].items()},
                channels={k: dict(name=c.ccfg.get("name", ""), number=c.ccfg.get("number", ""),
                                  station=c.ccfg.get("station"),
                                  espn=c.ccfg.get("espn", {}),
                                  default_network=c.ccfg.get("default_network", ""),
                                  event_words=", ".join(lookup.event_words(c.ccfg)),
                                  networks=c.ccfg.get("networks", {}))
                          for k, c in self.channels.items()},
                networks=self.gcfg.get("networks", {}),
                dispatcharr_m3u=self.gcfg.get("dispatcharr_m3u", ""),
                dispatcharr_events=self.gcfg.get("dispatcharr_events", ""),
                dispatcharr_epg=self.gcfg.get("dispatcharr_epg", ""),
                epg_effective=lookup.epg_url(self.gcfg) or "",
                sports=lookup.SPORTS,
                public_host=self.gcfg.get("public_host", ""),
                public_host_env=os.environ.get("GRS_PUBLIC_HOST", ""),
                public_host_effective=self.public_host(),
                in_docker=os.path.exists("/.dockerenv"),
                password_set=self.password_set(),
                password_env=bool(os.environ.get("GRS_ADMIN_PASSWORD")))

    # ---- stations
    def save_station(self, req):
        key = configstore.check_key(req.get("key"))
        st = configstore.clean_station(req)
        with self.lock:
            old = self.main_cfg["stations"].get(key)
            configstore.update_json(self.config_path,
                                    lambda d: d.setdefault("stations", {}).__setitem__(key, st))
            self.main_cfg["stations"][key] = dict(old or {}, **st)
            if old and old.get("url") != st["url"]:
                for c in self.channels.values():
                    if c.ccfg.get("station") == key:
                        c.set_station(key)          # reconnect to the new URL
        self.log(f"settings: station {key} saved")

    def delete_station(self, key):
        with self.lock:
            used = [c.name for c in self.channels.values() if c.ccfg.get("station") == key]
            if used:
                raise ValueError(f"station is used by: {', '.join(used)}")
            configstore.update_json(self.config_path,
                                    lambda d: d.get("stations", {}).pop(key, None))
            self.main_cfg["stations"].pop(key, None)
        self.log(f"settings: station {key} deleted")

    # ---- channels
    def save_channel(self, req):
        key = configstore.check_key(req.get("key"))
        with self.lock:
            station = req.get("station")
            if station not in self.main_cfg["stations"]:
                raise ValueError("pick a radio station")
            espn = req.get("espn") or {}
            if espn.get("sport") and espn["sport"] not in lookup.SPORTS and "/" not in espn["sport"]:
                raise ValueError("unknown sport")
            others = {k: c.ccfg.get("number", "") for k, c in self.channels.items() if k != key}
            number = configstore.check_numbers(dict(others, **{key: req.get("number")}))[key]
            ccfg = dict(name=str(req.get("name") or "").strip()[:60] or key,
                        number=number,
                        station=station,
                        espn=dict(sport=str(espn.get("sport", "")), team_id=str(espn.get("team_id", ""))),
                        default_network=str(req.get("default_network") or "").strip())
            nets = {str(k): str(v) for k, v in (req.get("networks") or {}).items() if str(k).strip()}
            if nets:
                ccfg["networks"] = nets
            words = lookup.event_words(dict(event_words=str(req.get("event_words") or "")[:200]))
            if words:
                ccfg["event_words"] = ", ".join(words)
            configstore.update_json(self.channels_path,
                                    lambda d: d.setdefault("channels", {}).__setitem__(key, ccfg))
            c = self.channels.get(key)
            if c is None:
                self.gcfg["channels"][key] = ccfg
                c = self.channels[key] = Channel(key, ccfg, self.gcfg, self.main_cfg, self.log)
                c.start_engine()
            else:
                old_station = c.ccfg.get("station")
                c.ccfg.clear()
                c.ccfg.update(ccfg)
                if station != old_station:
                    c.set_station(station)
        self.log(f"settings: channel {key} saved")

    def save_numbers(self, req):
        """Every channel's number at once: {"numbers": {key: "1.1", ...}}."""
        with self.lock:
            want = {k: c.ccfg.get("number", "") for k, c in self.channels.items()}
            for k, n in (req.get("numbers") or {}).items():
                if k not in want:
                    raise ValueError(f"unknown channel {k}")
                want[k] = n
            nums = configstore.check_numbers(want)

            def upd(d):
                for k, n in nums.items():
                    if k in d.get("channels", {}):
                        d["channels"][k]["number"] = n
            configstore.update_json(self.channels_path, upd)
            for k, n in nums.items():
                self.channels[k].ccfg["number"] = n
        self.log("settings: channel numbers saved: "
                 + ", ".join(f"{k}={n or '(none)'}" for k, n in nums.items()))

    def delete_channel(self, key):
        with self.lock:
            c = self.channels.pop(key, None)
            self.gcfg["channels"].pop(key, None)
            configstore.update_json(self.channels_path,
                                    lambda d: d.get("channels", {}).pop(key, None))
        if c:
            c.shutdown()
        self.log(f"settings: channel {key} deleted")

    # ---- networks
    def save_networks(self, req):
        # Either may list several URLs (e.g. a few Dispatcharr profiles).
        m3u = " ".join(lookup._urls(str(req.get("dispatcharr_m3u") or "")))
        epg = " ".join(lookup._urls(str(req.get("dispatcharr_epg") or "")))
        events = " ".join(lookup._urls(str(req.get("dispatcharr_events") or "")))
        for u in lookup._urls(m3u) + lookup._urls(epg) + lookup._urls(events):
            configstore.check_url(u)
        nets = {str(k).strip(): str(v).strip() for k, v in (req.get("networks") or {}).items()
                if str(k).strip()}

        def upd(d):
            d["dispatcharr_m3u"] = m3u
            for k, v in (("dispatcharr_epg", epg), ("dispatcharr_events", events)):
                if v:
                    d[k] = v
                else:
                    d.pop(k, None)
            d["networks"] = nets
        with self.lock:
            configstore.update_json(self.channels_path, upd)
            upd(self.gcfg)
        lookup.clear_cache()
        self.log("settings: networks saved")

    def preview(self, key):
        with self.lock:
            c = self.channels.get(key)
        if not c:
            raise ValueError("unknown channel")
        return lookup.plan(c.ccfg, self.gcfg)

    def dispatcharr_channels(self, refresh=False):
        if refresh:
            lookup.clear_cache()
        return [dict(title=c["title"], group=c["group"], number=c["number"])
                for c in lookup.load_all_m3u(self.gcfg)]


# --------------------------------------------------------------------------
# HTTP: playlist, streams, status, settings
# --------------------------------------------------------------------------
SETTINGS_PAGE = (Path(__file__).parent / "settings.html").read_bytes()


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def _esc(s):
    return html.escape(str(s if s is not None else "-"))


def make_server(app, host, port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ctype, code=200, headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj).encode(), "application/json", code)

        def _authed(self, setup_ok=False):
            """Settings need the password. Until one exists, only the page itself
            and the call that creates the password are open."""
            if not app.password_set():
                if setup_ok:
                    return True
                self._json({"error": "Create a settings password first.", "setup": True}, 403)
                return False
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    given = base64.b64decode(h[6:]).decode().split(":", 1)[-1]
                except Exception:
                    given = ""
                if app.check_password(given):
                    return True
            self._send(b"Password required", "text/plain", 401,
                       [("WWW-Authenticate", 'Basic realm="Radio TV Sync settings"')])
            return False

        def do_GET(self):
            path, _, qs = self.path.partition("?")
            q = urllib.parse.parse_qs(qs)
            ip = app.public_host()
            if path in ("/channels.m3u", "/playlist.m3u"):
                guide = f"http://{ip}:{port}/epg.xml"
                lines = [f'#EXTM3U url-tvg="{guide}" x-tvg-url="{guide}"']
                for k, c in app.snapshot():
                    num = c.ccfg.get("number", "")
                    lines.append(f'#EXTINF:-1 tvg-id="grs-{k}" tvg-chno="{num}" '
                                 f'channel-number="{num}" tvg-name="{c.name}" '
                                 f'group-title="Radio Sync",{c.name}')
                    lines.append(f"http://{ip}:{port}/stream/{k}.ts")
                self._send(("\n".join(lines) + "\n").encode(), "audio/x-mpegurl")
            elif path.startswith("/stream/") and path.endswith(".ts"):
                with app.lock:
                    ch = app.channels.get(path[len("/stream/"):-3])
                if not ch:
                    return self.send_error(404)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                q = ch.add_client()
                ch.log(f"viewer connected from {self.client_address[0]}")
                try:
                    while True:
                        data = q.get(timeout=60)
                        if data is None:
                            break
                        self.wfile.write(data)
                except Exception:
                    pass
                finally:
                    ch.remove_client(q)
                    ch.log("viewer disconnected")
            elif path in ("/epg.xml", "/guide.xml"):
                try:
                    self._send(app.guide_xml(), "application/xml; charset=utf-8")
                except Exception as e:
                    app.log(f"guide: {e}")
                    self.send_error(500)
            elif path == "/api/status":
                self._json({k: c.status() for k, c in app.snapshot()})
            elif path == "/":
                rows = []
                for k, c in app.snapshot():
                    s = c.status()
                    rows.append(f"<h2>{_esc(s['name'])}</h2><p><b>{_esc(s['state'])}</b>: "
                                f"{_esc(s['message'])}<br>radio: {_esc(s['station'])} | "
                                f"game: {_esc(s['game'])} | source: {_esc(s['source'])} | "
                                f"viewers: {s['viewers']} | picture held back: "
                                f"{s['feed_delay_s']} s | radio buffered: {s['buffered_s']} s</p>"
                                f"<pre>{_esc(chr(10).join(s['logs']))}</pre>")
                page = ("<!doctype html><meta charset=utf-8><meta name=viewport "
                        "content='width=device-width'><meta http-equiv=refresh content=5>"
                        "<title>Radio Sync channels</title><body style='font-family:sans-serif;"
                        "background:#111;color:#eee;padding:16px'><h1>Radio Sync channels</h1>"
                        f"<p>Playlist for your IPTV player: <a style='color:#8cf' "
                        f"href='/channels.m3u'>http://{ip}:{port}/channels.m3u</a><br>"
                        f"Guide (XMLTV): <a style='color:#8cf' href='/epg.xml'>"
                        f"http://{ip}:{port}/epg.xml</a> &middot; "
                        "<a style='color:#8cf' href='/settings'>Settings</a></p>"
                        + ("".join(rows) or "<p>No channels yet. Open <a style='color:#8cf' "
                                            "href='/settings'>Settings</a> to set them up.</p>"))
                self._send(page.encode(), "text/html; charset=utf-8")
            elif path == "/settings":
                if self._authed(setup_ok=True):
                    self._send(SETTINGS_PAGE, "text/html; charset=utf-8")
            elif path.startswith("/api/settings") or path.startswith("/api/lookup"):
                if not self._authed(setup_ok=path == "/api/settings"):
                    return
                try:
                    if path == "/api/settings":
                        # before a password exists, say only that it's needed
                        self._json(app.settings() if app.password_set()
                                   else dict(password_set=False, password_env=False))
                    elif path == "/api/lookup/dispatcharr":
                        self._json(app.dispatcharr_channels(bool(q.get("refresh"))))
                    elif path == "/api/lookup/teams":
                        self._json(lookup.team_list(q.get("sport", [""])[0]))
                    elif path == "/api/lookup/preview":
                        self._json(app.preview(q.get("channel", [""])[0]))
                    else:
                        self.send_error(404)
                except Exception as e:
                    self._json({"error": str(e)}, 400)
            else:
                self.send_error(404)

        def do_POST(self):
            path = self.path.split("?")[0]
            if not path.startswith("/api/settings/"):
                return self.send_error(404)
            if not self._authed(setup_ok=path == "/api/settings/password"):
                return
            # A JSON body can't be sent cross-site without CORS, so this blocks
            # other web pages from posting here.
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json({"error": "expected application/json"}, 415)
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                what = path[len("/api/settings/"):]
                if what == "station":
                    if req.get("delete"):
                        app.delete_station(req.get("key"))
                    else:
                        app.save_station(req)
                elif what == "channel":
                    if req.get("delete"):
                        app.delete_channel(req.get("key"))
                    else:
                        app.save_channel(req)
                elif what == "numbers":
                    app.save_numbers(req)
                elif what == "networks":
                    app.save_networks(req)
                elif what == "general":
                    app.save_general(req)
                elif what == "password":
                    app.set_password(req.get("password"))
                elif what == "test-stream":
                    ok, detail = configstore.probe_stream(req.get("url"))
                    return self._json(dict(ok=ok, detail=detail))
                else:
                    return self.send_error(404)
                self._json(app.settings())
            except Exception as e:
                self._json({"error": str(e)}, 400)

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, default=DATA / "config.json")
    ap.add_argument("--channels", type=Path, default=DATA / "channels.json")
    ap.add_argument("--port", type=int)
    ap.add_argument("--only", help="serve just this channel key")
    ap.add_argument("--radio-url", action="append", default=[], metavar="STATION=URL",
                    help="override a station's stream (testing)")
    args = ap.parse_args()
    # A fresh install starts with no config: create empty files and set
    # everything up from the settings page.
    for path, default in ((args.config, {"stations": {}}),
                          (args.channels, {"port": 8766, "channels": {}, "networks": {}})):
        if configstore.ensure_json(path, default):
            print(f"Created {path}", flush=True)
    main_cfg = json.loads(args.config.read_text())
    main_cfg.setdefault("stations", {})
    gcfg = json.loads(args.channels.read_text())
    gcfg.setdefault("channels", {})
    gcfg.setdefault("networks", {})
    for kv in args.radio_url:
        k, u = kv.split("=", 1)
        main_cfg["stations"][k] = dict(main_cfg["stations"][k], url=u)
    if args.only:
        gcfg["channels"] = {args.only: gcfg["channels"][args.only]}
    port = args.port or int(gcfg.get("port", 8766))

    def log(m):
        line = time.strftime("%H:%M:%S ") + m
        print(line, flush=True)

    app = App(main_cfg, gcfg, args.config, args.channels, log)
    for c in app.channels.values():
        c.start_engine()          # radio starts buffering now, before anyone tunes in
    # Address put in the playlist (Settings, GRS_PUBLIC_HOST or "public_host").
    # In Docker the container's own IP is useless to your IPTV player.
    ip = app.public_host()
    srv = make_server(app, "0.0.0.0", port)
    print(f"\nRadio Sync channels running.\n  Status:   http://{ip}:{port}/\n"
          f"  Settings: http://{ip}:{port}/settings"
          f"{'' if app.password_set() else '  (open it to create a password)'}\n"
          f"  Playlist: http://{ip}:{port}/channels.m3u\nCtrl+C to quit.\n", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for c in app.channels.values():
            c.engine.stop()


if __name__ == "__main__":
    main()
