"""scripts/run_steps.py and scripts/verify_steps.sh: every queued check runs, and no failure is lost."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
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
        r = self.run_queue("step bash -c 'sleep 50 & wait'\nrun_steps", VERIFY_STEP_TIMEOUT_S="0.3")
        self.assertEqual(r.returncode, 1)
        self.assertIn("(exit 124)", r.stderr)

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
