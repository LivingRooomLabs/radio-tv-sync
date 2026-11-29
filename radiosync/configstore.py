"""Saving settings edited in the browser, and testing a stream URL."""
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
from pathlib import Path

_lock = threading.Lock()
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def update_json(path: Path, fn):
    """Re-read `path`, let fn(data) change it, write it back atomically.
    Re-reading keeps anything not loaded into memory (e.g. channels skipped
    with --only) and any hand edits made since start-up."""
    with _lock:
        data = json.loads(path.read_text()) if path.exists() else {}
        fn(data)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return data


def hash_password(pw, iterations=200_000):
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${h}"


def verify_password(pw, stored):
    try:
        algo, it, salt, h = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it)).hex()
        return hmac.compare_digest(got, h)
    except (ValueError, AttributeError):
        return False


def ensure_json(path: Path, default):
    """Create a missing config file so a fresh install can start empty and be
    set up from the settings page."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        update_json(path, lambda d: d.update(default))
        return True
    return False


def check_key(key):
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise ValueError("key: use 1-32 lower-case letters, digits, - or _")
    return key


NUMBER_RE = re.compile(r"^\d{1,5}(?:\.\d{1,3})?$")


def check_numbers(numbers):
    """{channel key: number} -> the same with numbers cleaned. A number is what
    the IPTV player shows: digits with an optional dot part ("9001", "1.1").
    Blank is allowed (the player numbers it); two channels can't share one."""
    out, seen = {}, {}
    for key, n in numbers.items():
        n = str(n or "").strip()
        if n and not NUMBER_RE.match(n):
            raise ValueError(f"channel number {n!r}: use digits, optionally with a dot, like 9001 or 1.1")
        if n and n in seen:
            raise ValueError(f"channel number {n} is used by both {seen[n]} and {key}")
        if n:
            seen[n] = key
        out[key] = n
    return out


def check_url(url):
    if not isinstance(url, str) or not re.match(r"https?://[^\s]+$", url.strip()):
        raise ValueError("stream URL must start with http:// or https://")
    return url.strip()


def clean_station(req):
    name = str(req.get("name") or "").strip()
    if not name:
        raise ValueError("station name is required")
    return dict(name=name[:80], url=check_url(req.get("url")))


def probe_stream(url, seconds=4, timeout=25):
    """Try to decode a few seconds of audio. Returns (ok, detail)."""
    url = check_url(url)
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info",
           "-rw_timeout", "15000000", "-i", url, "-vn", "-t", str(seconds),
           "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        return False, "ffmpeg not found on PATH"
    except subprocess.TimeoutExpired:
        return False, f"no audio within {timeout} s"
    err = p.stderr.decode(errors="replace")
    audio = next((ln.split("Audio:", 1)[1].strip() for ln in err.splitlines()
                  if "Audio:" in ln and "Stream #0" in ln), None)
    if p.returncode == 0 and audio:
        return True, "Audio: " + audio[:120]
    last = [ln.strip() for ln in err.splitlines() if ln.strip()][-1:] or ["no audio stream"]
    return False, last[0][:200]
