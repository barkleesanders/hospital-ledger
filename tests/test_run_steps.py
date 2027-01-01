"""scripts/run_steps.py and scripts/verify_steps.sh: every queued check runs, and no failure is lost."""
import concurrent.futures
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("run_steps", REPO / "scripts" / "run_steps.py")
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)


class RunSteps(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)

    def run_queue(self, body, **env):
        script = f'set -euo pipefail\nVERIFY_PYTHON={sys.executable}\nsource scripts/verify_steps.sh\n{body}\necho reached-the-end\n'
        return subprocess.run(["bash", "-c", script], cwd=REPO, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "VERIFY_JOBS": "2", "VERIFY_RECORD": "", "T": str(self.dir), **env})

    def test_all_steps_run_and_pass(self):
        r = self.run_queue('for i in 1 2 3 4 5; do step touch "$T/$i with space"; done\nrun_steps')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(list(self.dir.iterdir())), 5)
        self.assertIn("gate steps: 5 of 5 passed", r.stdout)
        self.assertIn("reached-the-end", r.stdout)

    def test_one_failure_fails_the_gate_and_the_rest_still_run(self):
        r = self.run_queue('step bash -c "echo planted; exit 3"\nstep touch "$T/a"\nstep touch "$T/b"\nrun_steps')
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("reached-the-end", r.stdout)
        self.assertIn("planted", r.stdout)
        self.assertIn("(exit 3)", r.stderr)
        self.assertEqual(len(list(self.dir.iterdir())), 2)

    def test_empty_queue_and_a_step_queued_twice_fail(self):
        self.assertEqual(self.run_queue("run_steps").returncode, 1)
        self.assertIn("queued twice", self.run_queue("step true\nstep true\nrun_steps").stderr)

    def test_a_step_that_hangs_is_stopped_with_its_children(self):
        r = self.run_queue("step bash -c 'sleep 50 & echo $! > \"$T/child\"; wait'\nrun_steps", VERIFY_STEP_TIMEOUT_S="0.5")
        self.assertEqual(r.returncode, 1)
        self.assertIn("(exit 124)", r.stderr)
        self.assertGone(int((self.dir / "child").read_text()))

    def assertGone(self, pid):
        for _ in range(100):
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
            if not stat or stat.startswith("Z"):
                return
            time.sleep(0.05)
        self.fail(f"process {pid} is still running")

    def test_a_signal_to_the_gate_stops_the_running_checks(self):
        script = ("set -euo pipefail\nsource scripts/verify_steps.sh\n"
                  "step bash -c 'echo $$ > \"$T/child.new\"; mv \"$T/child.new\" \"$T/child\"; sleep 50'\nrun_steps")
        p = subprocess.Popen(["bash", "-c", script], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env={**os.environ, "VERIFY_PYTHON": sys.executable, "VERIFY_RECORD": "", "T": str(self.dir)})
        for _ in range(200):
            if (self.dir / "child").exists():
                break
            time.sleep(0.05)
        p.terminate()
        self.assertNotEqual(p.wait(timeout=20), 0)
        self.assertGone(int((self.dir / "child").read_text()))

    def test_ctrl_c_reaches_everyone_at_once_and_never_hangs(self):
        # A terminal signals verify.sh and run_steps.py together. That hung about one try in five, so try 40 times.
        script = ("set -euo pipefail\nsource scripts/verify_steps.sh\n"
                  "for i in 1 2; do step bash -c \"echo > '$T/$N.$i'; sleep 50 # $i\"; done\nrun_steps")

        def once(n):
            p = subprocess.Popen(["bash", "-c", script], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                                 env={**os.environ, "VERIFY_PYTHON": sys.executable, "VERIFY_RECORD": "", "VERIFY_JOBS": "2", "T": str(self.dir), "N": str(n)})
            try:
                until = time.monotonic() + 30
                while len(list(self.dir.glob(f"{n}.*"))) < 2 and time.monotonic() < until:
                    time.sleep(0.02)
                os.killpg(p.pid, signal.SIGINT)
                return p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                return "hung"
            finally:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(once, range(40)))
        self.assertEqual(codes.count("hung"), 0, codes)
        self.assertNotIn(0, codes)

    def test_the_stale_bundle_check_runs_before_the_build_that_rewrites_the_bundle(self):
        lines = (REPO / "scripts" / "verify.sh").read_text().splitlines()
        self.assertLess(lines.index("npm run test:faq"), lines.index("run_steps"))
        self.assertIn("step npm run build", lines)

    def test_slowest_first_and_unknown_before_all(self):
        times = {"python a.py": 1, "npm run build": 9}
        self.assertEqual(rs.order(["/venv/bin/python a.py", "npm run build", "new"], times),
                         ["new", "npm run build", "/venv/bin/python a.py"])

    def test_container_limit_wins_over_the_visible_processors(self):
        f = self.dir / "cpu.max"
        f.write_text("100000 100000\n")
        self.assertEqual(rs.processors(f), 1)
        f.write_text("max 100000\n")
        self.assertGreaterEqual(rs.processors(f), 1)

    def test_recorded_times_name_steps_the_gate_still_has(self):
        gate = (REPO / "scripts" / "verify.sh").read_text().replace("\\\n  ", "")
        have = {rs.name(line[5:].replace('"$VERIFY_PYTHON"', "python")) for line in gate.splitlines() if line.startswith("step ")}
        self.assertEqual(set(json.loads(rs.TIMES.read_text())) - have, set())


if __name__ == "__main__":
    unittest.main()
