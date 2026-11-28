"""Thread-safe ring buffer addressed by absolute sample index."""
import threading

import numpy as np


class RingBuffer:
    """Holds the most recent `capacity` frames of a stream.

    Frames are addressed by absolute index (0 = first frame ever written),
    so readers can keep their own position without caring about wraparound.
    """

    def __init__(self, capacity: int, channels: int = 1, dtype=np.float32):
        self.capacity = int(capacity)
        self.channels = channels
        shape = (self.capacity, channels) if channels > 1 else (self.capacity,)
        self._buf = np.zeros(shape, dtype=dtype)
        self._end = 0  # absolute index one past the newest frame
        self._lock = threading.Lock()

    @property
    def end(self) -> int:
        return self._end

    @property
    def start(self) -> int:
        """Oldest absolute index still held."""
        return max(0, self._end - self.capacity)

    def reset(self):
        with self._lock:
            self._end = 0
            self._buf[:] = 0

    def write(self, x: np.ndarray):
        n = len(x)
        if n == 0:
            return
        with self._lock:
            if n >= self.capacity:
                x = x[-self.capacity:]
                self._end += n - self.capacity
                n = self.capacity
            i = self._end % self.capacity
            first = min(n, self.capacity - i)
            self._buf[i:i + first] = x[:first]
            if first < n:
                self._buf[:n - first] = x[first:]
            self._end += n

    def read(self, start: int, n: int) -> np.ndarray:
        """Copy frames [start, start+n). Frames not held are returned as zeros."""
        shape = (n, self.channels) if self.channels > 1 else (n,)
        out = np.zeros(shape, dtype=self._buf.dtype)
        with self._lock:
            lo = max(start, self.start)
            hi = min(start + n, self._end)
            if hi <= lo:
                return out
            m = hi - lo
            i = lo % self.capacity
            first = min(m, self.capacity - i)
            o = lo - start
            out[o:o + first] = self._buf[i:i + first]
            if first < m:
                out[o + first:o + m] = self._buf[:m - first]
        return out
