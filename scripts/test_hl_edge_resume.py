#!/usr/bin/env python3
"""The VM packet resumes after a kill, and survives a refused environment proxy.

Runs ops/hl-edge/vm-run.sh against a fake tree (stand-in step scripts, a real
sqlite file, a stand-in Mini), and hl_edge.preflight against local proxies.
No network beyond loopback. Run by scripts/verify.sh.
"""
import http.server, json, os, pathlib, shutil, signal, sqlite3, subprocess, sys
import tempfile, threading, time, unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
OPS = SCRIPTS.parent / "ops" / "hl-edge"
PACKET = ("cms_hpt_harvester.py", "cms_hpt_expand.py", "cms_hpt_email_expand.py",
          "promote_discoveries.py", "rediscover_mrf_urls.py", "hl_edge_guard.py",
          "hl_edge.py")

# Every stand-in step records its call; a file named hang.<step> makes it sleep,
# fail.<step> holds the exit code to return once.
STEP = r'''
import os, sqlite3, sys, time
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
name = os.path.basename(sys.argv[0])
def flag(kind): return os.path.join(root, kind + "." + name)
def hang():
    with open(flag("pid"), "w") as f: f.write(str(os.getpid()))
    os.replace(flag("pid"), flag("hanging"))
    time.sleep(600)
with open(os.path.join(root, "calls"), "a") as f:
    f.write(" ".join([name, *sys.argv[1:]]) + "\n")
if os.path.exists(flag("fail")):
    rc = int(open(flag("fail")).read()); os.remove(flag("fail")); sys.exit(rc)
if name == "promote_discoveries.py":
    if os.path.exists(flag("silent")):
        sys.exit(3)
    db = sqlite3.connect(os.path.join(root, "db", "hospital_ledger.db"))
    limit = int(sys.argv[sys.argv.index("--limit") + 1])
    have = db.execute("SELECT COUNT(*) FROM mrf_seed").fetchone()[0]
    for i in range(limit):
        db.execute("INSERT INTO mrf_seed VALUES (?, 'u')", (f"c{have + i}",))
        db.commit()
        if i == 119 and os.path.exists(flag("partial")):
            os.remove(flag("partial")); sys.exit(3)
        if i == 119 and os.path.exists(flag("hang")):
            hang()
if os.path.exists(flag("hang")):
    hang()
'''


def own_processes_only(tree):
    """A PATH whose pgrep sees only the processes of this test's own tree. vm-run.sh asks the whole
    machine, which is right for a real run and wrong beside another test that runs the same stand-ins."""
    bin_ = tree / "bin"
    bin_.mkdir()
    (bin_ / "pgrep").write_text(f"""#!/bin/sh
rc=1
for p in $({shutil.which("pgrep")} "$@"); do
  case "$(readlink /proc/$p/cwd)" in {tree.resolve()}/*) echo $p; rc=0 ;; esac
done
exit $rc
""")
    (bin_ / "pgrep").chmod(0o755)
    return f"{bin_}:{os.environ['PATH']}"


class FakeTree(unittest.TestCase):
    def setUp(self):
        t = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        self.root, self.pkg, self.state = t / "root", t / "pkg", t / "state"
        self.hid = t / "hid"
        for d in (self.root / "scripts", self.root / "db", self.hid,
                  self.pkg / "scripts", self.pkg / "ops" / "hl-edge"):
            d.mkdir(parents=True)
        shutil.copy(OPS / "vm-run.sh", self.pkg / "ops" / "hl-edge")
        for name in (*PACKET, "grant_verified_hosts.py"):
            for d in (self.pkg / "scripts", self.root / "scripts"):
                (d / name).write_text(STEP)
        db = sqlite3.connect(self.root / "db" / "hospital_ledger.db")
        db.execute("CREATE TABLE mrf_seed (ccn TEXT, mrf_url TEXT)")
        db.commit()
        db.close()
        mini = t / "mini"
        mini.write_text("#!/bin/sh\ncat >/dev/null\n")
        mini.chmod(0o755)
        self.env = dict(os.environ, HOME=str(t), HL_ROOT=str(self.root), PATH=own_processes_only(t),
                        HL_GOAL_HIDDEN=str(self.hid), HL_MINI_SSH=str(mini),
                        HL_STATE_DIR=str(self.state), HL_STEP_RETRY_WAIT_S="0")

    def start(self):
        return subprocess.Popen(["bash", str(self.pkg / "ops" / "hl-edge" / "vm-run.sh")],
                                env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                start_new_session=True)

    def run_to_end(self):
        p = self.start()
        out = p.communicate(timeout=120)[0]
        return p.returncode, out

    def kill_during(self, script):
        """SIGKILL the whole run while `script` hangs, as a reboot would."""
        hang = self.root / f"hang.{script}"
        hang.touch()
        p = self.start()
        for _ in range(600):
            if (self.root / f"hanging.{script}").exists():
                break
            time.sleep(0.1)
        else:
            os.killpg(p.pid, signal.SIGKILL)
            self.fail(f"{script} never started: {p.communicate()[0]}")
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        hang.unlink()

    def calls(self, script):
        return [l for l in (self.root / "calls").read_text().splitlines()
                if l.split()[0] == script]



class Resume(FakeTree):
    def test_kill_mid_expand_resumes_without_repeating_harvest(self):
        self.kill_during("cms_hpt_expand.py")
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertIn("skip harvest (finished", out)
        self.assertIn("RESULT: COMPLETE", out)
        self.assertEqual(len(self.calls("cms_hpt_harvester.py")), 1)
        self.assertEqual(len(self.calls("cms_hpt_expand.py")), 2)

    def test_kill_mid_promote_keeps_the_limit(self):
        self.kill_during("promote_discoveries.py")
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.calls("promote_discoveries.py"),
                         ["promote_discoveries.py --limit 300",
                          "promote_discoveries.py --limit 180"])
        self.assertIn("promoted: 300 ", out)

    def test_partly_answered_promotion_keeps_its_rows_and_goes_on(self):
        (self.root / "partial.promote_discoveries.py").touch()
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.calls("promote_discoveries.py")), 1)
        self.assertIn("promoted: 120 ", out)

    def test_resume_with_only_silent_candidates_still_grants(self):
        self.kill_during("promote_discoveries.py")
        (self.root / "silent.promote_discoveries.py").touch()
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertIn("RESULT: COMPLETE", out)

    def test_old_start_recent_completion_is_not_repeated(self):
        self.assertEqual(self.run_to_end()[0], 0)
        (self.state / "run" / "started").write_text("1")
        rc, out = self.run_to_end()
        self.assertIn("already completed", out)
        self.assertEqual(len(self.calls("promote_discoveries.py")), 1)

    def test_empty_started_file_does_not_wedge_the_run(self):
        run = self.state / "run"
        run.mkdir(parents=True)
        (run / "started").write_text("")
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)

    def test_refused_preflight_is_retried(self):
        (self.root / "fail.cms_hpt_expand.py").write_text("4")
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.calls("cms_hpt_expand.py")), 2)

    def test_other_failure_stops_and_a_new_run_resumes(self):
        (self.root / "fail.grant_verified_hosts.py").write_text("1")
        rc, out = self.run_to_end()
        self.assertEqual(rc, 1, out)
        self.assertIn("RESULT: STOPPED at grant rc=1", out)
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.calls("promote_discoveries.py")), 1)

    def test_completed_run_is_reported_not_repeated(self):
        self.assertEqual(self.run_to_end()[0], 0)
        rc, out = self.run_to_end()
        self.assertEqual(rc, 0, out)
        self.assertIn("already completed", out)
        self.assertEqual(len(self.calls("promote_discoveries.py")), 1)
        self.env["HL_NEW_RUN"] = "1"
        self.assertEqual(self.run_to_end()[0], 0)
        self.assertEqual(len(self.calls("promote_discoveries.py")), 2)

    def test_second_concurrent_run_is_refused(self):
        hang = self.root / "hang.cms_hpt_harvester.py"
        hang.touch()
        p = self.start()
        try:
            for _ in range(600):
                if (self.root / "hanging.cms_hpt_harvester.py").exists():
                    break
                time.sleep(0.1)
            rc, out = self.run_to_end()
            self.assertEqual(rc, 75, out)
        finally:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs Linux /proc")
    def test_a_step_left_running_without_the_lock_stops_a_new_run(self):
        left = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(600)",
                                 "scripts/cms_hpt_expand.py"], cwd=self.root, stdout=subprocess.PIPE)
        try:
            left.stdout.readline()
            rc, out = self.run_to_end()
            self.assertEqual(rc, 1, out)
            self.assertIn("is already running; nothing changed", out)
        finally:
            left.kill()
            left.communicate()
        self.assertEqual(self.run_to_end()[0], 0)


def serve(status, headers, seen):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.command)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("content-length", "0")
            self.end_headers()

        do_CONNECT = do_GET

        def log_message(self, *a):
            pass

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return s


class EgressFallback(unittest.TestCase):
    def preflight(self, scheme, ambient, fallback):
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env.update(HTTPS_PROXY=ambient, HTTP_PROXY=ambient, HL_FETCH_TOKEN="x",
                   HL_FETCH_PROXY=f"{scheme}://proxy.invalid/api/fetch",
                   HL_EDGE_EGRESS_FALLBACK=fallback)
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import hl_edge\n"
                "print(hl_edge.preflight(timeout=10)); print(os.environ['HTTPS_PROXY'])")
        return subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], env=env,
                              capture_output=True, text=True, timeout=60)

    def proxy(self, status, headers):
        seen = []
        s = serve(status, headers, seen)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return f"http://127.0.0.1:{s.server_port}", seen

    def test_dead_ambient_leg_falls_back_and_latches(self):
        good, seen = self.proxy(400, {"x-hl-proxy-error": "bad_url"})
        r = self.preflight("http", "http://127.0.0.1:9", good)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("edge proxy ok", r.stdout)
        self.assertIn("egress fallback", r.stdout)
        self.assertEqual(r.stdout.split()[-1], good)

    def test_407_tries_the_fallback_and_keeps_the_first_error(self):
        refused, _ = self.proxy(407, {})
        other, seen = self.proxy(502, {})
        r = self.preflight("https", refused, other)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(seen, ["CONNECT"])
        self.assertIn("407", r.stderr.strip().splitlines()[-1])

    def test_working_ambient_leg_never_touches_the_fallback(self):
        good, _ = self.proxy(400, {"x-hl-proxy-error": "bad_url"})
        other, seen = self.proxy(502, {})
        r = self.preflight("http", good, other)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(seen, [])


class Install(unittest.TestCase):
    def test_slow_census_does_not_roll_back_a_good_install(self):
        t = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        root, pkg, bin_ = t / "root", t / "pkg", t / "bin"
        for d in (root / "scripts", pkg / "scripts", pkg / "ops" / "hl-edge", bin_):
            d.mkdir(parents=True)
        for f in ("install.sh", "probe.py"):
            shutil.copy(OPS / f, pkg / "ops" / "hl-edge")
        for name in PACKET:
            (root / "scripts" / name).write_text("old\n")
            (pkg / "scripts" / name).write_text("raise SystemExit(4)\n")
        (pkg / "scripts" / "hl_edge_guard.py").write_text(
            "def require(env):\n    print('edge proxy ok: stand-in')\n")
        (t / "env").write_text("")
        (bin_ / "find").write_text("#!/bin/sh\nsleep 30\n")
        (bin_ / "find").chmod(0o755)
        env = dict(os.environ, HOME=str(t), HL_ROOT=str(root), HL_ENV=str(t / "env"),
                   HL_CENSUS_TIMEOUT_S="0.2", PATH=f"{bin_}:{os.environ['PATH']}")
        r = subprocess.run(["bash", str(pkg / "ops" / "hl-edge" / "install.sh")],
                           env=env, capture_output=True, text=True, timeout=25)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("RESULT: INSTALLED", r.stdout)
        self.assertIn("list is partial", r.stdout)
        self.assertEqual((root / "scripts" / "hl_edge.py").read_text(),
                         "raise SystemExit(4)\n")


class Staging(unittest.TestCase):
    """promote_discoveries.py stages hosts before it commits their hospitals."""

    def test_kill_after_first_commit_leaves_hosts_staged(self):
        t = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        db = sqlite3.connect(t / "db")
        db.execute("CREATE TABLE mrf_rediscovered (ccn, candidate_url, head_status, alive, score)")
        db.execute("CREATE TABLE mrf_seed (ccn, mrf_url, mrf_url_status, file_format,"
                   " entry_date, last_updated_date)")
        db.executemany("INSERT INTO mrf_rediscovered VALUES (?,?,200,1,1)",
                       [(f"c{i}", f"https://h{i}.invalid/a.csv") for i in range(25)])
        db.commit()
        db.close()
        code = """
import os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import promote_discoveries as p
class Db(sqlite3.Connection):
    def commit(self):
        super().commit()
        os._exit(9)
real = sqlite3.connect
p.sqlite3.connect = lambda *a, **k: real(*a, factory=Db, **k)
p.DB, p.GRANT_REQUESTS = sys.argv[2], sys.argv[3]
p.hl_edge_guard.require = lambda *a: None
p.head_verify = lambda url: (True, 200, "")
sys.argv = ["promote"]
p.main()
"""
        r = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(t / "db"),
                            str(t / "staged.json")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 9, r.stderr)
        seeded = {row[0] for row in sqlite3.connect(t / "db").execute("SELECT mrf_url FROM mrf_seed")}
        self.assertEqual(len(seeded), 10)
        staged = json.loads((t / "staged.json").read_text())
        self.assertEqual(set(staged), {u.split("/")[2] for u in seeded})


    def test_a_host_keeps_every_hospital_across_batches(self):
        t = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        db = sqlite3.connect(t / "db")
        db.execute("CREATE TABLE mrf_rediscovered (ccn, candidate_url, head_status, alive, score)")
        db.execute("CREATE TABLE mrf_seed (ccn, mrf_url, mrf_url_status, file_format,"
                   " entry_date, last_updated_date)")
        db.executemany("INSERT INTO mrf_rediscovered VALUES (?,?,200,1,1)",
                       [(f"c{i}", f"https://one.invalid/{i}.csv") for i in range(25)])
        db.commit()
        db.close()
        code = """
import sys
sys.path.insert(0, sys.argv[1])
import promote_discoveries as p
p.DB, p.GRANT_REQUESTS = sys.argv[2], sys.argv[3]
p.hl_edge_guard.require = lambda *a: None
p.head_verify = lambda url: (True, 200, "")
sys.argv = ["promote"]
sys.exit(p.main())
"""
        r = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(t / "db"),
                            str(t / "staged.json")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        staged = json.loads((t / "staged.json").read_text())
        self.assertEqual(len(staged["one.invalid"]["ccns"]), 25)


class Command(FakeTree):
    """vm-command.sh: a killed caller does not stop the run; a rerun follows it."""

    def command(self):
        sums = subprocess.run(
            "find . -type f ! -name SHA256SUMS | sort | xargs sha256sum > SHA256SUMS"
            " && sha256sum SHA256SUMS", shell=True, cwd=self.pkg,
            capture_output=True, text=True, check=True).stdout.split()[0]
        mini = pathlib.Path(self.env["HL_MINI_SSH"])
        mini.write_text('#!/bin/sh\ncase "$1" in tar*) exec tar -C '
                        f'{self.pkg.parent} -cf - pkg ;; *) cat >/dev/null ;; esac\n')
        self.env["HL_PKG_SUMS"] = sums
        return subprocess.Popen(["bash", str(OPS / "vm-command.sh")], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)

    def test_killed_caller_leaves_the_run_going_and_rerun_follows(self):
        hang = self.root / "hang.cms_hpt_expand.py"
        hang.touch()
        first = self.command()
        for _ in range(600):
            if (self.root / "hanging.cms_hpt_expand.py").exists():
                break
            time.sleep(0.1)
        os.killpg(first.pid, signal.SIGKILL)
        first.communicate()
        second = self.command()
        self.addCleanup(second.stdout.close)
        seen = []
        for line in second.stdout:      # until the rerun says that it follows the first run
            seen.append(line)
            if "already in progress" in line:
                break
        # Release the stand-in step: end its sleep the way a slow step would end.
        hang.unlink()
        os.kill(int((self.root / "hanging.cms_hpt_expand.py").read_text()), signal.SIGTERM)
        out = "".join(seen) + second.stdout.read()
        second.wait(timeout=120)
        self.assertIn("already in progress", out)
        self.assertIn("RESULT: STOPPED at harvest-expand", out)
        third = self.command()
        out = third.communicate(timeout=120)[0]
        self.assertEqual(third.returncode, 0, out)
        self.assertEqual(len(self.calls("cms_hpt_harvester.py")), 1)


if __name__ == "__main__":
    unittest.main()
