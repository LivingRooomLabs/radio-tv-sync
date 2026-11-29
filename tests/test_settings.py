"""Offline tests for settings: channel numbers.

Run:  python tests/test_settings.py
"""
import json
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from radiosync import configstore  # noqa: E402
from radiosync.channel import App  # noqa: E402


def check(label, got, want):
    ok = got == want
    print(("ok   " if ok else "FAIL ") + label + ("" if ok else f": got {got!r}, want {want!r}"))
    return ok


def raises(fn):
    try:
        fn()
    except ValueError as e:
        return str(e)
    return None


def fake_app(path, numbers):
    """Just what App.save_numbers uses: channels with a ccfg, a lock, a file, a log."""
    chans = {k: SimpleNamespace(ccfg=dict(name=k.upper(), number=n)) for k, n in numbers.items()}
    path.write_text(json.dumps({"channels": {k: dict(c.ccfg) for k, c in chans.items()}, "port": 8766}))
    logs = []
    return SimpleNamespace(channels=chans, lock=threading.RLock(), channels_path=path, log=logs.append), logs


def main():
    tmp = Path(tempfile.mkdtemp()) / "channels.json"
    app, logs = fake_app(tmp, {"uva": "9001", "canes": "9002"})
    App.save_numbers(app, {"numbers": {"uva": "1.1", "canes": " 1.2 "}})
    saved = json.loads(tmp.read_text())
    app2, _ = fake_app(tmp, {"uva": "9001", "canes": "9002"})
    swap_err = raises(lambda: App.save_numbers(app2, {"numbers": {"uva": "9002"}}))
    results = [
        check("decimal and whole numbers accepted", configstore.check_numbers({"a": "1.1", "b": "9001", "c": ""}),
              {"a": "1.1", "b": "9001", "c": ""}),
        check("letters rejected", bool(raises(lambda: configstore.check_numbers({"a": "1.1a"}))), True),
        check("two dots rejected", bool(raises(lambda: configstore.check_numbers({"a": "1.1.1"}))), True),
        check("duplicate number rejected", "used by both" in (raises(
            lambda: configstore.check_numbers({"a": "1.1", "b": "1.1"})) or ""), True),
        check("blank numbers may repeat", configstore.check_numbers({"a": "", "b": ""}), {"a": "", "b": ""}),
        check("bulk save writes the file", (saved["channels"]["uva"]["number"], saved["channels"]["canes"]["number"]),
              ("1.1", "1.2")),
        check("bulk save keeps other settings", (saved["port"], saved["channels"]["uva"]["name"]), (8766, "UVA")),
        check("bulk save updates the running channels",
              (app.channels["uva"].ccfg["number"], app.channels["canes"].ccfg["number"]), ("1.1", "1.2")),
        check("bulk save is logged", logs, ["settings: channel numbers saved: uva=1.1, canes=1.2"]),
        check("moving one onto another's number is refused", "used by both" in (swap_err or ""), True),
        check("refused save leaves the file alone", json.loads(tmp.read_text())["channels"]["uva"]["number"], "9001"),
        check("unknown channel refused", bool(raises(lambda: App.save_numbers(app, {"numbers": {"zzz": "5"}}))), True),
    ]
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
