"""Offline check of the GCC-PHAT matcher on real broadcast audio.

Builds a fake "TV" and "radio" feed from three recordings:
  tv    = commentary A + arena sound
  radio = commentary B + arena sound (different EQ/level, shifted in time)
and checks the matcher recovers the shift, plus a null test with no shared
arena sound to see what score a false match reaches.

Usage: python tests/test_sync_offline.py <dir with fan.wav wina.wav arena.wav>
"""
import sys
from pathlib import Path

import numpy as np
from scipy import signal
from scipy.io import wavfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radiosync.sync import find_offset  # noqa: E402

SR = 8000


def load(p):
    sr, x = wavfile.read(p)
    assert sr == SR
    x = x.astype(np.float32) / 32768
    return x / (np.std(x) + 1e-9)


def main(d):
    d = Path(d)
    fan, wina, arena = (load(d / f) for f in ("fan.wav", "wina.wav", "arena.wav"))
    n = min(map(len, (fan, wina, arena)))
    fan, wina, arena = fan[:n], wina[:n], arena[:n]
    # radio gets a differently-EQ'd copy of the arena sound
    b, a = signal.butter(2, [300, 2500], btype="band", fs=SR)
    arena_radio = signal.lfilter(b, a, arena)
    arena_radio /= np.std(arena_radio)

    shift = int(37.3 * SR)        # radio is 37.3 s ahead of the TV
    W = 15 * SR
    tv_start = 60 * SR            # TV window starts here (TV timeline)
    expected = tv_start - shift   # where that content sits in the radio buffer

    print(f"expected lag {expected / SR:.3f} s")
    for db in (-6, -12, -18, -24):
        g = 10 ** (db / 20)
        radio = fan + g * arena_radio
        tv = np.zeros(n, np.float32)
        tv[shift:] = arena[: n - shift]
        tv = wina + g * tv
        m = find_offset(tv[tv_start:tv_start + W], radio)
        err = (m.lag - expected) / SR * 1000
        print(f"arena {db:+d} dB: lag {m.lag / SR:.3f} s  err {err:+.1f} ms  "
              f"score {m.score:.1f}  ratio {m.ratio:.2f}")

    # null test: nothing shared
    nulls = []
    for st in range(0, n - W, 5 * SR):
        m = find_offset(wina[st:st + W], fan)
        nulls.append((m.score, m.ratio))
    s = np.array(nulls)
    print(f"null: max score {s[:, 0].max():.1f}  mean {s[:, 0].mean():.1f}  "
          f"max ratio {s[:, 1].max():.2f}")


if __name__ == "__main__":
    main(sys.argv[1])
