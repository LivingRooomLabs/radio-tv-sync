"""Phone remote: a tiny HTTP server with one page and a JSON API."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import configstore

PAGE = (Path(__file__).parent / "remote.html").read_bytes()


def make_server(engine, host, port, config_path=None):
    def save_station(req):
        key = configstore.check_key(req.get("key"))
        st = configstore.clean_station(req)
        old = engine.cfg["stations"].get(key)
        if config_path:
            configstore.update_json(config_path,
                                    lambda d: d.setdefault("stations", {}).__setitem__(key, st))
        engine.cfg["stations"][key] = dict(old or {}, **st)
        if engine.station == key and old and old.get("url") != st["url"]:
            engine.set_station(key)               # reconnect to the new URL
        engine.log(f"station {key} saved")

    def delete_station(key):
        if engine.station == key:
            engine.set_station(None)
        if config_path:
            configstore.update_json(config_path, lambda d: d.get("stations", {}).pop(key, None))
        engine.cfg["stations"].pop(key, None)
        engine.log(f"station {key} deleted")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGE)))
                self.end_headers()
                self.wfile.write(PAGE)
            elif self.path == "/api/status":
                self._json(engine.status())
            elif self.path == "/api/stations":
                self._json({k: dict(name=v.get("name", k), url=v.get("url", ""))
                            for k, v in engine.cfg["stations"].items()})
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path != "/api/cmd":
                return self.send_error(404)
            # A JSON body can't be sent cross-site without CORS, so this keeps
            # other web pages from driving the remote.
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json({"error": "expected application/json"}, 415)
            try:
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n) or b"{}")
                cmd = req.get("cmd")
                if cmd == "station":
                    key = req.get("key") or None
                    if key and key not in engine.cfg["stations"]:
                        return self._json({"error": "unknown station"}, 400)
                    engine.set_station(key)
                elif cmd == "nudge":
                    engine.nudge(float(req["ms"]))
                elif cmd == "auto":
                    engine.set_auto(bool(req["on"]))
                elif cmd == "resync":
                    engine.resync()
                elif cmd == "levels":
                    engine.set_levels(**{k: req[k] for k in
                                         ("radio_gain", "crowd_gain", "passthrough") if k in req})
                elif cmd == "save_station":
                    save_station(req)
                elif cmd == "delete_station":
                    delete_station(req.get("key"))
                elif cmd == "test_stream":
                    ok, detail = configstore.probe_stream(req.get("url"))
                    return self._json(dict(ok=ok, detail=detail))
                else:
                    return self._json({"error": "unknown cmd"}, 400)
                self._json(engine.status())
            except Exception as e:
                self._json({"error": str(e)}, 400)

    return ThreadingHTTPServer((host, port), Handler)
