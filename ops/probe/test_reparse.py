#!/usr/bin/env python3
"""Re-run of live pages: nothing lost, older never accepted, rollback saved first, checkpoint resumes."""
import datetime, hashlib, json, os, sys, tempfile, time, unittest
os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp())
os.environ["HL_REPARSE_STATE"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cloud_consume, mini_consume, reparse_all, reparse_gate as g
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
import hl_r2_guard as guard


def item(desc="Chest x-ray", code="71046", payers=(("A", 50), ("B", 40)), **more):
    rec = {"code": code, "desc": desc, "gross": 100.0, "cash": 80.0, "min": 40.0, "max": 50.0, "pc": len(payers),
           "payers": [{"p": p, "r": r} for p, r in payers]}
    rec.update(more)
    return rec


def page(*items, **more):
    return {"items": list(items), "source_url": "https://x.test/f.csv", "source_updated": "2026-01-01", **more}


class Losses(unittest.TestCase):
    def test_same_and_added_is_no_loss(self):
        self.assertEqual(g.losses(page(item()), page(item(), item("MRI", "70551"))), {})

    def test_every_kind_of_loss_is_named(self):
        old = page(item(), item("MRI", "70551"))
        self.assertIn("services", g.losses(old, page(item())))
        for f in ("gross", "cash", "min", "max"):
            self.assertIn(f, g.losses(page(item()), page(item(**{f: None}))), f)
        self.assertIn("payer_rates", g.losses(page(item()), page(item(payers=(("A", 50),)))))
        self.assertIn("payers", g.losses(page(item()), page(item(payers=(("A", 50), ("C", 40))))))

    def test_split_by_setting_and_displaced_top_five_are_not_losses(self):
        split = page(item(payers=(("A", 50),), s="inp"), item(payers=(("B", 40),), s="out"))
        self.assertEqual(g.losses(page(item()), split), {})
        higher = item(payers=tuple((f"H{i}", 90 + i) for i in range(5)), pc=7)
        self.assertEqual(g.losses(page(item()), page(higher)), {})

    def test_a_sibling_row_never_stands_in(self):
        both = page(item(s="inp"), item(code="999"))
        self.assertIn("codes", g.losses(both, page(item(s="inp"))))
        self.assertIn("setting", g.losses(page(item(s="out")), page(item(s="inp"))))
        self.assertIn("payer_rate_values", g.losses(page(item()), page(item(payers=(("A", 1), ("B", 40))))))

    def test_merged_rows_keep_every_payer_rate(self):
        self.assertIn("payer_rates", g.losses(page(item(lc="1"), item(lc="2")), page(item(lc="1", pc=2))))

    def test_column_headers_shown_as_insurers_are_read_as_insurers(self):
        old = item(payers=(("standard_charge|UHC|Tiered|negotiate", 50), ("median_amount|UHC|Tiered", 9),
                           ("standard_charge|Hawaii Community Health ", 40)), pc=3)
        new = item(payers=(("UHC", 50), ("Hawaii Community Health Alliance", 40)))
        self.assertEqual(g.losses(page(old), page(new)), {})
        self.assertIn("payers", g.losses(page(old), page(item(payers=(("UHC", 50), ("Other", 40))))))

    def test_header_pages_keep_their_rate_count(self):
        head = (("standard_charge|UHC|T|negotiate", 50),)
        self.assertIn("payer_rates", g.losses(page(item(payers=head, pc=30)), page(item(payers=(("UHC", 50),), pc=5))))
        stats = head + (("median_amount|UHC|T", 9),)
        self.assertEqual(g.losses(page(item(payers=stats, pc=12)), page(item(payers=(("UHC", 50),), pc=11))), {})
        self.assertIn("payer_rates", g.losses(page(item(payers=stats, pc=30)), page(item(payers=(("UHC", 50),), pc=5))))

    def test_pieces_of_file_tags_are_not_services(self):
        def piece(text="<Descr>Human Papillomavirus vaccine types 6", **more):    # live on 330047 until 2026-12-31
            none = dict.fromkeys(("gross", "cash", "min", "max"))
            return {**item(text, text, ((text[:40], 11.0),)), **none, **more}
        self.assertEqual(g.losses(page(piece()), page(item())), {})
        self.assertIn("services", g.losses(page(piece(), item("MRI", "70551")), page(item())))
        kept = [piece(gross=5.0), piece(cash=5.0), piece(min=5.0), piece(max=5.0), piece(pc=2), piece(code="86658"),
                piece(desc="Polio titer"), piece(payers=[{"p": "Aetna", "r": 11.0}]), piece(payers=[])]
        kept += [piece(t) for t in ("<b>MRI knee</b>", "<NEW> Patient visit", "<one hour observation", "<50% TOTAL PT")]
        for row in kept:
            self.assertIn("services", g.losses(page(row), page(item())), row)

    def test_changed_description_matches_by_code(self):
        self.assertEqual(g.losses(page(item("Caf\ufffd visit")), page(item("Cafe visit"))), {})


class Gate(unittest.TestCase):
    def run_gate(self, old, new, put_ok=True):
        run, out, saved = tempfile.mkdtemp(), tempfile.mkdtemp(), {}
        os.makedirs(os.path.join(out, "prices"))
        with open(os.path.join(run, "jobs.json"), "w") as f: json.dump([{"ccn": "000001", "why": "reparse"}], f)
        with open(os.path.join(out, "prices", "000001.json"), "w") as f: json.dump(new, f)

        def put(local, key):
            with open(local, "rb") as f: saved[key] = f.read()
            return put_ok
        check = g.wrap(lambda *a: ([], {}), run, "R1", lambda k: (json.dumps(old).encode(), "e"), put, guard, lambda m: None)
        return check(out, {"index": {"000001": {"n": 1}}}, ["000001"])[1], saved

    def test_loss_and_unchanged_are_held_without_a_rollback_write(self):
        holds, saved = self.run_gate(page(item()), page(item(gross=None)))
        self.assertTrue(holds["000001"].startswith("loss: gross")); self.assertEqual(saved, {})
        holds, _ = self.run_gate(page(item(), fetched_at="a"), page(item(), fetched_at="b"))
        self.assertTrue(holds["000001"].startswith("unchanged:"))

    def test_a_page_the_live_guard_would_refuse_is_held_first(self):
        holds, saved = self.run_gate(page(item()), page(item(), item("MRI", "70551"), source_updated="2025-01-01"))
        self.assertIn("guard would refuse", holds["000001"]); self.assertEqual(saved, {})

    def test_gain_saves_the_old_page_first_and_holds_if_it_cannot(self):
        old, new = page(item()), page(item(), item("MRI", "70551"))
        holds, saved = self.run_gate(old, new)
        self.assertEqual(holds, {})
        self.assertEqual(json.loads(saved["_pipeline/cloud/reparse/rollback/R1/000001.json"]), old)
        self.assertIn("rollback", self.run_gate(old, new, put_ok=False)[0]["000001"])


class Dates(unittest.TestCase):
    def validate(self, why, new_date):
        live = {"source_updated": "2026-05-01", "items": [{"gross": 1}]}
        saved = mini_consume.get, mini_consume.raw_over, mini_consume.canonical_stats
        mini_consume.get = lambda p: json.dumps(live).encode()
        mini_consume.raw_over = lambda *a: False
        mini_consume.canonical_stats = lambda p: {"source_updated": new_date, "rows": 1, "priced_share": 1.0}
        try:
            return mini_consume.validate({"ccn": "000001", "why": why}, "/x").get("hold")
        finally:
            mini_consume.get, mini_consume.raw_over, mini_consume.canonical_stats = saved

    def test_equal_date_only_for_a_rerun_and_older_never(self):
        self.assertIsNone(self.validate("reparse", "2026-05-01"))
        self.assertEqual(self.validate("changed", "2026-05-01"), "not newer than live")
        self.assertEqual(self.validate("reparse", "2026-04-30"), "older than live")


class Jobs(unittest.TestCase):
    def test_holds_quarantine_and_denied_pairs_take_nothing(self):
        path = os.path.join(tempfile.mkdtemp(), "j.json")
        ccns = ["000001", "000002", "150042", "050616", "000003"]
        with open(path, "w") as f: json.dump([{"ccn": c, "url": f"https://x.test/{c}"} for c in ccns], f)
        names = {c: c for c in ccns}
        jobs, left = cloud_consume.reparse_jobs(path, {"000002"}, names, {("000003", "https://x.test/000003")})
        self.assertEqual([j["ccn"] for j in jobs], ["000001"]); self.assertEqual(len(left), 4)
        self.assertEqual(cloud_consume.reparse_jobs(path, set(), names, None)[0], [])


class Driver(unittest.TestCase):
    def setUp(self): self.runs, reparse_all.RUNS = reparse_all.RUNS, tempfile.mkdtemp()
    def tearDown(self): reparse_all.RUNS = self.runs

    def test_batches_are_bounded_resume_and_retry_alone(self):
        plan = {c: {"url": c, "total": n} for c, n in (("a", 10), ("b", 20), ("c", 100), ("d", 30))}
        self.assertEqual(reparse_all.next_batch(plan, {}, 40, 60), ["a", "b", "d"])
        done = {c: {"state": "published"} for c in "abd"}
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60), ["c"])
        done["c"] = {"state": "retry", "tries": 1}
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60), ["c"])
        done["c"]["tries"] = reparse_all.MAX_TRIES
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60), [])

    def test_report_of_a_run_becomes_the_checkpoint(self):
        run, jobs = tempfile.mkdtemp(dir=reparse_all.RUNS), os.path.join(tempfile.mkdtemp(), "j.json")
        with open(jobs + ".run", "w") as f: f.write(run)
        with open(os.path.join(run, "report.json"), "w") as f:
            json.dump({"status": "published and verified live", "published": ["1"],
                       "ccns": {"2": {"hold": "loss: gross 1"}, "3": {"skip": "unreadable after 3 methods"},
                                "4": {"hold": "unchanged: same"}, "5": {"defer": "no disk"}}}, f)
        self.assertTrue(reparse_all.settle_batch(jobs, list("12345"), {}))
        self.assertEqual({c: r["state"] for c, r in reparse_all.checkpoint().items() if c in "12345"},
                         {"1": "published", "2": "held", "3": "retry", "4": "unchanged", "5": "retry"})

    def test_a_dead_run_counts_a_try_and_a_later_recovery_is_seen(self):
        run, jobs = tempfile.mkdtemp(dir=reparse_all.RUNS), os.path.join(tempfile.mkdtemp(), "j.json")
        with open(jobs + ".run", "w") as f: f.write(run)
        self.assertFalse(reparse_all.settle_batch(jobs, ["9"], {"9": {"tries": 2}}))
        self.assertEqual(reparse_all.checkpoint()["9"]["state"], "failed")
        with open(os.path.join(run, "report.json"), "w") as f: json.dump({"published": ["9"]}, f)
        reparse_all.reconcile()
        self.assertEqual(reparse_all.checkpoint()["9"]["state"], "published")
        self.assertEqual(reparse_all.classify({"skip": "unreadable after 3 methods: x"}, (), "9")[0], "retry")

    def test_no_batch_starts_just_before_a_consume_tick(self):
        at = lambda h, m: datetime.datetime(2026, 12, 30, h, m, tzinfo=datetime.timezone.utc)
        self.assertGreater(reparse_all.quiet_seconds(at(0, 50)), 600)
        self.assertEqual(reparse_all.quiet_seconds(at(3, 0)), 0)


class FakeProc:
    def __init__(self, act): self.act, self.returncode = act, None
    def poll(self):
        if self.returncode is None: self.returncode = self.act()
        return self.returncode
    wait = poll
    def terminate(self): self.returncode = -15


class Pipeline(unittest.TestCase):
    """reparse_all.run() with a stand-in for cloud_consume.py that follows its file protocol."""
    def setUp(self):
        self.saved = {k: getattr(reparse_all, k) for k in ("D", "RUNS", "consumer", "quiet_seconds", "room_for")}
        reparse_all.D, reparse_all.RUNS = tempfile.mkdtemp(), tempfile.mkdtemp()
        reparse_all.quiet_seconds, reparse_all.room_for = lambda now: 0, lambda *a: True
        self.sleep, reparse_all.time.sleep = reparse_all.time.sleep, lambda s: self.naps.append(s)
        self.naps, self.log, self.locked, self.left, self.broken = [], [], 0, {}, set()
        self.silent, self.empty, self.refuse = set(), set(), []
        reparse_all.consumer = self.consumer
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(12)})

    def tearDown(self):
        reparse_all.time.sleep = self.sleep
        for k, v in self.saved.items(): setattr(reparse_all, k, v)

    def consumer(self, jobs, limit, lane, *mode):
        with open(jobs) as f: ccns = [j["ccn"] for j in json.load(f)]

        def prepare():
            if set(ccns) <= self.empty: self.log.append(("nothing", tuple(ccns))); return 0
            run = tempfile.mkdtemp(dir=reparse_all.RUNS)
            with open(jobs + ".preparing", "w") as f: f.write(run)
            if self.broken & set(ccns): self.log.append(("failed", tuple(ccns))); return 1
            if self.silent & set(ccns):
                if len(ccns) > 1: open(jobs + ".nobuild", "w").close()               # a page alone is counted at once
                self.log.append(("silent", tuple(ccns))); return 1
            with open(os.path.join(run, "prepared.json"), "w") as f: json.dump({}, f)
            self.log.append(("prepared", tuple(ccns))); return 0

        def publish():
            if self.locked: self.locked -= 1; return 0
            if self.refuse: self.log.append(("refused", tuple(ccns))); return self.refuse.pop(0)
            self.assertIn("--live", mode)
            left = {c: w for c, w in self.left.items() if c in ccns}
            with open(jobs + ".left", "w") as f: json.dump(left, f)
            with open(jobs + ".run", "w") as f: f.write(mode[1])
            out = [c for c in ccns if c not in left and c not in self.empty]         # a mixed batch goes on without them
            with open(os.path.join(mode[1], "report.json"), "w") as f: json.dump({"status": "ok", "published": out, "ccns": {c: {} for c in out}}, f)
            self.log.append(("published", tuple(ccns))); return 0
        return FakeProc(prepare if mode == ("--prepare",) else publish)

    def test_every_page_is_published_once_and_batches_are_built_ahead(self):
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        out = [c for kind, ccns in self.log if kind == "published" for c in ccns]
        self.assertEqual(sorted(out), sorted(reparse_all.read("plan.json", {})))
        kinds = [k for k, _ in self.log]
        self.assertEqual(kinds[:2], ["prepared", "prepared"])                        # the second is built before the first publishes
        for i, (kind, ccns) in enumerate(self.log):
            if kind == "published": self.assertIn(("prepared", ccns), self.log[:i])
        self.assertEqual({r["state"] for r in reparse_all.checkpoint().values()}, {"published"})

    def test_a_held_lock_keeps_the_built_batch_and_records_nothing(self):
        self.locked, self.left = 2, {"000000": "moved: https://x.test/new"}
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(self.naps.count(60), 2)
        self.assertEqual(sum(1 for k, c in self.log if k == "prepared" and "000001" in c), 1)

    def test_a_moved_page_is_run_again_from_its_new_file(self):
        self.left = {"000000": "moved: https://x.test/new"}
        reparse_all.publish_slot({"jobs": self.built(["000000", "000001"]), "ccns": ["000000", "000001"], "proc": None}, 40, "auto", {})
        self.assertEqual(reparse_all.read("plan.json", {})["000000"]["url"], "https://x.test/new")
        done = reparse_all.checkpoint()
        self.assertEqual((done["000000"]["state"], done["000001"]["state"]), ("retry", "published"))

    def built(self, ccns):
        jobs = os.path.join(reparse_all.D, "1.json")
        with open(jobs, "w") as f: json.dump([{"ccn": c} for c in ccns], f)
        self.consumer(jobs, 40, "auto", "--prepare").wait()
        return jobs

    def test_a_restart_keeps_a_built_batch_and_drops_a_half_built_one(self):
        jobs, half = self.built(["000000"]), tempfile.mkdtemp(dir=reparse_all.RUNS)
        with open(jobs + "2.preparing", "w") as f: f.write(half)
        reparse_all.write("preparing.json", [{"jobs": jobs, "ccns": ["000000"]}, {"jobs": jobs + "2", "ccns": ["000001"]}])
        reparse_all.write("inflight.json", {"jobs": jobs, "ccns": ["000000"]})      # killed before the consumer began
        self.log.clear()
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertFalse(os.path.exists(half))
        self.assertEqual(sum("000000" in c for k, c in self.log), 1)                 # published, not built again
        self.assertEqual(sum("000001" in c for k, c in self.log), 2)

    def test_discard_never_leaves_the_runs_folder(self):
        outside, jobs = tempfile.mkdtemp(), os.path.join(reparse_all.D, "9.json")
        with open(jobs + ".preparing", "w") as f: f.write(outside)
        reparse_all.discard({"jobs": jobs})
        self.assertTrue(os.path.isdir(outside))

    def count(self, kind, ccn): return sum(k == kind and ccn in c for k, c in self.log)

    def test_a_page_that_breaks_its_batch_ends_failed_and_the_rest_are_published(self):
        self.broken = {"000003"}
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        done = reparse_all.checkpoint()
        self.assertEqual({c for c, r in done.items() if r["state"] != "published"}, {"000003"})
        self.assertEqual(done["000003"]["state"], "failed")
        self.assertEqual(self.count("failed", "000003"), reparse_all.MAX_TRIES)

    def test_when_every_build_fails_the_run_stops(self):
        self.broken = set(reparse_all.read("plan.json", {}))
        self.assertEqual(reparse_all.run(40, "auto"), 1)
        self.assertNotIn("published", {r["state"] for r in reparse_all.checkpoint().values()})

    def test_no_sandbox_is_not_held_against_a_page_while_nothing_builds(self):
        self.silent = set(reparse_all.read("plan.json", {}))
        self.assertEqual(reparse_all.run(40, "auto"), 1)
        self.assertEqual(reparse_all.checkpoint(), {})
        self.assertEqual(len(os.listdir(reparse_all.RUNS)), len(reparse_all.read("preparing.json", [])))     # settled ones are gone

    def test_a_batch_that_never_gets_a_sandbox_while_others_do_is_counted(self):
        self.silent = {"000003"}
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        done = reparse_all.checkpoint()
        self.assertEqual(done.pop("000003")["state"], "failed")
        self.assertEqual({r["state"] for r in done.values()}, {"published"})

    def test_a_failed_publish_step_keeps_the_build_and_counts_no_try(self):
        self.refuse = [1, 1]
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual({self.count("prepared", c) for c in reparse_all.checkpoint()}, {1})
        self.assertEqual({r.get("tries", 1) for r in reparse_all.checkpoint().values()}, {1})

    def test_a_refused_build_is_made_again_and_counts_no_try(self):
        self.refuse = [reparse_all.STALE]
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(self.naps, [])
        again = next(c for k, c in self.log if k == "refused")
        self.assertEqual([self.count("prepared", c) for c in again], [2] * len(again))
        self.assertEqual({r["state"] for r in reparse_all.checkpoint().values()}, {"published"})

    def test_a_published_build_is_never_published_again_after_a_kill(self):
        jobs = self.built(["000000"])
        self.consumer(jobs, 40, "auto", "--prepared", reparse_all.path_in(jobs + ".preparing"), "--live").wait()
        reparse_all.write("preparing.json", [{"jobs": jobs, "ccns": ["000000"]}])    # killed before the slot list was saved
        reparse_all.write("inflight.json", {"jobs": jobs, "ccns": ["000000"]})
        self.assertIsNone(reparse_all.ready({"jobs": jobs}))
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(self.count("published", "000000"), 1)

    def test_the_slot_leaves_the_list_before_its_batch_leaves_inflight(self):
        seen, remove = [], os.remove
        def watched(path):
            if path.endswith("inflight.json"): seen.append([s["jobs"] for s in reparse_all.read("preparing.json", [])])
            remove(path)
        jobs = self.built(["000000"])
        reparse_all.write("preparing.json", [{"jobs": jobs, "ccns": ["000000"]}])
        reparse_all.os.remove = watched
        try: reparse_all.run(40, "auto")
        finally: reparse_all.os.remove = remove
        self.assertTrue(seen); self.assertNotIn(jobs, seen[0])

    def published(self, ccns):
        """A batch the consumer published; prebuilt/ is there and inflight.json names it."""
        jobs = self.built(ccns); run = reparse_all.path_in(jobs + ".preparing")
        os.makedirs(os.path.join(run, "prebuilt"))
        self.consumer(jobs, 40, "auto", "--prepared", run, "--live").wait()
        reparse_all.write("inflight.json", {"jobs": jobs, "ccns": ccns})
        return jobs, run

    def test_pages_stay_until_the_consumer_has_stored_them(self):
        for pending in (True, False):
            jobs, run = self.published(["000000"])
            old, reparse_all.consume.load = reparse_all.consume.load, lambda name, default: {"run": run} if pending else default
            try: self.assertTrue(reparse_all.settle_batch(jobs, ["000000"], {}))
            finally: reparse_all.consume.load = old
            self.assertEqual(os.path.isdir(os.path.join(run, "prebuilt")), pending)

    def test_a_batch_the_consumer_takes_nothing_from_ends(self):
        self.empty = {"000003"}
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(reparse_all.checkpoint()["000003"]["state"], "failed")

    def test_an_empty_run_file_deletes_nothing(self):
        here, cwd = tempfile.mkdtemp(), os.getcwd()
        os.makedirs(os.path.join(here, "src")); jobs = os.path.join(reparse_all.D, "8.json"); open(jobs + ".run", "w").close()
        os.chdir(here)
        try: self.assertFalse(reparse_all.settle_batch(jobs, ["000000"], {}))
        finally: os.chdir(cwd)
        self.assertTrue(os.path.isdir(os.path.join(here, "src")))

    def test_a_kill_while_recording_counts_one_try(self):
        jobs, run = self.published(["000000"]); os.remove(os.path.join(run, "report.json"))
        for _ in range(2): reparse_all.settle_batch(jobs, ["000000"], reparse_all.checkpoint())
        self.assertEqual(reparse_all.checkpoint()["000000"]["tries"], 1)

    def test_a_kill_after_a_left_out_page_was_recorded_keeps_its_record(self):
        jobs, run = self.published(["000000", "000001"]); done = {}
        slot = {"jobs": jobs, "ccns": ["000000", "000001"]}
        reparse_all.settle_batch(jobs, ["000001"], done)
        reparse_all.finish_slot(slot, done, {"000000": "on the holds list"}, 0, 0)
        before = reparse_all.checkpoint()
        reparse_all.settle_batch(jobs, slot["ccns"], reparse_all.checkpoint())       # the restart settles the whole batch
        self.assertEqual(reparse_all.checkpoint(), before)
        self.assertEqual(before["000000"]["state"], "held")

    def test_requeued_pages_run_again_together_with_all_their_tries(self):
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        reparse_all.mark("000002", "failed", "x", tries=3)
        reparse_all.write("preparing.json", [{"jobs": "j", "ccns": ["000004"]}])
        with open(os.path.join(reparse_all.D, "again.txt"), "w") as f: f.write("000001\n000002 000001 000004 150042 999999\n")
        queued, out = reparse_all.requeue(os.path.join(reparse_all.D, "again.txt"), "parser fix")
        self.assertEqual(queued, ["000001", "000002"])
        self.assertEqual(set(out), {"000004", "150042", "999999"})
        done = reparse_all.checkpoint()
        self.assertEqual(reparse_all.next_batch(reparse_all.read("plan.json", {}), done, 40, 10 ** 12), ["000001", "000002"])
        self.log.clear(); reparse_all.write("preparing.json", [])
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual([c for k, c in self.log if k == "published"], [("000001", "000002")])

    def test_stop_lets_a_build_under_way_finish_for_the_next_start(self):
        started = []
        def consumer(jobs, limit, lane, *mode):
            p = self.consumer(jobs, limit, lane, *mode); started.append(p); p.poll = lambda: None
            open(os.path.join(reparse_all.D, "STOP"), "w").close(); p.terminate = lambda: self.fail("a build was stopped midway")
            return p
        reparse_all.consumer = consumer
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual([p.returncode for p in started], [0] * len(started))
        self.assertTrue(all(reparse_all.ready(s) for s in reparse_all.read("preparing.json", [])))


class Prepared(unittest.TestCase):
    def test_unreadable_pages_are_retried_together_and_busy_pages_never_picked(self):
        plan = {c: {"url": c, "total": 10} for c in "abcd"}
        done = {"a": {"state": "retry", "tries": 1, "why": "unreadable after 3 methods: x"},
                "b": {"state": "retry", "tries": 1, "why": "unreadable after 3 methods: y"},
                "c": {"state": "retry", "tries": 1, "why": "batch did not finish: z"}}
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60), ["d"])
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60, {"d"}), ["a", "b"])
        self.assertEqual(reparse_all.next_batch(plan, done, 40, 60, set("abd")), ["c"])

    def test_a_page_moved_to_another_file_is_not_put_back(self):
        jobs = [{"ccn": c, "url": f"https://x.test/{c}"} for c in "123"]
        keep, left = cloud_consume.not_moved(jobs, {"1": "https://x.test/1", "2": "https://x.test/other"})
        self.assertEqual([j["ccn"] for j in keep], ["1"])
        self.assertEqual(left, {"2": "moved: https://x.test/other", "3": "live link unreadable"})

    def test_a_prepared_run_is_checked_again_before_it_publishes(self):
        run, alias = tempfile.mkdtemp(), b"{}"
        batch = [{"ccn": c, "url": f"https://x.test/{c}", "name": c, "why": "reparse"} for c in "123"]
        with open(os.path.join(run, "prepared.json"), "w") as f:
            json.dump({"batch": batch, "timing": {"lane": "daytona"}, "at": time.time(), "made_with": cloud_consume.made_with("B", alias)}, f)
        wanted = [{**batch[0], "floor": "2026-01-01"}, {**batch[1], "url": "https://x.test/new"}]     # 3 is held or denied now
        got, _ = cloud_consume.take_prepared(run, wanted, alias, "B")
        self.assertEqual([(j["ccn"], j["floor"]) for j in got], [("1", "2026-01-01")])
        with open(os.path.join(run, "jobs.json")) as f: self.assertEqual(json.load(f), got)
        for a, b in ((alias, "C"), (b"{1}", "B")):
            with self.assertRaises(cloud_consume.StaleBuild): cloud_consume.take_prepared(run, wanted, a, b)
        for name, fake in (("build_code", lambda: "older page code"), ("MAX_AGE_S", -1)):
            old = getattr(cloud_consume, name); setattr(cloud_consume, name, fake)
            try:
                with self.assertRaises(cloud_consume.StaleBuild): cloud_consume.take_prepared(run, wanted, alias, "B")
            finally: setattr(cloud_consume, name, old)
        with open(os.path.join(run, "prepared.json")) as f: good = f.read()
        for bad in ("", "[]", "{}", json.dumps({**json.loads(good), "at": None})):
            with open(os.path.join(run, "prepared.json"), "w") as f: f.write(bad)
            with self.assertRaises(cloud_consume.StaleBuild): cloud_consume.take_prepared(run, wanted, alias, "B")
        with open(os.path.join(run, "prepared.json"), "w") as f: f.write(good)
        open(os.path.join(run, "report.json"), "w").close()                          # published before
        with self.assertRaises(cloud_consume.StaleBuild): cloud_consume.take_prepared(run, wanted, alias, "B")

    def test_the_page_code_hash_covers_every_script_that_builds_a_page(self):
        read, opened = open, []
        cloud_consume.open = lambda p, *a, **k: (opened.append(os.path.basename(p)), read(p, *a, **k))[1]
        try: cloud_consume.build_code()
        finally: del cloud_consume.open
        for n in ("slim_parsed.py", "slim_kernel.py", "canonical_stream.py", "site_data_metrics.py", "reparse.py", "normhash.py", "preslim.py"):
            self.assertIn(n, opened)
        self.assertEqual(reparse_all.STALE, cloud_consume.STALE)

    def test_prepare_never_goes_with_live(self):
        for args in (["--prepare"], ["--reparse", "x", "--prepare", "--live"], ["--prepared", "r"]):
            argv, sys.argv = sys.argv, ["cloud_consume.py", *args]
            try:
                with self.assertRaises(SystemExit) as e: cloud_consume.main()
                self.assertIn("--prepare", str(e.exception))
            finally: sys.argv = argv


if __name__ == "__main__":
    unittest.main()
