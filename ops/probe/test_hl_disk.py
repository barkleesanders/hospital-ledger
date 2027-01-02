#!/usr/bin/env python3
"""Offline tests of the disk limit: a scratch folder, a fake size reader, no real disk is filled."""
import collections, json, os, subprocess, sys, tempfile, time, unittest
from unittest import mock
T = tempfile.mkdtemp()
os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp()); os.environ.setdefault("HL_REPARSE_STATE", tempfile.mkdtemp())
os.environ.update(HL_DISK_ROOTS=os.path.join(T, "hl"), HL_DISK_BOOK=os.path.join(T, "book", "claims.json"))
for k in ("HL_DISK_CAP_BYTES", "HL_DISK_RESERVE_BYTES", "HL_RUNS_DIR"): os.environ.pop(k, None)
import hl_disk as H

MB = 10 ** 6
Usage = collections.namedtuple("Usage", "total used free")


class Limit(unittest.TestCase):
    def setUp(self):
        subprocess.run(["rm", "-rf", H.ROOTS[0], os.path.dirname(H.BOOK)]); os.makedirs(H.RUNS)
        H._seen["at"] = 0.0; H._others.clear()
        self.free = 100 * H.GIB
        for p in (mock.patch.object(H, "CAP", 50 * MB), mock.patch.object(H, "FLOOR", 10 * MB),
                  mock.patch.object(H.shutil, "disk_usage", lambda p: Usage(0, 0, self.free)), mock.patch.object(H.time, "sleep", self.nap)):
            p.start(); self.addCleanup(p.stop)
        self.naps, self.then = [], None

    def nap(self, s):
        self.naps.append(s)
        if self.then: self.then()

    def run_dir(self, name="20270101T000000Z", mb=20, old=True, **files):
        run = os.path.join(H.RUNS, name); os.makedirs(os.path.join(run, "src"))
        for n, body in {"jobs.json": "[]", **files}.items():
            with open(os.path.join(run, n.replace("_", ".")), "w") as f: f.write(body)
        with open(os.path.join(run, "src", "000001"), "wb") as f: f.write(os.urandom(mb * MB))
        if old:
            for d, _, ns in os.walk(run):
                for p in [d, *(os.path.join(d, n) for n in ns)]: os.utime(p, (1, 1))
        return run

    def test_the_smaller_of_both_limits_binds(self):
        self.assertAlmostEqual(H.budget(H.RUNS, True), 50 * MB, delta=MB)           # only the limit for our files
        self.free = 30 * MB
        self.assertEqual(H.budget(H.RUNS, True), 20 * MB)                           # only the floor
        self.free = 5 * MB
        self.assertLess(H.budget(H.RUNS, True), 0)

    def test_our_own_files_count(self):
        self.run_dir(mb=30, old=False)
        self.assertAlmostEqual(H.budget(H.RUNS, True), 20 * MB, delta=MB)

    def test_linked_files_count_once(self):
        run = self.run_dir(mb=10, old=False)
        os.link(os.path.join(run, "src", "000001"), os.path.join(run, "copy"))
        self.assertLess(H.size_of(run), 11 * MB)

    def test_no_room_waits_then_refuses_and_says_so(self):
        self.free = 11 * MB
        with mock.patch.object(H.time, "monotonic", side_effect=iter(range(1, 400, 4))):
            with self.assertRaises(H.NoRoom) as e: H.require(H.RUNS, 2 * MB, "a test", wait=30)
        self.assertIn("a test", str(e.exception)); self.assertTrue(self.naps)
        with open(H.LOG) as f: self.assertEqual(json.loads(f.read().splitlines()[-1])["kind"], "no-room")
        self.assertIsInstance(e.exception, OSError)                                 # callers: host trouble, not the file's fault

    def test_room_that_appears_ends_the_wait(self):
        self.free = 11 * MB
        self.then = lambda: setattr(self, "free", 40 * MB)
        H.require(H.RUNS, 5 * MB, "a test", wait=60)
        self.assertEqual(len(self.naps), 1)

    def test_dead_sources_go_first_and_the_list_of_urls_stays(self):
        run = self.run_dir(mb=40)
        with mock.patch.object(H, "running", return_value=False): H.require(H.RUNS, 30 * MB, "a test", wait=0)
        self.assertFalse(os.path.exists(os.path.join(run, "src")))
        self.assertTrue(os.path.exists(os.path.join(run, "jobs.json")))
        self.assertEqual(self.naps, [])

    def test_sources_in_use_or_finished_or_fresh_are_never_removed(self):
        live = self.run_dir("a"); H.own(live); self.run_dir("b", prepared_json="{}"); self.run_dir("c", old=False)
        os.utime(live, (1, 1))
        with mock.patch.object(H, "running", return_value=False):
            self.assertEqual(H.dead_sources(), [])
            with open(os.path.join(live, H.OWNER), "w") as f: f.write(f"{os.getpid()} 1")       # the same pid, another process
            os.utime(os.path.join(live, H.OWNER), (1, 1)); os.utime(live, (1, 1))
            self.assertEqual([os.path.dirname(p) for p, _ in H.dead_sources()], [live])
        os.remove(os.path.join(live, H.OWNER)); os.utime(live, (1, 1))
        with mock.patch.object(H, "running", return_value=True): self.assertEqual(H.dead_sources(), [])

    def test_two_runs_cannot_take_the_same_room(self):
        one, two = (os.path.join(H.RUNS, n) for n in "xy"); os.makedirs(one); os.makedirs(two)
        H.claim(one, 30 * MB, "one", wait=0)
        with self.assertRaises(H.NoRoom): H.claim(two, 30 * MB, "two", wait=0)
        self.assertGreater(H.budget(os.path.join(one, "src"), True), 49 * MB)       # its own claim does not count against it
        H.release(one); H.claim(two, 30 * MB, "two", wait=0)

    def test_a_claim_made_between_the_look_and_the_take_still_counts(self):
        one, two = (os.path.join(H.RUNS, n) for n in "xy"); os.makedirs(one); os.makedirs(two)
        H.claim(one, 30 * MB, "one", wait=0)
        with mock.patch.object(H, "require"), self.assertRaises(H.NoRoom): H.claim(two, 30 * MB, "two", wait=0)      # the look saw room

    def test_a_claim_ends_with_its_process(self):
        one = os.path.join(H.RUNS, "x"); os.makedirs(one)
        subprocess.run([sys.executable, "-c", "import hl_disk as H, sys; H.claim(sys.argv[1], 10**7, 'x', 0)", one], check=True,
                       env=dict(os.environ, HL_DISK_RESERVE_BYTES="1"), cwd=os.path.dirname(os.path.abspath(H.__file__)))
        self.assertEqual(H._book(), [])

    def test_what_a_claim_has_written_is_not_counted_twice(self):
        one = self.run_dir("x", mb=1, old=False); H.claim(one, 20 * MB, "one", wait=0)
        with open(os.path.join(one, "src", "b"), "wb") as f: f.write(os.urandom(15 * MB))
        self.assertAlmostEqual(H.budget(H.RUNS, True), (50 - 21) * MB, delta=MB)

    def test_need_and_its_inverse(self):
        G = 10 ** 9
        self.assertEqual(H.need_of([{"total": 3 * G}]), 3 * G + H.SPARE)
        self.assertEqual(H.need_of([{"total": 10 * MB}]), 20 * MB)
        self.assertEqual(H.need_of([{}]), 2 * H.UNKNOWN_BYTES)
        for room in (10 * MB, 2 * G, 5 * G): self.assertLessEqual(H.need_of([{"total": H.sources_for(room)}]), room)
        jobs = [{"ccn": c, "total": n * MB} for c, n in (("a", 10), ("b", 30), ("c", 5))]
        self.assertEqual([[j["ccn"] for j in x] for x in H.fit(jobs, 30 * MB)], [["a", "c"], ["b"]])

    def test_a_size_that_was_not_told_starts_no_write(self):
        self.assertEqual(H.told("x\nout-bytes=123\n[dt exit=0 1s]\n", "out-bytes"), 123)
        for text in ("", None, "out-bytes=\n"):
            with self.assertRaises(H.NoRoom): H.told(text, "out-bytes")

    def test_the_real_limits_hold_the_largest_source_the_build_takes(self):
        import cloud_consume as C
        biggest = int((C.TMPFS_BYTES - C.WORK_FLOOR) / C.WORK_FACTOR)
        self.assertLess(1.7 * H.GIB + H.need_of([{"total": biggest}]), 8 * H.GIB)


class Wired(unittest.TestCase):
    """Every place that writes a large file asks first. Each test fails when its call to hl_disk is taken out."""
    def setUp(self):
        subprocess.run(["rm", "-rf", H.ROOTS[0], os.path.dirname(H.BOOK)]); os.makedirs(H.RUNS)
        H._seen["at"] = 0.0; H._others.clear()
        for p in (mock.patch.object(H, "CAP", 20 * MB), mock.patch.object(H, "FLOOR", 1), mock.patch.object(H, "WAIT_S", 0),
                  mock.patch.object(H.shutil, "disk_usage", lambda p: Usage(0, 0, 100 * H.GIB))):
            p.start(); self.addCleanup(p.stop)
        self.run_ = os.path.join(H.RUNS, "20270101T000000Z"); os.makedirs(os.path.join(self.run_, "src"))

    def fill(self, name, mb):
        path = os.path.join(self.run_, name); os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f: f.write(os.urandom(mb * MB))
        H._seen["at"] = 0.0
        return path

    def test_a_download_without_a_stated_size_stops_at_the_limit(self):
        import mini_consume
        bin_ = tempfile.mkdtemp()
        with open(os.path.join(bin_, "curl"), "w") as f:     # a server that sends 60 MB, three times the limit, and a curl that ignores its limit
            f.write('#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done; for i in 1 2 3 4 5 6 7 8 9 10 11 12; do head -c 5000000 /dev/zero >> "$2"; sleep 0.2; done; sleep 20\n')
        os.chmod(os.path.join(bin_, "curl"), 0o755)
        with mock.patch.dict(os.environ, {"PATH": bin_ + os.pathsep + os.environ["PATH"]}):
            got = mini_consume.fetch({"ccn": "000001", "url": "https://h.example/a.csv"}, self.run_)
        self.assertIn("does not fit", got["defer"]); self.assertEqual(os.listdir(os.path.join(self.run_, "src")), [])

    def shard(self, out_bytes):
        import daytona_reparse as R
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd[1:3])
            return mock.Mock(returncode=0, stderr="", stdout=f"out-bytes={out_bytes}\n[dt exit=0]\n" if "out-bytes" in cmd[2] else "")
        src = os.path.join(self.run_, "src")
        with open(os.path.join(src, "000001"), "wb") as f: f.write(b"x" * 1000)
        with mock.patch.object(R.subprocess, "run", fake):
            t = R.one(0, [{"ccn": "000001", "total": 1000}], self.run_, "app", False, src)
        return t, calls

    def test_built_pages_that_do_not_fit_are_not_fetched_and_the_sandbox_goes(self):
        t, calls = self.shard(15 * MB)                        # the archive and what it unpacks to: 30 MB
        self.assertIn("no room", t["error"]); self.assertNotIn("get", [c[0] for c in calls]); self.assertEqual(calls[-1][0], "delete")
        self.assertIn("get", [c[0] for c in self.shard(1 * MB)[1]])

    def test_the_packed_copy_and_the_checked_pages_ask_first(self):
        import daytona_publish as D
        work = os.path.join(self.run_, "publish", "1"); os.makedirs(os.path.join(work, "snap")); calls = []
        self.fill("prebuilt/000001.json.gz", 12)
        with mock.patch.object(D.subprocess, "run", side_effect=AssertionError), self.assertRaises(H.NoRoom): D.check(self.run_, "b", "", work)
        self.assertFalse(os.path.exists(os.path.join(work, "in.tar")))
        os.remove(self.fill("prebuilt/000001.json.gz", 1)); H._seen["at"] = 0.0

        def fake(cmd, **kw):
            calls.append(cmd[1])
            return mock.Mock(returncode=0, stderr="", stdout=f"back-bytes={30 * MB}\n" if "back-bytes" in cmd[2] else "")

        def tar(path, mode="r", **kw):
            open(path, "w").close(); return mock.MagicMock()
        for n in ("reparse.jsonl", "jobs.json"): open(os.path.join(self.run_, n), "w").close()
        with mock.patch.object(D.subprocess, "run", fake), mock.patch.object(D.tarfile, "open", tar), self.assertRaises(H.NoRoom):
            D.check(self.run_, "b", "", work)
        self.assertNotIn("get", calls); self.assertEqual(calls[-1], "delete")

    def test_live_copies_ask_first(self):
        import daytona_publish as D
        self.fill("prebuilt/x", 19)
        with mock.patch.object(D.r2_cloud, "guard_fetch", lambda k: (b"x" * 2 * MB, "e")), self.assertRaises(H.NoRoom):
            D.snapshot(os.path.join(self.run_, "snap"), [])

    def test_an_r2_download_asks_first(self):
        import io, r2_cloud
        reply = mock.MagicMock(headers={"x-size": str(30 * MB), "x-etag": "e"}, read=io.BytesIO(b"x").read)
        with mock.patch.object(r2_cloud, "call", return_value=reply), mock.patch.object(r2_cloud.time, "sleep"):
            self.assertFalse(r2_cloud.get_file("k", os.path.join(self.run_, "f")))
        self.assertFalse(os.path.exists(os.path.join(self.run_, "f.tmp")))

    def test_a_batch_shrinks_to_what_fits(self):
        import cloud_consume as C, contextlib, io
        jobs = [{"ccn": str(n), "total": n * MB} for n in (3, 8, 6)]
        with mock.patch.object(C, "RUNS", H.RUNS), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([[j["ccn"] for j in x] for x in C.room(jobs)], [["3", "6"], ["8"]])     # 2 x (3 + 6) of 20 MB
            self.fill("src/big", 19)
            self.assertEqual(C.room(jobs), ([], jobs))

    def test_a_retry_replaces_what_the_first_attempt_built_and_nothing_is_copied_twice(self):
        import cloud_consume as C
        out, src = os.path.join(self.run_, "prebuilt"), os.path.join(self.run_, "src"); os.makedirs(out); n = [0]
        with open(os.path.join(src, "000001"), "w") as f: f.write("x")
        with open(os.path.join(self.run_, "jobs.fetched.json"), "w") as f: json.dump([{"ccn": "000001"}], f)
        real = C.subprocess.run

        def fake(cmd, **kw):
            if "nice" not in cmd: return real(cmd, **kw)
            n[0] += 1; work = cmd[cmd.index("--sandboxes") - 1]; os.makedirs(os.path.join(work, "sb0", "out"))
            line = {"ccn": "000001", **({"defer": "host resources (x)"} if n[0] == 1 else {"rows": 1})}
            with open(os.path.join(work, "sb0", "reparse.jsonl"), "w") as f: f.write(json.dumps(line) + "\n")
            with open(os.path.join(work, "sb0", "out", "000001.json.gz"), "w") as f: f.write(str(n[0]))
            return mock.Mock(returncode=0)
        with mock.patch.object(C.subprocess, "run", fake), mock.patch.object(C.sys, "stderr"): C.build_on_daytona(self.run_, out, "aliases")
        path = os.path.join(out, "000001.json.gz")
        with open(path) as f: self.assertEqual((n[0], f.read()), (2, "2"))
        self.assertEqual(os.stat(path).st_nlink, 2)

    def driver(self, total, rounds=3, consumer=None):
        import reparse_all as R, contextlib, io
        out, naps = io.StringIO(), []
        R.D = tempfile.mkdtemp(); R.write("plan.json", {"000001": {"url": "https://h.example/1", "total": total}})

        def nap(s):
            naps.append(s)
            if len(naps) >= rounds: open(os.path.join(R.D, "STOP"), "w").close()
        with mock.patch.object(R, "RUNS", H.RUNS), mock.patch.object(R.time, "sleep", nap), \
             mock.patch.object(R, "consumer", consumer or mock.Mock(side_effect=AssertionError)), contextlib.redirect_stdout(out):
            self.assertEqual(R.run(40, "auto"), 0)
        return out.getvalue(), naps, R.checkpoint()

    def test_the_rerun_waits_for_room_and_never_calls_itself_finished(self):
        self.fill("src/other", 15)
        said, naps, done = self.driver(4 * MB)
        self.assertIn("no room on this disk", said); self.assertNotIn("every planned page", said)
        self.assertEqual((naps, done), ([300] * 3, {}))

    def test_a_source_that_can_never_fit_is_held_by_name_and_the_rest_go_on(self):
        open(os.path.join(self.run_, "report.json"), "w").close(); self.fill("kept", 15)      # files that stay count
        self.assertEqual(self.driver(4 * MB)[2]["000001"]["state"], "held")
        said, naps, done = self.driver(500 * MB)
        self.assertEqual(done["000001"]["state"], "held"); self.assertIn("this host may hold", done["000001"]["why"])
        self.assertIn("every planned page", said)

    def test_room_lost_to_another_job_costs_a_page_no_try(self):
        p = mock.Mock(returncode=4); p.poll.return_value = 4
        _, naps, done = self.driver(1 * MB, consumer=lambda *a: p)
        self.assertEqual((naps, done), ([60] * 3, {}))


if __name__ == "__main__":
    unittest.main()
