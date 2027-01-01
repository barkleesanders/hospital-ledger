#!/usr/bin/env python3
"""A dead edge leg fails the harvest loudly; an answering one stays within budget.

2026-12-28: the weekly harvest printed "found 0" and exited 0 although not one
/cms-hpt.txt request had reached the proxy. These tests run the real harvester
and expander against a local stand-in proxy. Run by scripts/verify.sh.
"""
import os, pathlib, shutil, sqlite3, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPTS = pathlib.Path(__file__).resolve().parent
NEEDED = ("cms_hpt_harvester.py", "cms_hpt_expand.py", "hl_edge.py", "hl_edge_guard.py")
ENTRY = ("cms_hpt_harvester.py", "cms_hpt_expand.py")


class Proxy(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, mode, preflight_drops=0):
        self.mode, self.preflight_drops = mode, preflight_drops
        self.lock = threading.Lock()
        self.connections = self.requests = 0
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # the client hanging up on an aborted run is expected


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        with self.server.lock:
            self.server.connections += 1

    def log_message(self, *a):
        pass

    def reply(self, status, headers, body=b""):
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("?url="):  # preflight
            with self.server.lock:
                drop = self.server.preflight_drops > 0
                self.server.preflight_drops -= 1
            if drop:
                self.close_connection = True
                return
            return self.reply(400, {"x-hl-proxy-error": "bad_url"})
        with self.server.lock:
            self.server.requests += 1
        if self.server.mode == "silent":
            self.close_connection = True
        elif self.server.mode == "not-the-proxy":
            self.reply(429, {}, b"rate limited")
        else:  # the proxy answers: this hospital host cannot be reached
            self.reply(502, {"x-hl-proxy-error": "connect"}, b'{"error":"connect"}')

    do_HEAD = do_GET


class Leg(unittest.TestCase):
    def run_script(self, script, proxy):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "scripts").mkdir()
            (root / "db").mkdir()
            for name in NEEDED:
                shutil.copy(SCRIPTS / name, root / "scripts" / name)
            db = sqlite3.connect(root / "db" / "hospital_ledger.db")
            db.executescript(
                "CREATE TABLE hospitals(ccn,name,state,hospital_type);"
                "CREATE TABLE mrf_seed(ccn,mrf_url,mrf_page);"
                "CREATE TABLE mrf_probe(ccn,mrf_url,alive);"
                "CREATE TABLE mrf_rediscovered(ccn,source_page,candidate_url,alive);")
            db.executemany("INSERT INTO mrf_seed VALUES (?,?,?)",
                           [(str(i), "", f"https://h{i}.invalid/x") for i in range(200)])
            db.commit()
            db.close()
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("HL_") and not k.lower().endswith("_proxy")}
            env.update(HOME=tmp, HL_PREFLIGHT_WAIT_S="0", HL_FETCH_TOKEN="x",
                       HL_FETCH_PROXY=f"http://127.0.0.1:{proxy.server_port}/api/fetch")
            return subprocess.run([sys.executable, str(root / "scripts" / script)],
                                  env=env, capture_output=True, text=True, timeout=180)

    def check(self, mode, rc, **kw):
        out = []
        for script in ENTRY:
            proxy = Proxy(mode, **kw)
            try:
                r = self.run_script(script, proxy)
            finally:
                proxy.shutdown()
                proxy.server_close()
            self.assertEqual(r.returncode, rc, f"{script}: {r.stderr[-1500:]}")
            out.append((proxy, r))
        return out

    def test_silent_leg_stops_early_and_is_not_a_zero_result(self):
        for proxy, r in self.check("silent", 2):
            self.assertIn("TRANSPORT FAILURE", r.stderr)
            self.assertNotIn("=== complete ===", r.stderr)
            self.assertLess(proxy.requests, 100)  # aborted, not all 200+ domains

    def test_something_else_answering_is_a_dead_leg(self):
        for _proxy, r in self.check("not-the-proxy", 2):
            self.assertIn("TRANSPORT FAILURE", r.stderr)

    def test_unreachable_hospitals_are_answers_and_reuse_connections(self):
        for proxy, r in self.check("answering", 0):
            self.assertNotIn("TRANSPORT FAILURE", r.stderr)
            self.assertIn("edge leg: 0/", r.stderr)
            self.assertGreaterEqual(proxy.requests, 200)
            # 12 in flight plus the preflight: an error answer keeps its connection.
            self.assertLessEqual(proxy.connections, 13)

    def test_preflight_retries_a_dropped_connection(self):
        for _proxy, r in self.check("answering", 0, preflight_drops=1):
            self.assertIn("retrying", r.stderr)
            self.assertIn("edge proxy ok", r.stderr)


if __name__ == "__main__":
    unittest.main()
