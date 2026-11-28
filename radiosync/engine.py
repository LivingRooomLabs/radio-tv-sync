"""Audio engine: radio ingest, TV capture, delayed playback and auto-sync."""
import collections
import json
import os
import subprocess
import threading
import time
import warnings
from pathlib import Path

import numpy as np
try:
    import sounddevice as sd       # Chrome mode only; channel mode (e.g. in Docker) has no audio devices
except Exception:
    sd = None

from .ring import RingBuffer
from .media import MediaControl
from .sync import ANALYSIS_SR, Decimator, find_offsets

SR = 48000
CH = 2
BLOCK = 960                      # 20 ms output blocks
DEC = SR // ANALYSIS_SR          # 48k -> 8k factor
DEBUG = bool(os.environ.get("GRS_DEBUG"))



def _log_factory(lines):
    def log(msg):
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        lines.append(line)
    return log


# --------------------------------------------------------------------------
# Radio stream -> ffmpeg -> float32 48 kHz stereo
# --------------------------------------------------------------------------
class RadioSource(threading.Thread):
    def __init__(self, url, on_audio, log):
        super().__init__(daemon=True)
        self.url, self.on_audio, self.log = url, on_audio, log
        self._stop = threading.Event()
        self.proc = None
        self.connected = False

    def run(self):
        chunk = BLOCK * CH * 4
        while not self._stop.is_set():
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-reconnect", "1", "-reconnect_streamed", "1",
                   "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5",
                   "-i", self.url, "-vn", "-f", "f32le", "-ac", str(CH),
                   "-ar", str(SR), "pipe:1"]
            try:
                self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL,
                                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except FileNotFoundError:
                self.log("ffmpeg not found on PATH")
                return
            self.log("radio: connecting")
            got = False
            while not self._stop.is_set():
                data = self.proc.stdout.read(chunk)
                if not data:
                    break
                if not got:
                    got = True
                    self.connected = True
                    self.log("radio: receiving audio")
                usable = len(data) - len(data) % (CH * 4)
                x = np.frombuffer(data[:usable], dtype=np.float32).reshape(-1, CH)
                self.on_audio(x)
            self.connected = False
            if self.proc.poll() is None:
                self.proc.kill()
            if not self._stop.is_set():
                self.log("radio: stream ended, reconnecting in 2 s")
                self._stop.wait(2)

    def stop(self):
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.kill()


# --------------------------------------------------------------------------
# TV audio: WASAPI loopback of the (silent) device the browser plays into
# --------------------------------------------------------------------------
class TvCapture(threading.Thread):
    def __init__(self, device_name, on_audio, log):
        super().__init__(daemon=True)
        self.device_name, self.on_audio, self.log = device_name, on_audio, log
        self._stop = threading.Event()
        self.error = None

    def run(self):
        import ctypes
        import sys
        already = "soundcard" in sys.modules
        import soundcard as sc  # initialises COM for the importing thread
        if already:  # imported on another thread: COM is per-thread on Windows
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        warnings.filterwarnings("ignore", module="soundcard")
        mics = [m for m in sc.all_microphones(include_loopback=True)
                if m.isloopback and self.device_name.lower() in m.name.lower()]
        if not mics:
            self.error = f"TV capture device not found: {self.device_name}"
            self.log(self.error)
            return
        mic = mics[0]
        self.log(f"tv: capturing loopback of '{mic.name}'")
        while not self._stop.is_set():
            try:
                with mic.recorder(samplerate=SR, channels=CH, blocksize=BLOCK // 2) as rec:
                    t0 = time.monotonic()
                    got = 0
                    while not self._stop.is_set():
                        x = rec.record(numframes=BLOCK // 2).astype(np.float32)
                        if x.ndim == 1:
                            x = np.stack([x, x], 1)
                        now = time.monotonic()
                        expected = int((now - t0) * SR)
                        gap = expected - (got + len(x))
                        if gap > SR // 10:           # capture stalled: keep timeline real-time
                            self.on_audio(np.zeros((gap, CH), np.float32), now)
                            got += gap
                        elif gap < -SR // 20:        # device clock running fast
                            t0 = now - (got + len(x)) / SR
                        got += len(x)
                        self.on_audio(x, now)
            except Exception as e:  # device unplugged / reset
                self.log(f"tv: capture error {e!r}, retrying")
                self._stop.wait(1)

    def stop(self):
        self._stop.set()


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------
MIN_SCORE = 6.5          # weaker peaks are ignored outright
TOL = int(0.06 * SR)     # measurements within 60 ms are "the same offset"
KEEP_S = 240             # evidence older than this is forgotten
WINDOW_S = 25            # seconds of TV audio per measurement


class Engine:
    """Plays the radio, delayed so it lines up with the TV picture.

    Offsets are kept in a *canonical* form: radio index - TV index + skip48,
    where skip48 counts TV-timeline frames that passed while the video was
    paused. A pause shifts the raw offset but not the canonical one, so
    evidence gathered before a pause stays valid after it.
    """

    def __init__(self, config: dict, settings_path: Path):
        self.cfg = config
        self.settings_path = settings_path
        self.logs = collections.deque(maxlen=60)
        self.log = _log_factory(self.logs)

        self.settings = dict(trim_ms=0, radio_gain=1.0, crowd_gain=0.0,
                             passthrough=True, auto=True, manual_delay_s=30.0,
                             station=None)
        if settings_path.exists():
            try:
                self.settings.update(json.loads(settings_path.read_text()))
            except Exception:
                pass

        buf_s = int(config.get("buffer_seconds", 300))
        self.radio48 = RingBuffer(SR * buf_s, CH)
        self.radio8 = RingBuffer(ANALYSIS_SR * buf_s)
        self.tv48 = RingBuffer(SR * 10, CH)
        self.tv8 = RingBuffer(ANALYSIS_SR * buf_s)       # TV mono
        self.tv8s = RingBuffer(ANALYSIS_SR * buf_s)      # TV side (L-R): announcers removed
        self.radio_dec = Decimator(SR, ANALYSIS_SR)
        self.tv_dec = Decimator(SR, ANALYSIS_SR)
        self.tv_side_dec = Decimator(SR, ANALYSIS_SR)
        self._radio_lock = threading.Lock()

        self.tv_clock = (time.monotonic(), 0)   # (time of last capture, tv48.end)
        self.radio_src = None
        self.station = None

        # playback state (touched by the audio callback)
        self.state = "idle"     # idle | acquiring | locked | radio_behind | manual
        self.read_pos = None    # radio48 index of the next frame to play
        self.tv_pos = None
        self.lock_dc = None     # canonical offset of the current lock (48 kHz frames)
        self.skip48 = 0
        self.align_request = False
        self.manual_set = None
        self.manual_shift = 0
        self.silent_run = 0
        self.hold = False
        self.resume_tv8 = 0
        self.tv_heard = False
        self.underruns = 0
        self.out_latency = 0.03
        self.levels = dict(tv=0.0, radio=0.0)

        # sync evidence
        self.meas = collections.deque(maxlen=400)
        self._new = []
        self.last_match = None
        self.last_confirm = None
        self.evidence_s = 0.0
        self.diverging = False
        self.behind_s = None
        self.force_sync = threading.Event()
        self.message = "Pick a station"

        self.media = MediaControl(self.log, config.get(
            "media_apps", ["msedge", "chrome", "firefox", "brave", "opera", "vivaldi"]))
        self.pausing = False
        self.last_autopause = 0.0

        self._stop = threading.Event()

    # ---------------------------------------------------------------- setup
    def start(self):
        dev_cfg = self.cfg["devices"]
        self.tv = None
        self._new_tv_capture()
        threading.Thread(target=self._tv_watchdog, daemon=True).start()
        out_idx = self._find_output(dev_cfg["radio_output"])
        self.stream = sd.OutputStream(
            device=out_idx, samplerate=SR, channels=CH, dtype="float32",
            blocksize=BLOCK, latency="low", callback=self._callback,
            extra_settings=sd.WasapiSettings(auto_convert=True))
        self.stream.start()
        self.out_latency = float(self.stream.latency)
        self.log(f"output: '{sd.query_devices(out_idx)['name']}'")
        threading.Thread(target=self._sync_loop, daemon=True).start()
        if self.settings.get("station") in self.cfg["stations"]:
            self.set_station(self.settings["station"])

    def stop(self):
        self._stop.set()
        if self.radio_src:
            self.radio_src.stop()
        self.tv.stop()
        self.stream.stop()

    @staticmethod
    def _find_output(name):
        apis = sd.query_hostapis()
        for i, d in enumerate(sd.query_devices()):
            if ("WASAPI" in apis[d["hostapi"]]["name"] and d["max_output_channels"] > 0
                    and name.lower() in d["name"].lower()):
                return i
        raise RuntimeError(f"Output device not found: {name}")

    def save_settings(self):
        try:
            self.settings_path.write_text(json.dumps(self.settings, indent=2))
        except Exception as e:
            self.log(f"could not save settings: {e}")

    # -------------------------------------------------------------- inputs
    def _on_radio(self, x):
        with self._radio_lock:
            self.radio48.write(x)
            self.radio8.write(self.radio_dec.process(x))

    def _new_tv_capture(self):
        """(Re)open the TV loopback capture. A WASAPI loopback read can block
        forever (seen when the app starts while the virtual devices are being
        reset), so a stalled capture is abandoned rather than waited on; data
        from an abandoned capture is ignored, and it exits once it unblocks."""
        old = self.tv
        me = {"cap": None, "first": True}

        def on_audio(x, now):
            if me["cap"] is not self.tv:
                return
            if me["first"]:
                me["first"] = False
                if old is not None:   # account for the stalled stretch as silence
                    gap = int((now - self.tv_clock[0]) * SR) - len(x)
                    if gap > SR // 10:
                        self._on_tv(np.zeros((min(gap, SR * 60), CH), np.float32), now)
            self._on_tv(x, now)

        cap = TvCapture(self.cfg["devices"]["tv_capture"], on_audio, self.log)
        me["cap"] = cap
        self.tv = cap
        self._tv_opened = time.monotonic()
        if old is not None:
            old.stop()
        cap.start()

    def _tv_watchdog(self):
        backoff = 4.0
        while not self._stop.wait(1.0):
            now = time.monotonic()
            last = max(self.tv_clock[0], self._tv_opened)
            if now - last < 4.0:
                backoff = 4.0
                continue
            if now - self._tv_opened >= backoff:
                self.log(f"tv: no audio from capture for {now - last:.0f} s, reopening")
                self._new_tv_capture()
                backoff = min(backoff * 2, 60.0)

    def _on_tv(self, x, now):
        self.tv48.write(x)
        self.tv8.write(self.tv_dec.process(x))
        self.tv8s.write(self.tv_side_dec.process((x[:, 0] - x[:, 1]) * 0.5))
        self.tv_clock = (now, self.tv48.end)

    def _lat(self):
        """Frames to lead the TV timeline by. Sunshine captures our output by
        loopback, which sees samples as they are written, so this is ~0 for the
        virtual-device setup."""
        return int(self.cfg.get("latency_comp_ms", 0) / 1000 * SR)

    def _tv_end_now(self, now):
        t, end = self.tv_clock
        return end + min(int((now - t) * SR), BLOCK)

    # ------------------------------------------------------------ controls
    def set_station(self, key):
        self.state = "idle"
        if self.radio_src:
            self.radio_src.stop()
            self.radio_src = None
        with self._radio_lock:
            self.radio48.reset()
            self.radio8.reset()
            self.radio_dec.reset()
        self.read_pos = None
        self.lock_dc = None
        self.meas.clear()
        self.last_match = None
        self.last_confirm = None
        self.evidence_s = 0.0
        self.behind_s = None
        self.settings["station"] = key
        self.save_settings()
        if not key:
            self.station = None
            self.message = "Pick a station"
            self.log("station off")
            return
        st = self.cfg["stations"][key]
        self.station = key
        self.log(f"station: {st['name']}")
        self.radio_src = RadioSource(st["url"], self._on_radio, self.log)
        self.radio_src.start()
        if self.settings["auto"]:
            self.state = "acquiring"
            self.message = "Buffering radio and listening for a match"
        else:
            self._enter_manual(self.settings["manual_delay_s"])

    def set_auto(self, auto: bool):
        self.settings["auto"] = bool(auto)
        self.save_settings()
        if not self.station:
            return
        if auto:
            if self.lock_dc is not None:
                self.state = "locked"
                self.align_request = True
            else:
                self.state = "acquiring"
            self.force_sync.set()
        else:
            delay = ((self.radio48.end - self.read_pos) / SR if self.read_pos is not None
                     else self.settings["manual_delay_s"])
            self._enter_manual(delay)

    def _enter_manual(self, delay_s):
        self.settings["manual_delay_s"] = round(float(delay_s), 2)
        self.manual_set = self.radio48.end - int(delay_s * SR)
        self.state = "manual"
        self.message = "Manual delay"

    def nudge(self, ms: float):
        """Positive = radio plays later (more delay)."""
        if self.state == "manual":
            self.manual_shift -= int(ms / 1000 * SR)
            self.settings["manual_delay_s"] = round(self.settings["manual_delay_s"] + ms / 1000, 2)
        else:
            self.settings["trim_ms"] = round(self.settings["trim_ms"] + ms)
            self.align_request = True
        self.save_settings()

    def set_levels(self, **kw):
        for k in ("radio_gain", "crowd_gain"):
            if k in kw:
                self.settings[k] = float(np.clip(kw[k], 0, 2))
        if "passthrough" in kw:
            self.settings["passthrough"] = bool(kw["passthrough"])
        self.save_settings()

    def resync(self):
        if self.station and self.settings["auto"]:
            self.log("resync requested: starting over")
            self.meas.clear()
            self.lock_dc = None
            self.read_pos = None
            self.state = "acquiring"
            self.message = "Listening for a match"
            self.force_sync.set()

    # -------------------------------------------------------- audio thread
    def _callback(self, outdata, frames, time_info, status):
        now = time.monotonic()
        s = self.settings
        tv_end = self._tv_end_now(now)

        # TV audio, for pass-through and crowd blend. Loopback capture arrives in
        # bursts, so stay ~60 ms behind what has actually been captured and only
        # re-seat if we would run past it or fall far behind (each re-seat clicks).
        have = self.tv48.end
        if (self.tv_pos is None or self.tv_pos + frames > have
                or self.tv_pos < have - 10 * BLOCK):
            self.tv_pos = have - 3 * BLOCK
        tv = self.tv48.read(self.tv_pos, frames)
        self.tv_pos += frames

        # pause detection on the newest TV audio (paused video = digital silence)
        head = self.tv48.read(tv_end - frames, frames)
        prev_silent = self.silent_run
        if np.abs(head).max() < 1e-6:
            self.silent_run += frames
        else:
            self.silent_run = 0
            self.tv_heard = True
        was_hold = self.hold
        self.hold = self.tv_heard and self.silent_run >= SR // 4
        if was_hold and not self.hold:
            # Video resumed: the TV timeline moved on by the length of the pause
            # while the content did not.
            self.skip48 += prev_silent
            self.resume_tv8 = tv_end // DEC

        out = np.zeros((frames, CH), np.float32)
        if self.state in ("locked", "manual"):
            if self.manual_set is not None:
                self.read_pos, self.manual_set = self.manual_set, None
                self.manual_shift = 0
            if self.hold and not was_hold and self.read_pos is not None:
                # we kept playing radio while the silence was being detected; take it back
                self.read_pos -= self.silent_run

            target_pos = None
            if (self.state == "locked" and self.align_request and not self.hold
                    and self.lock_dc is not None):
                self.align_request = False
                target_pos = (tv_end + self._lat() + self.lock_dc - self.skip48
                              - int(s["trim_ms"] / 1000 * SR))
                if self.read_pos is not None and abs(target_pos - self.read_pos) < SR * 0.03:
                    target_pos = None
            if self.manual_shift and self.read_pos is not None:
                target_pos = self.read_pos + self.manual_shift
                self.manual_shift = 0

            if self.read_pos is None and target_pos is not None:
                self.read_pos, target_pos = target_pos, None

            if self.read_pos is not None and not self.hold:
                a = self.radio48.read(self.read_pos, frames)
                if target_pos is not None:   # crossfade jump
                    b = self.radio48.read(target_pos, frames)
                    f = np.linspace(0, 1, frames, dtype=np.float32)[:, None]
                    a = a * (1 - f) + b * f
                    self.read_pos = target_pos
                self.read_pos += frames
                if self.read_pos > self.radio48.end:
                    self.underruns += 1
                out += a * s["radio_gain"]
                self.levels["radio"] = float(np.sqrt(np.mean(a ** 2)))
            elif target_pos is not None:
                self.read_pos = target_pos

            if s["crowd_gain"] > 0:
                # side channel (L-R) drops centre-panned announcers, keeps crowd
                side = (tv[:, 0] - tv[:, 1]) * 0.5
                tv_d = self.tv48.read(self.tv_pos - frames - 336, frames)
                side_d = (tv_d[:, 0] - tv_d[:, 1]) * 0.5
                out[:, 0] += side * s["crowd_gain"]
                out[:, 1] += side_d * s["crowd_gain"]
        elif s["passthrough"]:
            out += tv

        self.levels["tv"] = float(np.sqrt(np.mean(tv ** 2)))
        np.clip(out, -1, 1, out=out)
        outdata[:] = out

    # --------------------------------------------------------- sync thread
    def _sync_loop(self):
        last = 0.0
        while not self._stop.is_set():
            forced = self.force_sync.wait(0.5)
            if self._stop.is_set():
                return
            if not self.station or not self.settings["auto"] or self.state == "manual":
                self.force_sync.clear()
                continue
            fast = self.state != "locked" or self.diverging
            now = time.monotonic()
            if not forced and now - last < (4 if fast else 10):
                continue
            self.force_sync.clear()
            last = now
            try:
                self._new = []
                self._measure()
                self._decide()
            except Exception as e:
                self.log(f"sync error: {e!r}")

    def _measure(self):
        A = ANALYSIS_SR
        W = WINDOW_S * A
        tv_end = self.tv8.end
        tv_start = max(self.tv8.start, self.resume_tv8)   # never straddle a pause
        avail = tv_end - tv_start
        if avail < 12 * A:
            if self.state == "acquiring":
                self.message = "Waiting for TV audio"
            return
        W = min(W, avail)
        mono = self.tv8.read(tv_end - W, W)
        if np.abs(mono[-A * 3:]).max() < 1e-4:
            if self.state == "acquiring":
                self.message = ("No TV audio. Is the video playing, and is the browser "
                                "set to the capture device?")
            return
        rs, re = self.radio8.start, self.radio8.end
        if re - rs < W:
            if self.state == "acquiring":
                self.message = f"Buffering radio ({(re - rs) / A:.0f} s)"
            return
        hay = self.radio8.read(rs, re - rs)
        side = self.tv8s.read(tv_end - W, W)
        needles = [mono]
        if np.std(side) > 0.05 * np.std(mono):   # a real stereo picture
            needles.append(side)
        t0 = tv_end - W
        for src, m in zip(("mono", "side"), find_offsets(needles, hay)):
            if m:
                self._add(((rs + m.lag) - t0) * DEC, m, t0, tv_end, src,
                          edge=(len(hay) - W - m.lag) / A)

        if self.state != "locked":
            # maybe the radio is *behind* the video: look for recent radio in TV history
            th = self.tv8.read(tv_start, avail)
            if avail >= W + A:
                m2 = find_offsets([self.radio8.read(re - W, W)], th)[0]
                if m2:
                    tt = tv_start + m2.lag
                    self._add(((re - W) - tt) * DEC, m2, tt, tt + W, "rev",
                              edge=(avail - W - m2.lag) / A)

    def _add(self, off48, m, t0, t1, src, edge):
        self.last_match = dict(score=round(m.score, 1), ratio=round(m.ratio, 2), t=time.time())
        if DEBUG:
            self.log(f"  meas {src:4s} dc={(off48 + self.skip48) / SR:+9.3f}s score {m.score:5.1f} "
                     f"ratio {m.ratio:4.2f} edge {edge:6.2f}s")
        if m.score < MIN_SCORE:
            return
        e = dict(dc=off48 + self.skip48, score=m.score, t0=t0, t1=t1, wall=time.time())
        self.meas.append(e)
        self._new.append(e)

    def _clusters(self):
        cutoff = time.time() - KEEP_S
        while self.meas and self.meas[0]["wall"] < cutoff:
            self.meas.popleft()
        ms = sorted(self.meas, key=lambda e: e["dc"])
        groups, cur = [], []
        for e in ms:
            if cur and e["dc"] - cur[-1]["dc"] > TOL:
                groups.append(cur)
                cur = []
            cur.append(e)
        if cur:
            groups.append(cur)
        out = []
        for g in groups:
            spans = sorted((e["t0"], e["t1"]) for e in g)
            cov, ce = 0, None
            for a, b in spans:  # union length of the TV time each match covers
                if ce is None or a > ce:
                    cov += b - a
                    ce = b
                elif b > ce:
                    cov += b - ce
                    ce = b
            out.append(dict(dc=int(np.median([e["dc"] for e in g])), n=len(g),
                            nwin=len({e["t0"] for e in g}),
                            med=float(np.median([e["score"] for e in g])),
                            cov=cov / ANALYSIS_SR, best=max(e["score"] for e in g),
                            last=max(e["wall"] for e in g)))
        return out

    @staticmethod
    def _qualifies(c, moving=False):
        """Enough independent agreement to trust this offset?

        One good match isn't enough: anything that airs on both the TV and the
        radio (an ad, a network promo) matches well, at the wrong offset, for
        as long as it lasts. The game keeps matching at one offset for the
        whole broadcast, so require the same offset from several separate
        windows covering about a minute of TV audio. Very strong matches
        (horns, buzzers, PA music) can lock a little sooner.
        """
        if c["nwin"] < 2:
            return False
        steady = c["cov"] >= (75 if moving else 60) and c["nwin"] >= 3 and c["med"] >= 7.5
        strong = c["best"] >= 15 and c["cov"] >= (50 if moving else 40)
        return steady or strong

    def _decide(self):
        if self.pausing:
            return
        cs = self._clusters()
        self.evidence_s = max((c["cov"] for c in cs if c["best"] >= 9), default=0.0)
        if self.state == "locked":
            mine = [e for e in self._new if abs(e["dc"] - self.lock_dc) <= TOL]
            if mine:
                self.lock_dc = max(mine, key=lambda e: e["score"])["dc"]
                self.last_confirm = time.time()
                self.diverging = False
                self.align_request = True
                self.message = "Synced"
                return
            movers = [c for c in cs if abs(c["dc"] - self.lock_dc) > 2 * TOL
                      and self._qualifies(c, moving=True)
                      and c["last"] > (self.last_confirm or 0)]
            if movers:
                c = max(movers, key=lambda c: (c["last"], c["cov"]))
                self.log(f"sync moved by {(c['dc'] - self.lock_dc) / SR:+.2f} s")
                self._set_lock(c)
            else:
                self.diverging = bool(self._new)
            return
        if self.state in ("acquiring", "radio_behind"):
            q = [c for c in cs if self._qualifies(c)]
            if q:
                self._set_lock(max(q, key=lambda c: (c["last"], c["cov"])))
            elif self.state == "acquiring" and cs and self.evidence_s >= WINDOW_S:
                self.message = f"Match found, confirming ({self.evidence_s:.0f} of 60 s)"

    def _set_lock(self, c):
        now = time.monotonic()
        desired = (self._tv_end_now(now) + self._lat() + c["dc"] - self.skip48
                   - int(self.settings["trim_ms"] / 1000 * SR))
        behind = (desired - self.radio48.end) / SR
        if behind > -0.5:
            self.behind_s = behind + 2.0     # pause long enough to leave 2 s of margin
            self.lock_dc = None
            if self.state != "radio_behind":
                self.log(f"radio is ~{behind:.1f} s behind the video")
            self.state = "radio_behind"
            self._auto_pause(self.behind_s)
            return
        first = self.state != "locked"
        self.lock_dc = c["dc"]
        self.behind_s = None
        self.diverging = False
        self.last_confirm = time.time()
        self.align_request = True
        self.state = "locked"
        self.message = "Synced"
        if first:
            self.log(f"locked: radio delayed {(self.radio48.end - desired) / SR:.1f} s "
                     f"({c['nwin']} windows over {c['cov']:.0f} s, best {c['best']:.1f})")

    # ------------------------------------------------------ auto pause
    def _auto_pause(self, secs):
        manual = (f"Radio is about {secs:.0f} s behind the video. Pause the video for "
                  f"{secs:.0f} s, then press play.")
        if self.pausing:
            return
        if not self.cfg.get("auto_pause", True) or time.time() - self.last_autopause < 60:
            self.message = manual
            return
        self.pausing = True
        self.last_autopause = time.time()
        threading.Thread(target=self._do_pause, args=(min(secs, 150), manual),
                         daemon=True).start()

    def _do_pause(self, secs, manual):
        try:
            self.message = "Radio is behind. Pausing the video so it can catch up..."
            h = self.media.pause()
            if h is None:
                self.log("auto-pause: no browser video found in Windows media controls")
                self.message = manual
                return
            t0 = time.monotonic()
            while time.monotonic() - t0 < 3 and not self.hold:
                time.sleep(0.05)
            if not self.hold:
                self.media.resume(h)
                self.log("auto-pause: paused a player but the TV audio kept going; undid it")
                self.message = manual
                return
            self.log(f"auto-pause: video paused for {secs:.0f} s")
            end = time.monotonic() + secs
            while time.monotonic() < end and not self._stop.is_set():
                self.message = (f"Radio is behind. Video paused so it can catch up: "
                                f"{end - time.monotonic():.0f} s")
                time.sleep(0.25)
            self.media.resume(h)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 3 and self.hold:
                time.sleep(0.05)
            self.log("auto-pause: video resumed" + ("" if not self.hold else
                                                     " (but TV audio still silent)"))
            self.message = "Video resumed, locking..."
        finally:
            self.pausing = False
            self.force_sync.set()

    # --------------------------------------------------------------- status
    def status(self):
        rp = self.read_pos
        st = self.cfg["stations"].get(self.station) if self.station else None
        return dict(
            state=self.state, message=self.message,
            station=self.station, station_name=st["name"] if st else None,
            stations={k: v["name"] for k, v in self.cfg["stations"].items()},
            radio_connected=bool(self.radio_src and self.radio_src.connected),
            buffered_s=round((self.radio48.end - self.radio48.start) / SR, 1),
            delay_s=round((self.radio48.end - rp) / SR, 2) if rp is not None else None,
            behind_s=self.behind_s, hold=self.hold, evidence_s=round(self.evidence_s),
            last_match=self.last_match, last_confirm=self.last_confirm,
            levels={k: round(v, 4) for k, v in self.levels.items()},
            tv_error=self.tv.error, underruns=self.underruns,
            settings=self.settings, logs=list(self.logs)[-12:],
        )
