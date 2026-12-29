#!/usr/bin/env python3
"""fetch.py's Mini leg: a host that answers only a browser-header request is still read (assets.northside.com, 2026-12-29)."""
import json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))


class MiniLeg(unittest.TestCase):
    def test_browser_headers_are_tried_on_the_mini(self):
        with tempfile.TemporaryDirectory() as t:
            # this host is refused every time; the fake Mini answers only the HTTP/1.1 browser-header method
            for name, body in (("curl", "exit 22\n"),
                               ("ssh", 'case "$*" in *--http1.1*) echo \'{"hospital_name":"x"}\';; *) exit 22;; esac\n')):
                with open(os.path.join(t, name), "w") as f: f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(t, name), 0o755)
            run = os.path.join(t, "run"); os.makedirs(run)
            with open(os.path.join(run, "jobs.json"), "w") as f:
                json.dump([{"ccn": "110008", "url": "https://assets.example.org/a.json"}], f)
            r = subprocess.run([sys.executable, os.path.join(HERE, "fetch.py"), run], capture_output=True, text=True,
                               env={**os.environ, "PATH": t + os.pathsep + os.environ["PATH"], "HL_DISK_RESERVE_BYTES": "1"}, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.splitlines()[-1])["ok"], 1, r.stdout)

    def test_a_source_that_does_not_fit_is_deferred_not_skipped(self):
        with tempfile.TemporaryDirectory() as run:
            with open(os.path.join(run, "jobs.json"), "w") as f:
                json.dump([{"ccn": "110008", "url": "https://assets.example.org/a.json"}], f)
            r = subprocess.run([sys.executable, os.path.join(HERE, "fetch.py"), run], capture_output=True, text=True,
                               env={**os.environ, "HL_DISK_RESERVE_BYTES": str(10**18)}, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.splitlines()[-1])
            self.assertEqual((out["ok"], out["failed"], list(out["deferred"])), (0, {}, ["110008"]), out)


if __name__ == "__main__":
    unittest.main()
