#!/usr/bin/env python3
"""snapshot_site SNAP OVERLAY PORT — the hl-publish Worker and the site, on 127.0.0.1, over a snapshot of the live files.

Runs inside a Daytona sandbox, which can reach neither. publish_stage.py then does its whole run unchanged: reads come
from SNAP (or from OVERLAY once written), writes land in OVERLAY and nowhere else. SNAP/index.json is
{key: null | {"etag", "size", "file", "head": bool}}: null = absent on the live site (404); a key that is not listed was
never read, so it answers 500 and the run fails closed. daytona_publish.apply() uploads OVERLAY from Oracle.
"""
import hashlib, json, os, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE = {"/api/manifest": "meta/manifest.json", "/data/summary.json": "meta/summary.json",
        "/data/hospitals.json": "meta/hospitals.json", "/data/prices/index.json": "prices/index.json"}


def handler(snap, overlay):
    with open(os.path.join(snap, "index.json")) as f: known = json.load(f)
    parts = {}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass

        def send(self, code, body=b"", headers=None):
            if isinstance(body, dict): body = json.dumps(body).encode()
            self.send_response(code)
            for k, v in (headers or {}).items(): self.send_header(k, v)
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            if self.command != "HEAD": self.wfile.write(body)

        def body(self):
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def read(self, key, whole):
            """(status, bytes, headers) of a key as it is after this run's own writes."""
            path = os.path.join(overlay, key)
            if os.path.isfile(path):
                with open(path, "rb") as f: b = f.read()
                return 200, b, {"x-etag": hashlib.md5(b).hexdigest(), "x-size": str(len(b))}
            if key not in known: return 500, b"not in the snapshot", {}
            e = known[key]
            if e is None: return 404, b"", {}
            if e.get("head") and whole: return 500, b"only the head of this file is in the snapshot", {}
            with open(os.path.join(snap, e["file"]), "rb") as f: b = f.read()
            return 200, b, {"x-etag": e["etag"], "x-size": str(e["size"])}

        def do_GET(self):
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            if path.startswith("/o/"): return self.send(*self.read(path[3:], False))
            key = SITE.get(path) or (f"prices/{path[12:]}.json" if path.startswith("/api/prices/") else None)
            return self.send(*self.read(key, True)) if key else self.send(500, b"unknown path")
        do_HEAD = do_GET

        def write(self, key, b):
            path = os.path.normpath(os.path.join(overlay, key))
            if not path.startswith(overlay + os.sep): return self.send(403)
            want = self.headers.get("x-if-match")
            if want and self.read(key, False)[2].get("x-etag") != want: return self.send(412, {"error": "precondition failed"})
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f: f.write(b)
            return self.send(200, {"ok": True})

        def do_PUT(self):
            b = self.body()
            path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
            return self.write(path[3:], b) if path.startswith("/o/") else self.send(404)

        def do_POST(self):
            b, u = self.body(), urllib.parse.urlsplit(self.path)
            path, q = urllib.parse.unquote(u.path), dict(urllib.parse.parse_qsl(u.query))
            if path.startswith("/lock/"): return self.send(200, {"ok": True})        # the real lock is taken by apply()
            if not path.startswith("/mp/"): return self.send(404)
            key = path[4:]
            if "id" not in q: parts[key] = {}; return self.send(200, {"id": "1"})
            if "part" in q:
                parts[key][int(q["part"])] = b
                return self.send(200, {"partNumber": int(q["part"]), "etag": "x"})
            return self.write(key, b"".join(v for _, v in sorted(parts.pop(key).items())))
    return H


def serve(snap, overlay, port):
    os.makedirs(overlay, exist_ok=True)
    return ThreadingHTTPServer(("127.0.0.1", port), handler(os.path.abspath(snap), os.path.abspath(overlay)))


if __name__ == "__main__":
    serve(sys.argv[1], sys.argv[2], int(sys.argv[3])).serve_forever()
