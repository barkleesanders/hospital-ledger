#!/usr/bin/env python3
"""Re-run of live pages: nothing lost, older never accepted, rollback saved first, checkpoint resumes."""
import datetime, json, os, sys, tempfile, unittest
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
        run, jobs = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "j.json")
        with open(jobs + ".run", "w") as f: f.write(run)
        with open(os.path.join(run, "report.json"), "w") as f:
            json.dump({"status": "published and verified live", "published": ["1"],
                       "ccns": {"2": {"hold": "loss: gross 1"}, "3": {"skip": "unreadable after 3 methods"},
                                "4": {"hold": "unchanged: same"}, "5": {"defer": "no disk"}}}, f)
        self.assertTrue(reparse_all.settle_batch(jobs, list("12345"), {}))
        self.assertEqual({c: r["state"] for c, r in reparse_all.checkpoint().items() if c in "12345"},
                         {"1": "published", "2": "held", "3": "retry", "4": "unchanged", "5": "retry"})

    def test_a_dead_run_counts_a_try_and_a_later_recovery_is_seen(self):
        run, jobs = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "j.json")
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


if __name__ == "__main__":
    unittest.main()
