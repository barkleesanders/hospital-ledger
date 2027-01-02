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

    def test_results_fetched_side_by_side_cannot_take_the_same_room(self):
        run = os.path.join(H.RUNS, "x"); a, b, other = (os.path.join(run, "a"), os.path.join(run, "b"), os.path.join(H.RUNS, "y"))
        for d in (a, b, other): os.makedirs(d)
        H.claim(run, 30 * MB, "the batch", wait=0); H.claim(a, 28 * MB, "result a", wait=0)
        with self.assertRaises(H.NoRoom): H.claim(b, 28 * MB, "result b", wait=0)
        with self.assertRaises(H.NoRoom): H.claim(other, 25 * MB, "another run", wait=0)
        H.claim(other, 15 * MB, "another run", wait=0)                              # the result is part of the batch: 30, not 58
        H.release(a); H.claim(b, 28 * MB, "result b", wait=0)

    def test_clearing_goes_on_when_a_removed_folder_freed_nothing(self):
        linked = self.run_dir("a", mb=0); os.remove(os.path.join(linked, "src", "000001")); os.rmdir(os.path.join(linked, "src"))
        os.makedirs(os.path.join(linked, "daytona")); os.makedirs(os.path.join(linked, "prebuilt"))
        with open(os.path.join(linked, "prebuilt", "p"), "wb") as f: f.write(os.urandom(20 * MB))
        os.link(os.path.join(linked, "prebuilt", "p"), os.path.join(linked, "daytona", "p"))
        for d, _, ns in os.walk(linked):
            for p in [d, *(os.path.join(d, n) for n in ns)]: os.utime(p, (1, 1))
        second = self.run_dir("b", mb=20)
        with mock.patch.object(H, "running", return_value=False): H.require(H.RUNS, 25 * MB, "a test", wait=0)
        self.assertFalse(os.path.exists(os.path.join(second, "src"))); self.assertTrue(os.path.exists(os.path.join(linked, "prebuilt", "p")))

    def test_a_folder_that_cannot_be_removed_does_not_loop(self):
        self.run_dir(mb=40)
        with mock.patch.object(H, "running", return_value=False), mock.patch.object(H.shutil, "rmtree"), self.assertRaises(H.NoRoom):
            H.require(H.RUNS, 30 * MB, "a test", wait=0)

    def test_a_run_that_vanishes_during_the_look_is_skipped(self):
        self.run_dir("gone", mb=1); there, real = self.run_dir("there", mb=1), os.lstat

        def lstat(p, **kw):
            if "/gone/src/" in str(p): raise FileNotFoundError(p)
            return real(p, **kw)
        with mock.patch.object(H, "running", return_value=False), mock.patch.object(H.os, "lstat", lstat):
            self.assertEqual([p for p, _ in H.dead_sources()], [os.path.join(there, "src")])

    def test_an_upload_in_work_does_not_count_as_files_that_stay(self):
        before = H.most(); up = os.path.join(H.ROOTS[0], "hl-submission-abc"); os.makedirs(up)
        with open(os.path.join(up, "raw.csv"), "wb") as f: f.write(os.urandom(30 * MB))
        self.assertAlmostEqual(H.most(), before, delta=MB)

    def test_a_note_of_a_wait_keeps_its_start_and_its_writer(self):
        d = tempfile.mkdtemp(); H.waiting(d, "", [1]); H.waiting(d, "-reparse", [1], mark=True)
        path = os.path.join(d, "disk-wait")
        with open(path, "w") as f: f.write("2027-01-01T00:00:00+00:00")
        H.waiting(d, "", [1]); self.assertEqual(H.waits(d)[""], "2027-01-01T00:00:00+00:00")
        H.waiting(d, "", []); self.assertEqual(list(H.waits(d)), ["-reparse"])      # the consumer does not end the re-run's wait
        with open(path + "-reparse", "w") as f: f.write(f"2027-01-01T00:00:00+00:00 {os.getpid()} 1")      # its process is gone
        self.assertEqual(H.waits(d), {})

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
        import consume
        for who in ("", "-reparse"): H.waiting(consume.S, who, [])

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

    def test_every_fetch_holds_its_claim_while_it_writes(self):
        """`require` only looks: two at once would both see the same room."""
        import daytona_publish as D
        held, real = [], H.release
        with mock.patch.object(H, "release", lambda p: (held.append([r["bytes"] for r in H._book()]), real(p))):
            self.shard(1 * MB); self.assertIn([2 * MB], [[b // 10**5 * 10**5 for b in h] for h in held]); held.clear()
            index = json.dumps({"hospitals": []}).encode()
            with mock.patch.object(D.r2_cloud, "guard_fetch", lambda k: (index, "e")): D.snapshot(os.path.join(self.run_, "snap"), ["000001"])
            self.assertEqual(len(held), 5); self.assertTrue(all(held))
        self.assertEqual(H._book(), [])

    def test_the_wait_for_the_live_copies_is_taken_once(self):
        import daytona_publish as D
        asked = []
        with mock.patch.object(H, "WAIT_S", 0.2), mock.patch.object(D.r2_cloud, "guard_fetch", lambda k: (json.dumps({"hospitals": []}).encode(), "e")), \
             mock.patch.object(H, "claim", lambda p, n, what, wait=None: (time.sleep(0.05), asked.append(wait))):
            D.snapshot(os.path.join(self.run_, "snap"), [f"{i:06}" for i in range(40)])
        self.assertEqual(asked[-1], 0)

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
        out, naps, self.noted = io.StringIO(), [], []
        R.D = tempfile.mkdtemp(); R.write("plan.json", {"000001": {"url": "https://h.example/1", "total": total}})

        def nap(s):
            naps.append(s); self.noted.append(list(H.waits(R.consume.S)))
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
        self.assertEqual(self.noted, [["-reparse"]] * 3)             # hl-monitor hears of it
        import consume; self.assertEqual(H.waits(consume.S), {})     # and no longer once the driver has stopped

    def test_a_source_that_can_never_fit_is_held_by_name_and_the_rest_go_on(self):
        open(os.path.join(self.run_, "report.json"), "w").close(); self.fill("kept", 15)      # files that stay count
        self.assertEqual(self.driver(4 * MB)[2]["000001"]["state"], "held")
        said, naps, done = self.driver(500 * MB)
        self.assertEqual(done["000001"]["state"], "held"); self.assertIn("this host may hold", done["000001"]["why"])
        self.assertIn("every planned page", said)

    def test_room_lost_to_another_job_costs_a_page_no_try(self):
        p = mock.Mock(returncode=4); p.poll.return_value = 4
        _, naps, done = self.driver(1 * MB, consumer=lambda *a: p)
        self.assertEqual((naps, done), ([60, 120, 240], {}))         # every new try downloads again: longer pauses
        self.assertEqual(self.noted[-1], ["-reparse"])

    def test_a_page_put_off_for_room_loses_no_try_and_asks_for_more_next_time(self):
        import mini_consume, reparse_all as R
        R.D = tempfile.mkdtemp(); R.write("plan.json", {"000001": {"url": "https://h.example/1", "total": None}})
        for seen in (7 * MB, 9 * MB, 9 * MB, 8 * MB, 9 * MB):
            state = R.classify(mini_consume.no_room(os.path.join(self.run_, "x"), seen), set(), "000001"); R.record("000001", *state, R.checkpoint())
        r = R.checkpoint()["000001"]; self.assertEqual((r["state"], r["tries"]), ("retry", 0))
        self.assertEqual(R.read("plan.json", {})["000001"]["total"], 9 * MB)
        self.assertEqual(R.next_batch(R.read("plan.json", {}), R.checkpoint(), 40, 10**9), ["000001"])
        for n in range(R.MAX_TRIES): R.record("000001", "retry", "no result for this CCN", R.checkpoint())      # real trouble still counts
        self.assertEqual(R.checkpoint()["000001"]["state"], "failed")

    def test_a_stopped_download_says_how_much_it_saw(self):
        import mini_consume as m
        job, dest = {"ccn": "000001", "url": "https://h.example/a"}, os.path.join(self.run_, "src", "000001")

        def part(cmd, d, stdout=None):
            with open(dest, "wb") as f: f.write(b"x" * 5000)
            return rc, ""
        for rc, want in ((None, "over 5000 bytes"), (63, f"over {H.budget(dest, True)} bytes")):
            with mock.patch.object(m, "bounded", part): self.assertIn(want, m.fetch(job, self.run_)["defer"])

    def test_no_room_for_the_built_pages_is_passed_on_and_not_built_twice(self):
        import cloud_consume as C
        src = os.path.join(self.run_, "src"); n = [0]
        for c in ("000001", "000002"): open(os.path.join(src, c), "w").close()
        jobs = [{"ccn": "000001"}, {"ccn": "000002"}]
        with open(os.path.join(self.run_, "jobs.fetched.json"), "w") as f: json.dump(jobs, f)
        real, both = C.subprocess.run, False

        def fake(cmd, **kw):
            if "nice" not in cmd: return real(cmd, **kw)
            n[0] += 1; work = cmd[cmd.index("--sandboxes") - 1]
            for i, j in enumerate(jobs):
                d = os.path.join(work, f"sb{i}"); os.makedirs(os.path.join(d, "out"))
                with open(os.path.join(d, "jobs.json"), "w") as f: json.dump([j], f)
                if i or both:
                    with open(os.path.join(d, "no-room"), "w") as f: f.write("no room for the built pages and their archive: needs 9")
                else:
                    with open(os.path.join(d, "reparse.jsonl"), "w") as f: f.write(json.dumps({**j, "rows": 1}) + "\n")
            return mock.Mock(returncode=1)
        with mock.patch.object(C.subprocess, "run", fake):
            out = os.path.join(self.run_, "prebuilt"); os.makedirs(out)
            lines = {r["ccn"]: r for r in C.build_on_daytona(self.run_, out, "aliases")}
            self.assertEqual(n[0], 1); self.assertTrue(H.about_room(lines["000002"]["defer"])); self.assertEqual(lines["000001"]["rows"], 1)
            subprocess.run(["rm", "-rf", os.path.join(self.run_, "daytona")]); both = True
            with self.assertRaises(H.NoRoom): C.build_on_daytona(self.run_, out, "aliases")

    def test_the_sandbox_step_leaves_the_reason_beside_its_jobs(self):
        self.shard(15 * MB)
        with open(os.path.join(self.run_, "sb0", "no-room")) as f: self.assertTrue(H.about_room(f.read()))

    def test_a_check_without_room_is_not_tried_twice(self):
        import daytona_publish as D
        with open(os.path.join(self.run_, "jobs.json"), "w") as f: f.write("[]")
        full = mock.Mock(side_effect=H.NoRoom("no room for the checked pages"))
        with mock.patch.object(D, "snapshot", return_value={}), mock.patch.object(D, "check", full), self.assertRaises(H.NoRoom):
            D.publish(self.run_, "b", "--live")
        self.assertEqual(full.call_count, 1)

    def test_the_second_check_does_not_wait_for_the_claim_of_the_first(self):
        import daytona_publish as D
        with open(os.path.join(self.run_, "jobs.json"), "w") as f: f.write("[]")
        tries = []

        def check(run, bundle, mode, work, mem):
            H.claim(work, 12 * MB, "the packed copy for the check sandbox", 0)                 # the limit holds one copy, not two
            tries.append(work); raise RuntimeError("dt create rc=1")
        with mock.patch.object(D, "snapshot", return_value={}), mock.patch.object(D, "starved", return_value=False), mock.patch.object(D, "check", check):
            self.assertEqual(D.publish(self.run_, "b", "--live"), 1)
        self.assertEqual(len(tries), 2)

    def test_a_publish_step_without_room_keeps_the_build_and_costs_no_try(self):
        import reparse_all as R
        R.D = tempfile.mkdtemp(); jobs = os.path.join(R.D, "1.json"); p = mock.Mock(returncode=4); p.poll.return_value = 4
        with open(jobs + ".preparing", "w") as f: f.write(self.run_)
        for n in ("prepared.json", "jobs.json"): open(os.path.join(self.run_, n), "w").close()
        with mock.patch.object(R, "RUNS", H.RUNS), mock.patch.object(R, "consumer", return_value=p), mock.patch.object(R, "quiet_seconds", return_value=0):
            self.assertEqual(R.publish_slot({"jobs": jobs, "ccns": ["000001"]}, 40, "auto", {}), "no room")
        self.assertEqual(R.checkpoint(), {}); self.assertTrue(os.path.exists(os.path.join(self.run_, "prepared.json")))

    def consume(self, pages, *argv, publish=None, free=100 * H.GIB, cap=8 * H.GIB):
        """The real main() of the consumer; network, build and publish are stubs. -> (exit code, what it said, pages built)"""
        import cloud_consume as C, contextlib, io, tarfile
        S, home, built, say = C.S, tempfile.mkdtemp(), [], io.StringIO()
        for n, o in (("state.json", {"urls": {f"https://h/{c}": {"seen": {"total": t, "head_sha": "a"}} for c, t in pages.items()}}),
                     ("universe.json", {c: {"url": f"https://h/{c}"} for c in pages}), ("changed.json", [{"url": f"https://h/{c}", "ccns": [c]} for c in pages])):
            with open(os.path.join(S, n), "w") as f: json.dump(o, f)
        bundle = os.path.join(home, "b.tgz")
        with tarfile.open(bundle, "w:gz") as tf:
            for n, x in (("hl-fleet/adjudicated_holds.txt", b"999999 x\n"), ("hl-fleet/data/header_aliases.json", b"{}")):
                i = tarfile.TarInfo(n); i.size = len(x); tf.addfile(i, io.BytesIO(x))
        os.makedirs(home + "/.config/hl-cloud")
        with open(home + "/.config/hl-cloud/token", "w") as f: f.write("t")
        index = json.dumps({"hospitals": [{"ccn": c, "name": "X"} for c in pages]}).encode()

        def build(run, batch, *a):
            built.extend(j["ccn"] for j in batch)
            with open(os.path.join(run, "reparse.jsonl"), "w") as f:
                f.writelines(json.dumps({"ccn": j["ccn"], **({"defer": "source does not fit: it has over 1 bytes"} if j["ccn"] in self.stopped else {})}) + "\n" for j in batch)
            return {"lane": "daytona"}

        def done(run, bundle, mode):
            if publish: raise publish
            with open(os.path.join(run, "report.json"), "w") as f: json.dump({"status": "nothing to publish", "ccns": {}}, f)
            return 0
        patches = [mock.patch.object(C.fcntl, "flock"), mock.patch.dict(os.environ, {"HOME": home}), mock.patch.object(C, "RUNS", H.RUNS), mock.patch.object(H, "CAP", cap),
                   mock.patch.object(H, "FLOOR", 10 * H.GIB), mock.patch.object(H.shutil, "disk_usage", lambda p: Usage(0, 0, free)),
                   mock.patch.object(C.sync_state, "sync", lambda: (bundle, "t", "B")), mock.patch.object(C.subprocess, "run", lambda *a, **k: mock.Mock(stdout="hl-ingest B", returncode=0)),
                   mock.patch.object(C.urllib.request, "urlopen", lambda *a, **k: contextlib.closing(io.BytesIO(index))), mock.patch.object(C, "made_with", return_value={}),
                   mock.patch.object(C, "build_batch", build), mock.patch.object(C, "pending_in_r2", return_value=False), mock.patch.object(C, "publisher", lambda *a: done), mock.patch.object(C.r2_cloud, "put", return_value=True),
                   mock.patch.object(C, "denied_pairs", return_value={("999999", "https://x/")}), mock.patch.object(C, "live_urls", lambda b: {j["ccn"]: j["url"] for j in b}),
                   mock.patch.object(sys, "argv", ["c", *argv]), contextlib.redirect_stdout(say), contextlib.redirect_stderr(say)]
        with contextlib.ExitStack() as st:
            for p in patches: st.enter_context(p)
            rc = C.main()
        return rc, say.getvalue(), built
    stopped = ()

    def test_the_consumer_says_which_pages_wait_and_since_when(self):
        import consume
        small, big = {"010001": 10 * MB}, {"010001": 10 * MB, "010002": 2000 * MB}
        note = lambda: H.waits(consume.S).get("")
        H.waiting(consume.S, "", [])
        rc, said, built = self.consume({"010002": 400 * MB}, "--live", free=9 * H.GIB)        # nothing fits: under the floor
        self.assertEqual((rc, built), (0, [])); self.assertIn("1 page(s) wait for room", said); self.assertIn("no room for the smallest", said)
        since = note(); self.assertTrue(since)
        self.assertEqual(self.consume(big, "--live", free=10 * H.GIB + 600 * MB)[2], ["010001"])     # a small page goes on, the large one waits
        self.assertEqual(note(), since)
        self.consume(small, "--live", "--ccns", "010001"); self.assertEqual(note(), since)     # a run for one page says nothing about the rest
        self.consume(small, "--live"); self.assertIsNone(note())
        self.stopped = ("010001",); self.consume(small, "--live"); self.assertTrue(note())     # the download was stopped for room
        self.stopped = (); self.consume({}, "--live"); self.assertIsNone(note())
        self.consume({"010001": 10 * H.GIB}, "--live"); self.assertIsNone(note())              # too large for the build: room would not help

    def test_hl_monitor_reports_a_wait_of_more_than_a_day_by_either_writer(self):
        import monitor as M
        for who in ("", "-reparse"):
            for hours, told in ((23, False), (25, True)):
                d = tempfile.mkdtemp(); H.waiting(d, who, [1], mark=bool(who))
                since = time.strftime("%FT%T+00:00", time.gmtime(time.time() - hours * 3600))
                with open(os.path.join(d, "disk-wait" + who), "w") as f: f.write(" ".join([since, *(map(str, H.me()) if who else ())]))
                seen = mock.Mock(side_effect=SystemExit)
                with mock.patch.object(sys, "argv", ["m", d]), mock.patch.object(M.urllib.request, "urlopen", side_effect=OSError), mock.patch.object(M, "problems", return_value={}), \
                     mock.patch.object(M, "upload_date", return_value=None), mock.patch.object(M, "identity_problems", return_value={}), mock.patch.object(M, "token_problems", return_value={}), mock.patch.object(M, "step", seen), self.assertRaises(SystemExit):
                    M.main()
                self.assertEqual("disk_wait" in seen.call_args[0][0], told)

    def test_the_consumer_waits_for_room_before_it_gives_up(self):
        with mock.patch.object(H, "require", side_effect=lambda *a, **k: None) as asked:
            self.consume({"010002": 400 * MB}, "--live", free=10 * H.GIB + 100 * MB)
        self.assertEqual(asked.call_args_list[0][0][1], H.need_of([{"total": 400 * MB}]))

    def test_a_publish_without_room_is_no_failure_and_the_rerun_keeps_its_build(self):
        import consume
        jobs = os.path.join(tempfile.mkdtemp(), "1.json")
        with open(jobs, "w") as f: json.dump([{"ccn": "010001", "url": "https://h/010001", "total": MB}], f)
        full = H.NoRoom("no room for the checked pages")
        self.assertEqual(self.consume({"010001": MB}, "--live", "--reparse", jobs, publish=full)[0], 4)
        self.assertFalse(os.path.exists(jobs + ".run"))                                        # so reparse_all.py counts no try
        kept = set(os.listdir(H.RUNS)); self.assertGreater(len(kept), 1)
        H.waiting(consume.S, "", []); self.assertEqual(self.consume({"010001": MB}, "--live", publish=full)[0], 0)
        self.assertIn("", H.waits(consume.S))
        self.assertEqual(set(os.listdir(H.RUNS)), kept)                                        # its own folder went, no other
        self.assertFalse(os.path.exists(os.path.join(consume.S, "cloud_inflight.json")))


if __name__ == "__main__":
    unittest.main()
