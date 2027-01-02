#!/usr/bin/env python3
"""fetch.py's Mini leg: a host that answers only a browser-header request is still read (assets.northside.com, 2026-12-29)."""
import json, os, re, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
# fetch.py as a command, with the 3 s wait between two tries recorded in RUN/waits instead of slept.
FETCH = """
import os, runpy, sys, time
real, waits = time.sleep, os.path.join(sys.argv[2], "waits")
def sleep(s):
    if s < 1: return real(s)
    with open(waits, "a") as f: f.write(f"{s}\\n")
time.sleep = sleep
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def fetch(run, **env):
    """Every setting hl_disk reads points into this test's own folder: what this computer stores or claims decides nothing."""
    disk = os.path.join(run, "disk")
    own = {"HL_DISK_ROOTS": os.path.join(disk, "hl"), "HL_RUNS_DIR": os.path.join(disk, "hl", "runs"),
           "HL_DISK_BOOK": os.path.join(disk, "claims.json"), "HL_DISK_CAP_BYTES": str(8 * 1024 ** 3), "HL_DISK_WAIT_S": "0"}
    r = subprocess.run([sys.executable, "-c", FETCH, os.path.join(HERE, "fetch.py"), run], capture_output=True, text=True,
                       env={**os.environ, **own, **env}, timeout=120)
    path = os.path.join(run, "waits")
    return r, open(path).read().split() if os.path.exists(path) else []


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
            r, waits = fetch(run, PATH=t + os.pathsep + os.environ["PATH"], HL_DISK_RESERVE_BYTES="1")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.splitlines()[-1])["ok"], 1, r.stdout)
            self.assertEqual(waits, ["3"] * 3, "a refused host gets a pause before each next try")

    def test_a_source_that_does_not_fit_is_deferred_not_skipped(self):
        with tempfile.TemporaryDirectory() as run:
            with open(os.path.join(run, "jobs.json"), "w") as f:
                json.dump([{"ccn": "110008", "url": "https://assets.example.org/a.json"}], f)
            r, _ = fetch(run, HL_DISK_RESERVE_BYTES=str(10**18))
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.splitlines()[-1])
            self.assertEqual((out["ok"], out["failed"], list(out["deferred"])), (0, {}, ["110008"]), out)

    def test_a_page_stopped_on_the_mini_says_how_much_it_saw(self):
        """Without the number a page of unknown size that only the Mini can read is downloaded for ever."""
        with tempfile.TemporaryDirectory() as t:
            for name, body in (("curl", "exit 22\n"), ("ssh", "echo 12345; exit 63\n")):
                with open(os.path.join(t, name), "w") as f: f.write("#!/bin/sh\n" + body)
                os.chmod(os.path.join(t, name), 0o755)
            run = os.path.join(t, "run"); os.makedirs(run)
            with open(os.path.join(run, "jobs.json"), "w") as f:
                json.dump([{"ccn": "110008", "url": "https://assets.example.org/a.json"}], f)
            r, _ = fetch(run, PATH=t + os.pathsep + os.environ["PATH"], HL_DISK_RESERVE_BYTES="1")
            said = json.loads(r.stdout.splitlines()[-1])["deferred"]["110008"]
            self.assertGreater(int(re.search(r"it has over (\d+) bytes", said).group(1)), 0, said)

    def test_a_prefetched_file_without_room_says_its_size(self):
        with tempfile.TemporaryDirectory() as t:
            run, body = os.path.join(t, "run"), "x" * 77; os.makedirs(run)
            with open(os.path.join(t, "110008"), "w") as f: f.write(body)
            with open(os.path.join(t, "manifest.json"), "w") as f: json.dump({"110008": {"url": "https://h/a", "bytes": 77}}, f)
            with open(os.path.join(run, "jobs.json"), "w") as f: json.dump([{"ccn": "110008", "url": "https://h/a"}], f)
            r, _ = fetch(run, HL_DISK_RESERVE_BYTES=str(10**18), HL_PREFETCHED=t)
            self.assertIn("it has over 77 bytes", json.loads(r.stdout.splitlines()[-1])["deferred"]["110008"])

    def test_a_prefetched_file_is_used_only_when_url_and_size_match(self):
        body = '{"hospital_name":"x"}'
        for url, size, ok in (("https://h.example.org/a.json", len(body), 1),
                              ("https://h.example.org/b.json", len(body), 0),
                              ("https://h.example.org/a.json", len(body) + 1, 0)):
            with tempfile.TemporaryDirectory() as t:
                for name in ("curl", "ssh"):
                    with open(os.path.join(t, name), "w") as f: f.write("#!/bin/sh\nexit 22\n")
                    os.chmod(os.path.join(t, name), 0o755)
                run = os.path.join(t, "run"); os.makedirs(run)
                with open(os.path.join(t, "110008"), "w") as f: f.write(body)
                with open(os.path.join(t, "manifest.json"), "w") as f:
                    json.dump({"110008": {"url": "https://h.example.org/a.json", "bytes": size}}, f)
                with open(os.path.join(run, "jobs.json"), "w") as f:
                    json.dump([{"ccn": "110008", "url": url}], f)
                r, _ = fetch(run, PATH=t + os.pathsep + os.environ["PATH"], HL_DISK_RESERVE_BYTES="1", HL_PREFETCHED=t)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout.splitlines()[-1])["ok"], ok, r.stdout)


if __name__ == "__main__":
    unittest.main()
