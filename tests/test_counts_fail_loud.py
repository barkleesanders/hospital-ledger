"""Deterministic failures in the counts runner stop loudly (2026-12-27 incident).

A stale bundle re-extract put an October probe_mrf_urls.py / r2_put.py under
the current runner. The probe rejected --run-id/--method, phase 2 passed on an
empty ledger, and the rejected --guard-check was retried as "transient".
No network, no R2: the runner's own functions run against fixture scripts.
"""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'pipeline/hl_counts_refresh.sh').read_text()

# The October probe's parser: no --run-id, no --method.
OLD_PROBE = '''import argparse
p = argparse.ArgumentParser()
p.add_argument('--all', action='store_true'); p.add_argument('--concurrency', type=int)
p.parse_args()
'''
# A probe that seeds and answers its ledger, as the current one does.
NEW_PROBE = '''import argparse, os, sqlite3
p = argparse.ArgumentParser()
p.add_argument('--all', action='store_true'); p.add_argument('--concurrency', type=int)
p.add_argument('--run-id'); p.add_argument('--method')
a = p.parse_args()
c = sqlite3.connect(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'db', 'hospital_ledger.db'))
c.execute("CREATE TABLE IF NOT EXISTS mrf_probe_run (run_id TEXT, ccn TEXT, state TEXT)")
c.execute("INSERT INTO mrf_probe_run VALUES (?, '010001', 'answered')", (a.run_id,))
c.commit()
'''
# r2_put stand-in: logs every call, --guard-check exits with $FAKE_GUARD_RC.
FAKE_PUT = '''import os, sys
open(os.environ['CALLS'], 'a').write(' '.join(sys.argv[1:3]) + '\\n')
sys.exit(int(os.environ['FAKE_GUARD_RC']) if sys.argv[1] == '--guard-check' else 0)
'''


def section(start, end):
    return start + SOURCE.split(start, 1)[1].split(end, 1)[0]


class FailLoud(unittest.TestCase):
    def run_bash(self, body, files, **extra):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for d in ('scripts', 'db', '.venv/bin', 'out'):
                (root / d).mkdir(parents=True)
            os.symlink(sys.executable, root / '.venv/bin/python')
            sqlite3.connect(root / 'db/hospital_ledger.db').close()
            for name, text in files.items():
                (root / 'scripts' / name).write_text(text)
            env = dict(os.environ, ROOT=str(root), VENV_PY=sys.executable, OUT=str(root / 'out'),
                       RUN_ID='counts-test', CONCURRENCY='2', HL_FETCH_PROXY='http://127.0.0.1:9',
                       CALLS=str(root / 'calls'), **extra)
            result = subprocess.run(['bash', '-c', body], env=env, capture_output=True, text=True)
            calls = (root / 'calls').read_text().splitlines() if (root / 'calls').exists() else []
            return result, calls

    # ---- phase 1.5
    def contract(self, files):
        body = section('phase15_contract() {', '\n# ---------------------------------------------------------------- phase 2')
        return self.run_bash(body + '\nphase15_contract\n', files)[0]

    def test_contract_stops_on_october_scripts(self):
        result = self.contract({'probe_mrf_urls.py': OLD_PROBE, 'r2_put.py': FAKE_PUT, 'hl_r2_guard.py': ''})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('does not accept --run-id', result.stdout)

    def test_contract_passes_on_this_repo_scripts(self):
        files = {n: (ROOT / 'scripts' / n).read_text()
                 for n in ('probe_mrf_urls.py', 'r2_put.py', 'hl_r2_guard.py')}
        result = self.contract(files)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_contract_is_wired_as_a_stop_class_code(self):
        self.assertIn('phase15_contract  || return 31', SOURCE)
        transient = SOURCE.split('is_transient() {', 1)[1].split('}', 1)[0]
        for code in ('30', '31', '32'):
            self.assertNotIn(code, transient)

    # ---- phase 2
    def phase2(self, probe):
        body = ('PROBE_ANSWERED=0; PROBE_SKIPPED=0; PROBE_PENDING=0\n'
                + section('probe_counts() {', '\n# ---------------------------------------------------------------- phase 3')
                + '\nphase2_probe\n')
        return self.run_bash(body, {'probe_mrf_urls.py': probe})[0]

    def test_rejected_probe_arguments_do_not_pass_phase2(self):
        result = self.phase2(OLD_PROBE)
        self.assertIn('unrecognized arguments', result.stderr)
        self.assertNotIn('gate OK', result.stdout)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)  # -> run_all 30, stop class
        self.assertIn('the probe never ran', result.stdout)

    def test_answered_ledger_passes_phase2(self):
        result = self.phase2(NEW_PROBE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('gate OK (edge)', result.stdout)

    # ---- phase 7
    def phase7(self, guard_rc, times=1):
        body = (section('GUARD_REFUSALS=0', '\n# ---------------------------------------------------------------- phase 8')
                + '\n' + 'phase7_publish; echo "rc=$?"\n' * times)
        return self.run_bash(body, {'r2_put.py': FAKE_PUT}, FAKE_GUARD_RC=str(guard_rc))

    def test_rejected_guard_check_arguments_stop_without_upload(self):
        result, calls = self.phase7(2)
        self.assertIn('rc=3', result.stdout)  # -> run_all 32, stop class
        self.assertEqual([c.split()[0] for c in calls], ['--check', '--guard-check'])

    def test_guard_refusal_is_retried_then_stops_without_upload(self):
        result, calls = self.phase7(1, times=3)
        self.assertEqual([l for l in result.stdout.splitlines() if l.startswith('rc=')],
                         ['rc=1', 'rc=1', 'rc=3'])
        self.assertTrue(all(c.split()[0] in ('--check', '--guard-check') for c in calls), calls)

    def test_clean_guard_check_uploads_manifest_last(self):
        result, calls = self.phase7(0)
        self.assertIn('rc=0', result.stdout)
        self.assertEqual(calls[-1].split()[1], 'meta/manifest.json')
        self.assertEqual(len(calls), 6)


if __name__ == '__main__':
    unittest.main()
