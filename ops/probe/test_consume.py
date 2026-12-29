#!/usr/bin/env python3
"""Offline checks for the consumer's selection and publish-diff gates."""
import gzip, json, os, subprocess, tempfile, unittest
import consume, mini_consume


def dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f: json.dump(obj, f)


class ReplacedFileFloor(unittest.TestCase):
    """A normal refresh of an undated live record must not publish a file older than the one it replaces."""
    JOB = {"ccn": "000001", "url": "https://h.example/new.csv", "why": "stale"}

    def floors(self, live, job=None, urls=None, now_declares=""):
        import unittest.mock as mock, discovery_bridge
        def read(ccn):
            if isinstance(live, Exception): raise live
            return live
        with mock.patch("builtins.print"):
            return consume.floor_replaced([job or self.JOB], urls or {}, live_record=read,
                                          floor=lambda e: discovery_bridge.floor(e, declared=lambda u: now_declares))

    def test_floor_comes_from_the_replaced_url(self):
        old = {"source_url": "https://h.example/old.csv"}
        self.assertEqual(self.floors(old, now_declares="2026-03-21")[0]["floor"], "2026-03-21")
        seen = {"https://h.example/old.csv": {"updated_on": "3/21/2026"}}      # the old URL is gone now
        self.assertEqual(self.floors(old, urls=seen)[0]["floor"], "2026-03-21")
        self.assertEqual(self.floors(old, job={**self.JOB, "floor": "2026-05-01"}, now_declares="2026-03-21")[0]["floor"], "2026-05-01")
        self.assertEqual(self.floors(old, now_declares="2999-01-01")[0]["floor"], "")   # a typo holds nothing

    def test_same_url_update_is_held_to_the_published_date(self):
        url = self.JOB["url"]
        seen = {url: {"updated_on": "2024-10-14", "consumed_updated_on": "03/21/2026"}}
        got = self.floors({"source_url": url}, urls=seen, now_declares="2024-10-14")
        self.assertEqual(got[0]["floor"], "2026-03-21")

    def test_dated_restore_and_unreadable(self):
        self.assertNotIn("floor", self.floors({"source_url": "u", "source_updated": "2026-01-01"}, now_declares="2026-03-21")[0])
        self.assertNotIn("floor", self.floors(OSError("x"), job={**self.JOB, "why": "restore"})[0])
        self.assertEqual(self.floors(OSError("site down")), [])

    def test_validate_holds_the_older_file(self):
        import unittest.mock as mock
        job = self.floors({"source_url": "https://h.example/old.csv"}, now_declares="2026-03-21")[0]
        run = tempfile.mkdtemp()
        os.makedirs(os.path.join(run, "out"))
        open(os.path.join(run, "out", "000001.json.gz"), "wb").write(gzip.compress(b"{}"))
        for date, held in (("2024-10-14", True), ("2026-03-21", False)):
            with mock.patch.object(mini_consume, "canonical_stats", return_value={"rows": 5, "priced_share": 1.0, "source_updated": date}), \
                 mock.patch.object(mini_consume, "get", return_value=b'{"items": []}'):
                self.assertEqual("older than" in mini_consume.validate(job, run).get("hold", ""), held, date)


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


class StopHere(Exception):
    """Raised by a test double to end the code under test at a known point."""


class Restore(unittest.TestCase):
    """--restore: unpublished CCNs with a verified replacement URL (2026-12-28, the 121 removed hospitals)."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "sourced.json")
        dump(self.path, {"ccns": {c: {"url": "https://h.example/" + c + ".csv"} for c in
                                  ["000001", "000002", "000003", "000004", "150042", "00000X"]}})
        self.reg = {c: {"name": "N" + c} for c in ["000001", "000002", "000003", "150042"]}

    OTHER = frozenset({("999999", "https://h.example/other.csv")})      # a readable deny list is never empty

    def take(self, live=(), holds=(), denied=OTHER, only=None, limit=9):
        jobs, left = consume.restore_batch(self.path, only, set(holds), {c: "n" for c in live}, self.reg, denied, limit)
        return [j["ccn"] for j in jobs], left

    def test_only_unpublished_registry_ccns_are_taken(self):
        got, left = self.take(live=["000002"], holds=["000003"])
        self.assertEqual(got, ["000001"])
        self.assertIn("live index", left["000002"]); self.assertIn("hold", left["000003"])
        self.assertIn("registry", left["000004"]); self.assertIn("150042", left); self.assertIn("00000X", left)

    def test_denied_pair_and_unreadable_deny_list_take_nothing(self):
        got, left = self.take(denied={("000001", "HTTPS://H.example/000001.csv")})
        self.assertNotIn("000001", got); self.assertIn("denied", left["000001"])
        self.assertEqual(self.take(denied=None)[0], [])
        got, left = self.take(denied=frozenset())            # an empty list is a disabled check: nothing is taken
        self.assertEqual(got, []); self.assertIn("failing closed", left["000001"])

    def test_deny_list_comes_from_the_guards_strict_loader(self):
        import cloud_consume, unittest.mock as mock
        self.assertGreater(len(cloud_consume.denied_pairs()), 100)      # the shipped list beside the guard
        import hl_r2_guard                                   # on sys.path once denied_pairs() has found the guard
        entry = {"ccn": "000001", "source_url": "https://h.example/000001.csv", "registry_name": "N", "file_name": "F",
                 "file_address": "", "reason": "r", "decided": "d"}
        for doc, want in (({"version": 1, "entries": [entry]}, {("000001", "https://h.example/000001.csv")}),
                          ({"version": 1, "entries": []}, None), ({"entries": [entry]}, None), (None, None)):
            path = os.path.join(self.d, "deny.json")
            if doc is None: path += ".missing"
            else: dump(path, doc)
            with mock.patch.object(hl_r2_guard, "DENYLIST", path):
                self.assertEqual(cloud_consume.denied_pairs(), want)

    def test_batch_obeys_the_byte_bound_of_select(self):
        dump(self.path, {"ccns": {"000001": {"url": "https://h.example/1.csv", "size": str(2 * 10**9)},
                                  "000002": {"url": "https://h.example/2.csv", "size": str(2 * 10**9)},
                                  "000003": {"url": "https://h.example/3.csv", "size": str(4 * 10**9)},
                                  "150042": {"url": "https://h.example/q.csv", "size": "bogus"}}})
        got, left = self.take()
        self.assertEqual(got, ["000001"])
        self.assertIn("byte bound; rerun", left["000002"]); self.assertIn("over the batch byte bound", left["000003"])
        dump(self.path, {"ccns": {c: {"url": "https://h.example/" + c} for c in ["000001", "000002", "000003"]}})
        self.assertEqual(self.take()[0], ["000001", "000002"])           # unknown size is budgeted at 1 GiB each

    def test_batch_is_bounded_and_jobs_are_marked(self):
        self.assertEqual(len(self.take(limit=2)[0]), 2)
        self.assertLessEqual(consume.RESTORE_MAX, 10)
        self.assertEqual(self.take(limit=0)[0], [])
        jobs, _ = consume.restore_batch(self.path, {"000001"}, set(), {}, self.reg, self.OTHER, 9)
        self.assertEqual([(j["ccn"], j["name"], j["why"]) for j in jobs], [("000001", "N000001", "restore")])

    def test_validate_needs_no_live_record_for_a_restore_and_refuses_one_that_has_it(self):
        import unittest.mock as mock, gzip
        run = tempfile.mkdtemp(); os.makedirs(os.path.join(run, "out"))
        with gzip.open(os.path.join(run, "out", "000001.json.gz"), "wt") as f:
            json.dump({"source_updated": "2026-04-01", "items": [{"gross_charge": 1.0}]}, f)
        gone = mini_consume.urllib.error.HTTPError("u", 404, "nf", None, None)
        with mock.patch.object(mini_consume, "get", side_effect=gone):
            ok = mini_consume.validate({"ccn": "000001", "why": "restore"}, run)
            self.assertNotIn("hold", ok); self.assertEqual(ok["rows"], 1)
            with self.assertRaises(mini_consume.urllib.error.HTTPError):     # the normal path still needs its live record
                mini_consume.validate({"ccn": "000001"}, run)
        with mock.patch.object(mini_consume, "get", return_value=b'{"items": [{"gross": 1}], "source_updated": "2026-01-01"}'):
            self.assertIn("live record", mini_consume.validate({"ccn": "000001", "why": "restore"}, run)["hold"])
        with mock.patch.object(mini_consume, "get", side_effect=mini_consume.urllib.error.HTTPError("u", 500, "x", None, None)):
            with self.assertRaises(mini_consume.urllib.error.HTTPError):     # an unreadable site is not an absent record
                mini_consume.validate({"ccn": "000001", "why": "restore"}, run)

    def test_resume_tolerates_a_missing_live_record_only_for_a_declared_restore(self):
        import unittest.mock as mock
        gone = mini_consume.urllib.error.HTTPError("u", 404, "nf", None, None)
        for declared, raises in ((["000001"], False), ([], True)):
            run = tempfile.mkdtemp()
            dump(os.path.join(run, "pending.json"), {"good": ["000001"], "res": {"000001": {"source_updated": "2026-04-01"}},
                                                     "counts": {}, "restore": declared})
            seen = []
            with mock.patch.object(mini_consume, "get", side_effect=gone), \
                 mock.patch.object(mini_consume, "backup_tree", side_effect=lambda good, run: seen.append(list(good)) or (_ for _ in ()).throw(StopHere)):
                with self.assertRaises(mini_consume.urllib.error.HTTPError if raises else StopHere):
                    mini_consume.resume(run, set(), lambda res: (lambda extra: None))
            self.assertEqual(seen, [] if raises else [["000001"]])

    def test_normal_jobs_are_never_marked_restore(self):
        d = consume.S; consume.S = tempfile.mkdtemp()
        try:
            dump(os.path.join(consume.S, "universe.json"), {"000001": {"url": "u"}})
            dump(os.path.join(consume.S, "state.json"), {"urls": {"u": {"seen": {"total": 1, "head_sha": "h"}}}})
            dump(os.path.join(consume.S, "changed.json"), [{"url": "u", "ccns": ["000001"]}])
            jobs = consume.select(9, None, set(), {"000001": "n"}, 1.0)
            self.assertEqual([j["why"] for j in jobs], ["changed"])
        finally: consume.S = d

    def test_diff_check_admits_only_declared_restores_with_rows(self):
        import hashlib
        out = tempfile.mkdtemp()
        dump(os.path.join(out, "prices/index.json"), {"hospitals": [{"ccn": "000002", "n": 5}, {"ccn": "000009", "n": 7}, {"ccn": "000008", "n": 0}]})
        dump(os.path.join(out, "meta/summary.json"), {"compliant": 5})
        with open(os.path.join(out, "meta/hospitals.json"), "wb") as f: f.write(b"[]")
        base = {"manifest": {"artifacts": {"meta/hospitals.json": {"sha256": hashlib.sha256(b"[]").hexdigest()}}},
                "index": {"000002": {"ccn": "000002", "n": 5}}, "summary": {"compliant": 5}}
        batch = ["000009", "000008"]
        self.assertEqual(mini_consume.diff_check(out, base, batch)[1],
                         {"000009": "not in the live index", "000008": "not in the live index"})
        self.assertEqual(mini_consume.diff_check(out, base, batch, {"000009", "000008"}),
                         ([], {"000008": "restore built no priced rows"}))
        self.assertTrue(mini_consume.diff_check(out, base, ["000009"], {"000009"})[0])   # 000008 changed outside the batch


class SourceSize(unittest.TestCase):
    """No per-file size cap. What binds is computed: free disk, build work space, raw canonical."""
    BIG = 3_442_779_351                                    # CCN 340084, measured 2026-12-29

    def setUp(self):
        import unittest.mock as mock
        self.d = consume.S = tempfile.mkdtemp()
        dump(os.path.join(self.d, "universe.json"), {c: {"url": "u" + c} for c in ["000001", "000002"]})
        dump(os.path.join(self.d, "state.json"), {"urls": {"u000001": {"seen": {"total": self.BIG, "head_sha": "h"}},
                                                           "u000002": {"seen": {"total": 10, "head_sha": "h"}}}})
        dump(os.path.join(self.d, "stale.json"), [{"ccn": c, "url": "u" + c} for c in ["000001", "000002"]])
        self.names = {"000001": "a", "000002": "b"}
        self.quiet = mock.patch("builtins.print")
        self.quiet.start(); self.addCleanup(self.quiet.stop)

    def pick(self, **kw):
        return [j["ccn"] for j in consume.select(9, None, set(), self.names, 1000.0, **kw)]

    def test_a_file_over_the_batch_bound_runs_alone_when_the_host_can_take_it(self):
        self.assertEqual(self.pick(alone_max=4_000_000_000), ["000001"])

    def test_a_file_the_host_cannot_take_never_blocks_the_others(self):
        self.assertEqual(self.pick(alone_max=1_000_000_000), ["000002"])

    def test_restore_takes_one_large_file_alone(self):
        path = os.path.join(self.d, "sourced.json")
        dump(path, {"ccns": {c: {"url": "https://h.example/" + c, "size": self.BIG} for c in ["000001", "000002"]}})
        jobs, left = consume.restore_batch(path, None, set(), {}, {c: {"name": c} for c in ["000001", "000002"]},
                                           {("x", "y")}, 9, 4_000_000_000)
        self.assertEqual([j["ccn"] for j in jobs], ["000001"])
        self.assertIn("rerun", left["000002"])

    def fake_curl(self, body):
        bin_ = tempfile.mkdtemp()
        with open(os.path.join(bin_, "curl"), "w") as f: f.write("#!/bin/sh\n" + body)
        os.chmod(os.path.join(bin_, "curl"), 0o755)
        import unittest.mock as mock
        run = tempfile.mkdtemp(); os.makedirs(os.path.join(run, "src"))
        return run, mock.patch.dict(os.environ, {"PATH": bin_ + os.pathsep + os.environ["PATH"]})

    def fetch(self, body, free):
        import collections, unittest.mock as mock
        run, path = self.fake_curl(body)
        usage = collections.namedtuple("u", "total used free")
        with path, mock.patch.object(mini_consume.shutil, "disk_usage", side_effect=free(usage)):
            got = mini_consume.fetch({"ccn": "000001", "url": "https://h.example/a.csv"}, run)
        return got, os.path.exists(os.path.join(run, "src", "000001"))

    # writes the path after -o
    OUT = 'while [ "$1" != -o ]; do shift; done; out=$2; '

    def test_curl_gets_the_free_disk_as_its_limit_not_a_fixed_size(self):
        log = os.path.join(self.d, "argv")
        got, _ = self.fetch(f'echo "$@" > {log}; ' + self.OUT + 'echo data > "$out"',
                            lambda u: lambda p: u(0, 0, mini_consume.DISK_RESERVE_BYTES + 5 * 10**9))
        self.assertEqual(got["bytes"], 5)
        argv = open(log).read().split()
        self.assertEqual(argv[argv.index("--max-filesize") + 1], str(5 * 10**9))

    def test_no_disk_defers_and_never_calls_curl(self):
        got, left = self.fetch("exit 99", lambda u: lambda p: u(0, 0, mini_consume.DISK_RESERVE_BYTES))
        self.assertIn("does not fit", got["defer"])
        self.assertFalse(left)

    def test_disk_running_out_mid_transfer_stops_it_and_removes_the_partial_file(self):
        calls = []
        def free(u):
            def f(p):
                calls.append(1)
                return u(0, 0, mini_consume.DISK_RESERVE_BYTES + (10**9 if len(calls) == 1 else 0))
            return f
        got, left = self.fetch(self.OUT + 'echo partial > "$out"; exec sleep 30', free)
        self.assertIn("does not fit", got["defer"])
        self.assertFalse(left)

    def test_too_large_or_write_error_defers_and_a_failed_transfer_leaves_nothing(self):
        roomy = lambda u: lambda p: u(0, 0, 10**12)
        for rc in (23, 63):
            got, left = self.fetch(self.OUT + f'echo partial > "$out"; exit {rc}', roomy)
            self.assertIn("defer", got, rc); self.assertFalse(left)
        import unittest.mock as mock
        with mock.patch.object(mini_consume.time, "sleep"):
            got, left = self.fetch(self.OUT + 'echo partial > "$out"; exit 18', roomy)
        self.assertIn("unreadable", got["skip"]); self.assertFalse(left)

    def test_raw_canonical_hold_counts_the_stream_not_the_gzip_trailer(self):
        import unittest.mock as mock
        run = tempfile.mkdtemp(); os.makedirs(os.path.join(run, "out"))
        path = os.path.join(run, "out", "000001.json.gz")
        with gzip.open(path, "wt") as f:
            json.dump({"source_updated": "2026-04-01", "items": [{"gross_charge": 1.0}] * 300000}, f)   # about 6.6 MB raw
        self.assertFalse(mini_consume.raw_over(path, 10**8))
        with open(path, "r+b") as f:                     # a trailer that claims 7 bytes, as a wrap past 4 GiB would
            f.seek(-4, os.SEEK_END); f.write((7).to_bytes(4, "little"))
        self.assertTrue(mini_consume.raw_over(path, 1000))
        with mock.patch.object(mini_consume, "MAX_RAW_CANONICAL", 1000):
            self.assertEqual(mini_consume.validate({"ccn": "000001", "why": "restore"}, run), {"hold": "canonical over 1 GB raw"})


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


class Settle(unittest.TestCase):
    """A finished run's report: a held CCN is remembered and never acked; a published one is cleared and acked."""
    def setUp(self):
        self.d = consume.S = tempfile.mkdtemp()
        dump(os.path.join(self.d, "universe.json"), {c: {"url": "u" + c} for c in ["000001", "000002"]})
        dump(os.path.join(self.d, "skips.json"), {"000001": {"head_sha": "old"}})
        dump(os.path.join(self.d, "stale.json"), [{"ccn": "000001"}, {"ccn": "000002"}])
        self.batch = [{"ccn": c, "url": "u" + c, "total": 1, "head_sha": "h"} for c in ["000001", "000002"]]
        self.report = {"published": ["000001"], "ccns": {"000001": {}, "000002": {"hold": "row collapse"}}}

    def check(self, rep):
        self.assertEqual(list(consume.load("skips.json", {})), ["000002"])
        self.assertEqual(consume.load("stale.json", []), [{"ccn": "000002"}])
        self.assertEqual(consume.load("published.json", {}), {"000001": "h"})
        self.assertEqual([e["url"] for e in consume.load("ack.json", [])], ["u000001"])

    def test_oracle_settle_holds_and_acks(self):
        import unittest.mock as mock
        done = subprocess.CompletedProcess([], 0, json.dumps(self.report), "")
        with mock.patch.object(consume, "mini", return_value=done), mock.patch.object(consume.subprocess, "run"), \
             mock.patch("builtins.print"):
            self.assertEqual(consume.settle("/run", self.batch, True, 3), 3)
        self.check(None)

    def test_cloud_settle_holds_and_acks(self):
        import cloud_consume
        import unittest.mock as mock
        run = tempfile.mkdtemp()
        dump(os.path.join(run, "report.json"), self.report)
        with mock.patch.object(cloud_consume, "store", return_value=[]), mock.patch.object(consume.subprocess, "run"):
            rep = cloud_consume.settle(run, self.batch, True)
        self.assertEqual((rep["store_failed"], rep["acked_urls"]), ([], 1))
        self.check(rep)


if __name__ == "__main__":
    unittest.main()
