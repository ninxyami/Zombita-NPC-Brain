"""A relay for an engine that runs somewhere else (Railway, a VPS, any cloud): plan section 9.4.

PZ's Lua can only read and write files on the game machine, so a small relay runs next to the game and mirrors the
two bridge files: it sends Lua's zns_out.txt to the engine and writes the engine's zns_in.txt back. Both files
are small (trimmed), so a whole-file mirror 4 times a second is cheap, and the bridge's own rules (heads, gens, n,
acknowledgements) work unchanged. The internet round trip adds about 50 to 200 ms.

Engine side:  ZNS_RELAY_TOKEN=<secret> python -m zns_brain --dir /data/lua --serve 8765
Game side:    ZNS_RELAY_TOKEN=<secret> python -m zns_brain.relay --dir "C:/Users/<you>/Zomboid/Lua" --url https://...
              (on game builds from the 12-14 patch on, the game side follows the mod's files into
              Zomboid/mod_storage/zombitanpcsystem by itself: storage.pick, the same rule as the engine's bridge)

Stdlib only. Put HTTPS in front of --serve (Railway and most hosts do that for you); the token goes in a header,
never in the address. A managed PZ host that doesn't let you run your own program can run neither the engine nor this.
"""

import argparse
import hashlib
import hmac
import http.server
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request

from . import protocol, storage

log = logging.getLogger("zns_brain.relay")

MAX_BODY = 1 << 20          # a bridge file is a few KB; refuse anything over 1 MB
HEADER = "X-ZNS-Token"
POLL_S = 0.25


def write_atomic(path, data):
    """Replace a file in one step (temp + replace). On Windows a reader holding it open makes this fail: False, try
    again next time."""
    tmp = path + ".relay.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read(MAX_BODY + 1)
    except OSError:
        return None


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "zns-relay/" + protocol.ENGINE_VERSION

    def _ok(self):
        tok = self.headers.get(HEADER) or ""
        if not self.server.token or not hmac.compare_digest(tok, self.server.token):
            self.send_response(403)
            self.end_headers()
            return False
        return True

    def do_PUT(self):
        if self.path != "/out" or not self._ok():
            if self.path != "/out":
                self.send_response(404)
                self.end_headers()
            return
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            self.send_response(413)
            self.end_headers()
            return
        body = self.rfile.read(n)
        ok = write_atomic(os.path.join(self.server.dir, protocol.OUT_FILE), body)
        self.send_response(204 if ok else 503)
        self.end_headers()

    def do_GET(self):
        if self.path != "/in" or not self._ok():
            if self.path != "/in":
                self.send_response(404)
                self.end_headers()
            return
        data = read(os.path.join(self.server.dir, protocol.IN_FILE))
        if not data:
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *a):          # quiet: one line per request would flood the log
        pass


def serve(dir_, port, token, host="0.0.0.0"):
    """The engine side: serve the bridge files of dir_ on port (in a background thread). None if no token."""
    if not token:
        log.error("--serve needs ZNS_RELAY_TOKEN in the environment (a long random secret, the same on both sides)")
        return None
    srv = http.server.ThreadingHTTPServer((host, port), Handler)
    srv.dir, srv.token = dir_, token
    threading.Thread(target=srv.serve_forever, name="zns-relay", daemon=True).start()
    log.info("relay: serving %s on port %d", dir_, srv.server_address[1])
    return srv


class Relay:
    """The game side: mirror zns_out.txt up, zns_in.txt down."""

    def __init__(self, dir_, url, token, opener=None):
        self.dir, self.url, self.token = dir_, url.rstrip("/"), token
        self.folder = None          # where the game's bridge files are (storage.pick, looked at every round)
        self.open = opener or urllib.request.urlopen
        self.sent = None
        self.got = None
        self.errors = 0
        self.rtt_ms = None

    def _req(self, method, path, data=None):
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={HEADER: self.token})
        return self.open(req, timeout=5)

    def step(self):
        """One round. True if both directions went through (or had nothing to do)."""
        t0 = time.monotonic()
        folder = storage.pick(self.dir, self.folder)
        if folder != self.folder:
            if self.folder is not None:
                log.info("relay: the game writes its bridge file in %s now (was %s)", folder, self.folder)
            self.folder, self.sent, self.got = folder, None, None
        try:
            out = read(os.path.join(folder, protocol.OUT_FILE))
            if out is not None and len(out) <= MAX_BODY:
                h = hashlib.sha1(out).digest()
                if h != self.sent:
                    with self._req("PUT", "/out", out):
                        pass
                    self.sent = h
            with self._req("GET", "/in") as r:
                data = r.read(MAX_BODY + 1) if getattr(r, "status", 200) == 200 else b""
            if data and len(data) <= MAX_BODY:
                h = hashlib.sha1(data).digest()
                if h != self.got and write_atomic(os.path.join(folder, protocol.IN_FILE), data):
                    self.got = h
        except (urllib.error.URLError, OSError) as e:
            self.errors += 1
            if self.errors in (1, 10, 100) or self.errors % 1000 == 0:
                log.warning("relay: can't reach the engine at %s (%s)", self.url, e)
            return False
        self.rtt_ms = (time.monotonic() - t0) * 1000
        self.errors = 0
        return True


def main(argv=None):
    ap = argparse.ArgumentParser(prog="zns_brain.relay", description="Mirror the bridge files to a remote engine")
    ap.add_argument("--dir", required=True, help="the game's Zomboid/Lua folder")
    ap.add_argument("--url", required=True, help="the remote engine's address (https://...)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.environ.get("ZNS_RELAY_TOKEN")
    if not token:
        log.error("set ZNS_RELAY_TOKEN in the environment (the same secret as the engine side)")
        return 1
    r = Relay(args.dir, args.url, token)
    log.info("relay: %s <-> %s", args.dir, args.url)
    last = time.monotonic()
    while True:
        r.step()
        if time.monotonic() - last > 600 and r.rtt_ms is not None:
            last = time.monotonic()
            log.info("relay: round trip %.0f ms", r.rtt_ms)
        time.sleep(POLL_S)


if __name__ == "__main__":
    sys.exit(main())
