"""ops/probe/daytona_reparse.py: a failed sandbox shard must exit 1, not NameError.

main() ends with sys.exit(1) when any shard reports an "error"; the caller then
retries what has no result, once, on Daytona. That line once ran without `sys` imported, so a
failed shard raised NameError instead of the exit code the caller checks.

These tests stub one() and subprocess.run, so no Daytona sandbox is created and
nothing touches the network. Written as unittest.TestCase so both bare `pytest`
and the `unittest discover -s tests` line in scripts/verify.sh run them.
"""
import importlib.util
import json
import os
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "ops", "probe", "daytona_reparse.py")


def _load():
    spec = importlib.util.spec_from_file_location("daytona_reparse_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _no_subprocess(*a, **k):
    raise AssertionError("daytona_reparse tried to run a subprocess (sandbox) in a test")


class DaytonaReparseExit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.mod = _load()

        here = os.path.join(self.tmp, "here")
        os.mkdir(here)
        for n in ("reparse.py", "mini_consume.py", "normhash.py", "preslim.py", "source_check.py", "reviewed_dates.json", *self.mod.SLIM):
            with open(os.path.join(here, n), "w") as f:
                f.write("# stub\n")
        lib = os.path.join(self.tmp, "lib")
        os.mkdir(lib)
        with open(os.path.join(lib, "hl-ingest.x86_64"), "w") as f:
            f.write("stub\n")
        aliases = os.path.join(self.tmp, "header_aliases.json")
        with open(aliases, "w") as f:
            f.write("{}\n")
        self.run_dir = os.path.join(self.tmp, "run")
        os.mkdir(self.run_dir)
        with open(os.path.join(self.run_dir, "jobs.json"), "w") as f:
            json.dump([{"ccn": "010001", "total": 10}], f)

        for p in (
            mock.patch.object(self.mod, "HERE", here),
            mock.patch.object(self.mod, "LIB", lib),
            mock.patch.object(self.mod.subprocess, "run", _no_subprocess),
            mock.patch.object(sys, "argv", ["daytona_reparse.py", self.run_dir,
                                            "--sandboxes", "1", "--aliases", aliases]),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def _stub_one(self, result):
        def fake_one(i, jobs, run_dir, app, validate, srcdir, mem):
            self.calls.append(i)
            return dict({"sandbox": i, "jobs": len(jobs)}, **result)
        p = mock.patch.object(self.mod, "one", fake_one)
        p.start()
        self.addCleanup(p.stop)

    def _report(self):
        with open(os.path.join(self.run_dir, "daytona.json")) as f:
            return json.load(f)

    def test_failed_shard_exits_1(self):
        self._stub_one({"error": "dt create rc=1: boom"})
        with mock.patch("sys.stdout"), self.assertRaises(SystemExit) as cm:
            self.mod.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(self.calls, [0])
        self.assertEqual(self._report()["sandboxes"][0]["error"], "dt create rc=1: boom")

    def test_the_sandbox_gets_the_reviewed_dates(self):
        seen = []
        def one(i, jobs, run_dir, app, *a):
            with tarfile.open(app) as tf:
                seen.append(tf.getnames())
            return {}
        with mock.patch.object(self.mod, "one", one), mock.patch("sys.stdout"):
            self.mod.main()
        self.assertIn("reviewed_dates.json", seen[0])        # beside reparse.py, which names it to the parser
        self.assertIn("reparse.py", seen[0])
        os.remove(os.path.join(self.mod.HERE, "reviewed_dates.json"))
        with self.assertRaises(FileNotFoundError):           # never a build that leaves the list out unseen
            self.mod.main()

    def test_clean_run_returns_normally(self):
        self._stub_one({"run_s": 1.0})
        with mock.patch("sys.stdout"):
            self.assertIsNone(self.mod.main())
        self.assertEqual(self.calls, [0])
        self.assertNotIn("error", self._report()["sandboxes"][0])


if __name__ == "__main__":
    unittest.main()
