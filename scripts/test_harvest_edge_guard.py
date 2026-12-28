#!/usr/bin/env python3
"""The discovery loop fetches hospital domains only through hl_edge.

Sabotage probe: run each entry point with the edge env unset or broken and
assert it refuses before any connection. Static check: every HTTP client they
build takes hl_edge.httpx_kwargs. Run by scripts/verify.sh.
"""
import ast, os, pathlib, subprocess, sys, tempfile, unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
ENTRY_POINTS = ("cms_hpt_harvester.py", "cms_hpt_expand.py",
                "cms_hpt_email_expand.py", "promote_discoveries.py",
                "rediscover_mrf_urls.py")

# Run an entry point with every outbound connection recorded and refused.
PROBE = r"""
import runpy, socket, sys
def refuse(*a, **k):
    print("CONNECTION-ATTEMPTED", a[:2], file=sys.stderr, flush=True)
    raise OSError("sabotage probe: no network")
socket.socket.connect = socket.socket.connect_ex = refuse
socket.getaddrinfo = socket.create_connection = refuse
script = sys.argv[1]
sys.argv = [script]
sys.path.insert(0, script.rsplit("/", 1)[0])
runpy.run_path(script, run_name="__main__")
"""


class Sabotage(unittest.TestCase):
    def run_probe(self, script, extra):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("HL_") and not k.lower().endswith("_proxy")}
            env.update(HOME=home, HL_PREFLIGHT_WAIT_S="0", **extra)
            return subprocess.run(
                [sys.executable, "-c", PROBE, str(SCRIPTS / script)],
                env=env, capture_output=True, text=True, timeout=120)

    def assert_refused(self, extra, connects):
        for script in ENTRY_POINTS:
            with self.subTest(script=script):
                r = self.run_probe(script, extra)
                self.assertEqual(r.returncode, 4, r.stderr[-800:])
                self.assertIn("REFUSED: edge proxy required", r.stderr)
                self.assertNotIn("edge proxy ok", r.stderr)
                self.assertEqual("CONNECTION-ATTEMPTED" in r.stderr, connects)

    def test_unset_env_refuses_without_any_connection(self):
        self.assert_refused({}, connects=False)

    def test_url_without_token_refuses(self):
        self.assert_refused({"HL_FETCH_PROXY": "https://proxy.invalid/api/fetch"},
                            connects=False)

    def test_unreachable_proxy_refuses(self):
        self.assert_refused({"HL_FETCH_PROXY": "https://proxy.invalid/api/fetch",
                             "HL_FETCH_TOKEN": "x"}, connects=True)


class NoProxy(unittest.TestCase):
    """A bracketed IPv6 no_proxy entry must not stop the preflight (2026-12-27:
    "Invalid port: ':1]'" on the harvest host)."""

    ENV = {"HL_FETCH_PROXY": "https://proxy.invalid/api/fetch",
           "HL_FETCH_TOKEN": "x",
           "no_proxy": "localhost,127.0.0.1,[::1],[::1]:80,::1,fd00::/8,host:abc",
           "NO_PROXY": "localhost,[::1]"}

    def test_preflight_reaches_the_proxy_and_still_fails_closed(self):
        for script in ENTRY_POINTS:
            with self.subTest(script=script):
                r = Sabotage.run_probe(self, script, self.ENV)
                self.assertNotIn("Invalid port", r.stderr)
                self.assertIn("CONNECTION-ATTEMPTED", r.stderr)
                self.assertEqual(r.returncode, 4, r.stderr[-800:])

    def test_only_unparsable_entries_are_dropped(self):
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); "
                "import httpx, hl_edge_guard; hl_edge_guard.sanitize_no_proxy(); "
                "httpx.Client(verify=False).close(); print(os.environ['no_proxy'])")
        env = dict(os.environ, no_proxy=" localhost, 127.0.0.1,[::1],"
                   "10.0.0.0/8,.example.com,db:5432,*", NO_PROXY="[::1]")
        r = subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertEqual(r.stdout.strip(),
                         "localhost,127.0.0.1,10.0.0.0/8,.example.com,db:5432,*")


class Static(unittest.TestCase):
    def test_every_client_is_edge_routed(self):
        for script in ENTRY_POINTS:
            tree = ast.parse((SCRIPTS / script).read_text())
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
            names = [ast.unparse(c.func) for c in calls]
            self.assertIn("hl_edge_guard.require", names, script)
            self.assertNotIn("urllib.request.urlopen", names, script)
            for c in calls:
                if ast.unparse(c.func) in ("httpx.Client", "httpx.AsyncClient"):
                    self.assertTrue(
                        any(k.arg is None and ast.unparse(k.value).startswith(
                            "hl_edge.httpx_kwargs(") for k in c.keywords),
                        f"{script}:{c.lineno} client without hl_edge.httpx_kwargs")


if __name__ == "__main__":
    unittest.main()
