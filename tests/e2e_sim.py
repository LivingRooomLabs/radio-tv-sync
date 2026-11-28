"""End-to-end simulation on the real audio devices (silent: virtual sinks only).

Starts its own copy of the app (port 8766, separate settings) and feeds it:
  * radio: 99.9 The Fan, re-served by a local relay delayed by RADIO_DELAY s
  * fake TV, played into the TV capture device:
        WINA (stands in for the ESPN announcers, full level)
      + 99.9 The Fan delayed TV_DELAY s at -12 dB (stands in for shared arena sound)
So the radio runs (TV_DELAY - RADIO_DELAY) s ahead of the TV; negative = behind.

The fake TV pauses whenever a media session whose app id contains "claude" is
paused (play a clip in the Claude browser pane first). That lets the app's
automatic pause-the-video feature be exercised for real.

Usage: python tests/e2e_sim.py <tv_delay> <radio_delay> [--pause-test]
"""
import asyncio
import json
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import sounddevice as sd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radiosync.engine import Engine, RadioSource, SR, CH, BLOCK  # noqa: E402
from radiosync.ring import RingBuffer  # noqa: E402
from radiosync.sync import Decimator, find_offset  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
base = json.loads((ROOT / "config.json").read_text())
TV_DELAY = float(sys.argv[1])
RADIO_DELAY = float(sys.argv[2])
PAUSE_TEST = "--pause-test" in sys.argv
PORT, RELAY = 8766, 8797
API = f"http://localhost:{PORT}"


def log(m):
    print(time.strftime("%H:%M:%S ") + "[sim] " + m, flush=True)


def api(path, body=None):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body else None)
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


# ---- source audio
fan = RingBuffer(SR * 200, CH)
wina = RingBuffer(SR * 60, CH)
RadioSource(base["stations"]["canes"]["url"], fan.write, log).start()
RadioSource(base["stations"]["uva"]["url"], wina.write, log).start()
while fan.end < (max(TV_DELAY, RADIO_DELAY) + 2) * SR or wina.end < 2 * SR:
    time.sleep(0.5)
log("source buffers ready")


# ---- relay: the app's "radio station", RADIO_DELAY behind live
class Relay(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.end_headers()
        hdr = (b"RIFF" + struct.pack("<I", 0xFFFFFFF0) + b"WAVEfmt " +
               struct.pack("<IHHIIHH", 16, 1, CH, SR, SR * CH * 2, CH * 2, 16) +
               b"data" + struct.pack("<I", 0xFFFFFFCC))
        self.wfile.write(hdr)
        pos = fan.end - int(RADIO_DELAY * SR)
        t0, sent = time.monotonic(), 0
        try:
            while True:
                due = int((time.monotonic() - t0) * SR) + SR // 2 - sent
                if due > 0:
                    x = fan.read(pos, due)
                    pos += due
                    sent += due
                    self.wfile.write((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
                time.sleep(0.02)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", RELAY), Relay).serve_forever,
                 daemon=True).start()

# ---- fake TV
tv_dev = Engine._find_output(base["devices"]["tv_capture"])
st = {"fan": fan.end - int(TV_DELAY * SR), "wina": wina.end - SR, "paused": False, "buffering": False}
g_shared = 10 ** (-12 / 20)


def cb(out, frames, ti, status):
    if st["paused"] or st["buffering"]:
        out[:] = 0
        return
    a, b = wina.read(st["wina"], frames), fan.read(st["fan"], frames)
    st["wina"] += frames
    st["fan"] += frames
    out[:] = np.clip(a + g_shared * b, -1, 1)


stream = sd.OutputStream(device=tv_dev, samplerate=SR, channels=CH, blocksize=BLOCK,
                         dtype="float32", callback=cb,
                         extra_settings=sd.WasapiSettings(auto_convert=True))
stream.start()
log(f"fake TV playing; radio is {TV_DELAY - RADIO_DELAY:+.0f} s relative to TV "
    f"({'ahead' if TV_DELAY > RADIO_DELAY else 'behind'})")


def watch_media():
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as Mgr)

    async def run():
        mgr = await Mgr.request_async()
        was = None
        while True:
            paused = False
            for s in mgr.get_sessions():
                if "claude" in (s.source_app_user_model_id or "").lower():
                    paused = s.get_playback_info().playback_status == 5
            if paused != was:
                log("fake TV " + ("PAUSED by media control" if paused else "playing"))
                was = paused
            st["paused"] = paused
            await asyncio.sleep(0.1)
    asyncio.run(run())


threading.Thread(target=watch_media, daemon=True).start()

# ---- the app under test
tmp = Path(tempfile.mkdtemp(prefix="grs_sim_"))
cfg = dict(base, port=PORT, bind="127.0.0.1", media_apps=["claude"],
           stations={"sim": {"name": "Sim radio", "url": f"http://127.0.0.1:{RELAY}/r.wav"}})
(tmp / "config.json").write_text(json.dumps(cfg))
app = subprocess.Popen([sys.executable, "-u", "-m", "radiosync", "--config", str(tmp / "config.json")],
                       cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
threading.Thread(target=lambda: [print("   [app] " + l, end="", flush=True) for l in app.stdout],
                 daemon=True).start()
for _ in range(30):
    try:
        api("/api/status")
        break
    except Exception:
        time.sleep(0.5)

# ---- verification helpers
import soundcard as sc  # noqa: E402
warnings.filterwarnings("ignore")
lbs = {m.name: m for m in sc.all_microphones(include_loopback=True) if m.isloopback}
tv_lb = next(m for n, m in lbs.items() if base["devices"]["tv_capture"] in n)
out_lb = next(m for n, m in lbs.items() if base["devices"]["radio_output"] in n)


def verify(label, secs=12):
    recs = {}

    def rec(name, m):
        import ctypes
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        with m.recorder(samplerate=SR, channels=CH, blocksize=480) as r:
            recs[name] = np.concatenate([r.record(numframes=4800) for _ in range(secs * 10)])

    ths = [threading.Thread(target=rec, args=(n, m)) for n, m in (("tv", tv_lb), ("out", out_lb))]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    tv8, out8 = Decimator().process(recs["tv"]), Decimator().process(recs["out"])
    mid, W = len(tv8) // 2, 4 * 8000
    m = find_offset(out8[mid - W // 2: mid + W // 2], tv8)
    lag_ms = ((mid - W // 2) - m.lag) / 8000 * 1000
    ok = m.score > 15 and abs(lag_ms) < 60
    log(f"{'PASS' if ok else 'FAIL'} {label}: radio {'late' if lag_ms > 0 else 'early'} by "
        f"{abs(lag_ms):.0f} ms (score {m.score:.1f})")
    return ok


results = []
try:
    api("/api/cmd", {"cmd": "station", "key": "sim"})
    t0 = time.time()
    last_msg = None
    while time.time() - t0 < 240:
        s = api("/api/status")
        if s["message"] != last_msg:
            log(f"app: {s['state']} - {s['message']}")
            last_msg = s["message"]
        if s["state"] == "locked":
            break
        time.sleep(1)
    else:
        log("FAIL: never locked")
        sys.exit(1)
    log(f"locked after {time.time() - t0:.0f} s; radio delay {s['delay_s']} s")
    time.sleep(3)
    results.append(verify("after lock"))
    if PAUSE_TEST:
        log("simulating 6 s of buffering (TV silent)")
        st["buffering"] = True
        time.sleep(6)
        st["buffering"] = False
        time.sleep(1)
        results.append(verify("right after buffering"))
        time.sleep(20)
        results.append(verify("20 s later (after re-measure)"))
    s = api("/api/status")
    log(f"final: {s['state']}, underruns {s['underruns']}; "
        f"{'ALL PASS' if all(results) else 'SOME FAILED'}")
finally:
    stream.stop()
    app.terminate()
