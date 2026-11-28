"""Phone remote: a tiny HTTP server with one page and a JSON API."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = (Path(__file__).parent / "remote.html").read_bytes()


def make_server(engine, host, port):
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
            else:
                self.send_error(404)

        def do_POST(self):
            if self.path != "/api/cmd":
                return self.send_error(404)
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
                else:
                    return self._json({"error": "unknown cmd"}, 400)
                self._json(engine.status())
            except Exception as e:
                self._json({"error": str(e)}, 400)

    return ThreadingHTTPServer((host, port), Handler)
