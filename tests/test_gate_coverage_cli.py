"""The process exit code of check_gate_coverage.py is what verify.sh reads: pin it, not just main()."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_gate_coverage.py"


class Cli(unittest.TestCase):
    def test_tree_without_verify_sh_exits_non_zero(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "scripts").mkdir()
            copy = Path(d) / "scripts" / SCRIPT.name
            shutil.copy(SCRIPT, copy)
            r = subprocess.run([sys.executable, str(copy)], cwd=d, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
