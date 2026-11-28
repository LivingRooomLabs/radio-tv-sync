"""Run: python -m radiosync [--config path/to/config.json]"""
import argparse
import json
import socket
import sys
from pathlib import Path

from .engine import Engine
from .web import make_server

ROOT = Path(__file__).resolve().parents[1]


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, default=ROOT / "config.json")
    args = ap.parse_args()
    cfg = json.loads(args.config.read_text())
    engine = Engine(cfg, args.config.with_name("settings.json"))
    try:
        engine.start()
    except Exception as e:
        print(f"Startup failed: {e}")
        sys.exit(1)
    port = int(cfg.get("port", 8765))
    srv = make_server(engine, cfg.get("bind", "0.0.0.0"), port, args.config)
    print(f"\nGame Radio Sync running.\n  Phone remote:  http://{lan_ip()}:{port}/\n"
          f"  This PC:       http://localhost:{port}/\nCtrl+C to quit.\n", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
