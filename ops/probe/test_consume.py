#!/usr/bin/env python3
"""Offline checks for the consumer's selection and publish-diff gates."""
import json, os, subprocess, tempfile, unittest
import consume, mini_consume


def dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f: json.dump(obj, f)


class Select(unittest.TestCase):
    def setUp(self):
        self.d = consume.S = tempfile.mkdtemp()
        ccns = ["150042", "000001", "000002", "000003"]
        dump(os.path.join(self.d, "universe.json"), {c: {"url": "u" + c} for c in ccns})
        dump(os.path.join(self.d, "state.json"), {"urls": {"u" + c: {"seen": {"total": 10, "head_sha": "h"}} for c in ccns}})
        dump(os.path.join(self.d, "stale.json"), [{"ccn": c, "url": "u" + c} for c in ccns])
        self.names = {c: "n" for c in ccns}

    def pick(self, holds=(), now=1000.0, only=None, limit=9):
        return [j["ccn"] for j in consume.select(limit, only, set(holds), self.names, now)]

    def test_quarantine_and_holds_never_selected(self):
        self.assertEqual(self.pick(holds=["000002"]), ["000001", "000003"])
        self.assertNotIn("150042", self.pick(only={"150042"}))

    def test_skip_expires_and_clears_on_new_bytes(self):
        dump(os.path.join(self.d, "skips.json"), {"000001": {"head_sha": "h", "at": 1000.0}})
        self.assertNotIn("000001", self.pick())
        self.assertIn("000001", self.pick(now=1000.0 + 8 * 86400))
        dump(os.path.join(self.d, "skips.json"), {"000001": {"head_sha": "old", "at": 1000.0}})
        self.assertIn("000001", self.pick())

    def test_batch_is_bounded(self):
        self.assertEqual(len(self.pick(limit=2)), 2)


class DiffCheck(unittest.TestCase):
    def run_check(self, index, hospitals=b"[]", summary=None):
        out = tempfile.mkdtemp()
        dump(os.path.join(out, "prices/index.json"), {"hospitals": index})
        dump(os.path.join(out, "meta/summary.json"), summary or {"compliant": 5, "generated_at": "new"})
        with open(os.path.join(out, "meta/hospitals.json"), "wb") as f: f.write(b"[]")
        import hashlib
        base = {"manifest": {"artifacts": {"meta/hospitals.json": {"sha256": hashlib.sha256(hospitals).hexdigest()}}},
                "index": {"000001": {"ccn": "000001", "n": 100}, "000002": {"ccn": "000002", "n": 5}},
                "summary": {"compliant": 5, "generated_at": "old"}}
        return mini_consume.diff_check(out, base, ["000001"])

    def rows(self, n1=100, n2=5):
        return [{"ccn": "000001", "n": n1}, {"ccn": "000002", "n": n2}]

    def test_batch_only_change_passes(self):
        self.assertEqual(self.run_check(self.rows(n1=120)), ([], {}))

    def test_outside_batch_registry_and_summary_drift_block(self):
        self.assertTrue(self.run_check(self.rows(n2=6))[0])
        self.assertTrue(self.run_check(self.rows(), hospitals=b"other")[0])
        self.assertTrue(self.run_check(self.rows(), summary={"compliant": 4})[0])

    def test_row_collapse_is_held(self):
        self.assertIn("000001", self.run_check(self.rows(n1=10))[1])


class Build(unittest.TestCase):
    def test_host_resource_refusal_defers_and_never_skips(self):
        import subprocess, unittest.mock as mock
        run = tempfile.mkdtemp(); os.makedirs(os.path.join(run, "out"))
        denied = subprocess.CompletedProcess([], 75, "", "internal_disk")
        with mock.patch.object(mini_consume.subprocess, "run", return_value=denied), mock.patch.object(mini_consume.time, "sleep"):
            got = mini_consume.build({"ccn": "000001", "name": "n", "url": "u"}, run)
        self.assertEqual(list(got), ["defer"])


class Recovery(unittest.TestCase):
    def test_shared_url_acks_only_after_every_ccn(self):
        import unittest.mock as mock
        consume.S = tempfile.mkdtemp()
        dump(os.path.join(consume.S, "universe.json"), {"000001": {"url": "u"}, "000002": {"url": "u"}})
        jobs = lambda c: [{"ccn": c, "url": "u", "total": 1, "head_sha": "h"}]
        with mock.patch.object(consume.subprocess, "run"):
            self.assertEqual(consume.ack(jobs("000001"), {"000001"}), 0)
            self.assertEqual(consume.ack(jobs("000002"), {"000002"}), 1)

    def test_timeout_skips_one_file(self):
        def build(job, run): raise subprocess.TimeoutExpired("x", 1)
        self.assertIn("skip", mini_consume.guarded(build, {}, ""))

    def test_failed_upload_keeps_pending_for_resume(self):
        import unittest.mock as mock
        run = tempfile.mkdtemp(); dump(os.path.join(run, "pending.json"), {})
        with mock.patch.object(mini_consume, "publisher", return_value=(1, None, "boom")):
            self.assertEqual(mini_consume.upload(run, ["000001"], {}, {}, {}, lambda e: None), [])
        self.assertTrue(os.path.exists(os.path.join(run, "pending.json")))


class Resume(unittest.TestCase):
    def run_resume(self, dry, problems=([], {})):
        import unittest.mock as mock
        run = tempfile.mkdtemp()
        dump(os.path.join(run, "pending.json"), {"good": ["000001"], "res": {"000001": {"source_updated": "2026-02-01"}}, "counts": {}})
        m = mini_consume
        with mock.patch.object(m, "get", return_value=b'{"source_updated": "2026-01-01"}'), mock.patch.object(m, "backup_tree"), \
             mock.patch.object(m, "restore_tree"), mock.patch.object(m, "live_state"), mock.patch.object(m, "publisher", return_value=dry), \
             mock.patch.object(m, "diff_check", return_value=problems), mock.patch.object(m, "upload") as up:
            rc = m.resume(run, set(), lambda res: lambda e: None)
        return rc, up.called, os.path.exists(os.path.join(run, "pending.json"))

    def test_gate_refusal_clears_pending_without_upload(self):
        self.assertEqual(self.run_resume((2, None, "nothing accepted")), (0, False, False))

    def test_diff_problem_blocks_upload(self):
        self.assertEqual(self.run_resume((0, "/x", ""), (["drift"], {})), (1, False, True))


if __name__ == "__main__":
    unittest.main()
