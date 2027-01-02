#!/usr/bin/env python3
"""Re-run of live pages: nothing lost, older never accepted, rollback saved first, checkpoint resumes."""
import datetime, gzip, hashlib, io, json, os, sys, tempfile, time, unittest, unittest.mock
os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp())
os.environ["HL_REPARSE_STATE"] = tempfile.mkdtemp()
os.environ.update(HL_DISK_ROOTS=tempfile.mkdtemp(), HL_DISK_BOOK=os.path.join(tempfile.mkdtemp(), "claims.json"), HL_DISK_WAIT_S="0")      # not this host's disk
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import random
import cloud_consume, mini_consume, reparse, reparse_all, reparse_gate as g, source_check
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
        top = tuple((f"H{i}", 90 + i) for i in range(5))
        build = lambda *low: lambda: [item(payers=top + low)]
        self.assertEqual(g.losses(page(item()), page(item(payers=top, pc=7)), build(("A", 50), ("B", 40))), {})
        # five higher rates do not excuse a payer that is not in the build, or is there with another rate
        self.assertIn("payers", g.losses(page(item()), page(item(payers=top, pc=7)), build(("A", 50), ("C", 40))))
        self.assertIn("payer_rate_values", g.losses(page(item()), page(item(payers=top, pc=7)), build(("A", 50), ("B", 41))))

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
        # how many of the 12 were statistics cannot be told from the page: held, unless the file was checked
        self.assertIn("payer_rates", g.losses(page(item(payers=stats, pc=12)), page(item(payers=(("UHC", 50),), pc=11))))
        self.assertEqual(g.losses(page(item(payers=stats, pc=12)), page(item(payers=(("UHC", 50),), pc=11)), proven=True), {})
        self.assertIn("payer_rates", g.losses(page(item(payers=stats, pc=30)), page(item(payers=(("UHC", 50),), pc=5))))

    def test_statistics_counted_as_rates_are_not_lost_rates(self):
        head, median = ("standard_charge|UHC|T|negotiate", 50), ("median_amount|UHC|T", 9)
        now = page(item(payers=(("UHC", 50),)))
        self.assertEqual(g.losses(page(item(payers=(head, median))), now), {})
        self.assertIn("payer_rates", g.losses(page(item(payers=(head, ("standard_charge|UHC|U|negotiate", 50), median))), now))
        four = tuple((f"{n}|UHC|T", 9) for n in ("median_amount", "10th_percentile", "90th_percentile", "count"))
        self.assertEqual(g.losses(page(item(payers=(head,) + four)), now), {})
        # a long row's count stands, with or without a statistics column somewhere on the page
        self.assertIn("payer_rates", g.losses(page(item(payers=(head,), pc=6)), page(item(payers=(("UHC", 50),), pc=5))))

    def test_a_row_of_statistics_only_is_put_aside_while_its_service_stays(self):
        none = dict.fromkeys(g.PRICES)
        row = {**item("MRI", "70551", (("median_amount|UHC|T", 9), ("10th_percentile|UHC|T", 5)), s="inp"), **none}
        stays = page(item("MRI", "70551", s="out"))
        self.assertEqual(g.losses(page(row), stays), {})
        self.assertIn("services", g.losses(page(row), page(item())))       # the median was all the page had for it
        for kept in ({**row, "gross": 5.0}, {**row, "min": 5.0}, {**row, "pc": 3}, {**row, "payers": []},
                     {**row, "payers": row["payers"] + [{"p": "standard_charge|UHC|T|negotiate", "r": 9}], "pc": 3}):
            self.assertNotEqual(g.losses(page(kept), stays), {}, kept)

    def test_a_price_read_as_the_code_is_not_a_lost_code(self):
        def row(code="90_91", gross=9091.0, **more):
            return {**item("MRI", code, ()), **dict.fromkeys(g.PRICES), "gross": gross, **more}
        now = page(item("MRI", "70551", gross=9091.0), item("MRI", "70551", gross=125.5))
        for old in (row(), row("125.50", 125.5), row("12550", 125.5)):
            self.assertEqual(g.losses(page(old), now), {}, old)
        for old in (row("70552"), row(gross=9092.0), row(cash=5.0), row(pc=1), row("A9091"), row("80", 80.0)):
            self.assertIn("codes", g.losses(page(old), now), old)
        self.assertIn("services", g.losses(page(row(desc="CT head")), now))
        self.assertIn("services", g.losses(page(row(desc="")), now))

    def test_a_description_in_place_of_the_code_is_no_code(self):
        long = "Room and board, semi-private, two beds, general medicine floor"
        now = page(item(long, "0120"))
        self.assertEqual(g.losses(page(item(long, long[:48])), now), {})
        self.assertIn("codes", g.losses(page(item(long, long[:47])), now))
        self.assertIn("payer_rates", g.losses(page(item(long, long[:48], pc=3)), now))
        self.assertIn("services", g.losses(page(item("MRI", "MRI")), now))
        self.assertIn("codes", g.losses(page(item("10045", "10045")), page(item("10045", "99213"))))

    TOP5 = (("Aetna PPO", 900), ("BCBS HMO", 800), ("Cigna", 700), ("Humana", 600), ("UHC", 500))

    def test_losses_the_review_of_a94d585_hid(self):
        """Every pair of work/REVIEW-loss-gate.md (2026-12-31), with a proven build too where the build itself shows the loss."""
        A, others = self.TOP5, tuple((f"P{n}", 600 + n) for n in range(5))
        mri = lambda pay, **k: item("MRI BRAIN", "70551", pay, **k)
        two = (("Aetna", 900), ("UHC", 500))
        low = tuple((f"Medicaid {n}", 100 + n) for n in range(5))
        pairs = {
            "6 inpatient rates; 5 and an unrelated outpatient one": (mri(A, pc=6, s="inp"), (mri(A, s="inp"), mri((("Tricare", 70),), s="out"))),
            "the same, facility and professional": (mri(A, pc=6, bc="facility"), (mri(A, bc="facility"), mri((("Tricare", 70),), bc="professional"))),
            "the same, no setting on the old page": (mri(A, pc=6), (mri(A[:4], s="inp"), mri((("Tricare", 70),), s="out"))),
            "10 inpatient rates; 5 and 5 of other payers": (mri(A, pc=10, s="inp"), (mri(A, s="inp"), mri(low, s="out"))),
            "UHC gone, five higher outpatient payers": (mri(two, s="inp"), (mri(two[:1], s="inp"), mri(others, s="out"))),
            "charge number 1 loses all, number 2 gains": (mri(A[:3], s="inp", lc="1"), (mri((), s="inp", lc="1"), mri(A[:3], s="inp", lc="2"), mri(A[:3], s="out", lc="2"))),
            "price is the code, other price now": (item("SUPPLY KIT", "125.50", (), gross=125.5, cash=None, min=None, max=None), (item("SUPPLY KIT", "270", (), gross=80.0),)),
            "charge number 1250 at 1250": (item("BED ICU", "1250", (), gross=1250.0, cash=None, min=None, max=None), (item("BED ICU", "1300", (), gross=1300.0),)),
            "no description, code 450 at 450": (item("", "450", (), gross=450.0, cash=None, min=None, max=None), (item("X", "270", ()),)),
            "no code; both payers gone": (item("ROOM", "ROOM", two), (item("ROOM", "0120", tuple((f"X{n}", 2000 + n) for n in range(5))),)),
            "digits that are the code": (item("10045", "10045"), (item("10045", "99213"),)),
            "10 real rates, 5 now; a median on another row": (item("CT", "70450", tuple((f"standard_charge|{p}", r) for p, r in A), pc=10), (item("CT", "70450", A),)),
        }
        for name, (old, new) in pairs.items():
            self.assertNotEqual(g.losses(page(old), page(*new)), {}, name)
        median = item("MRI", "70551", (("median_amount|UHC|T", 9),))
        old, new = pairs["10 real rates, 5 now; a median on another row"]
        self.assertIn("payer_rates", g.losses(page(old, median), page(*new, item("MRI", "70551"))))
        for name in ("UHC gone, five higher outpatient payers", "charge number 1 loses all, number 2 gains", "price is the code, other price now",
                     "charge number 1250 at 1250", "no description, code 450 at 450", "no code; both payers gone", "digits that are the code"):
            old, new = pairs[name]
            self.assertNotEqual(g.losses(page(old), page(*new), proven=True), {}, name)

    def test_real_rows_of_180016_and_440029_hold_when_their_dollar_rates_go(self):
        none = dict.fromkeys(g.PRICES)
        flu = {**item("Iiv no prsv increased ag im", "90662", (("median_amount|Passport|Medicare Advantag", 161.63), ("median_amount|Cigna|Commercial", 160.72),
               ("median_amount|Humana|PPO/HMO Medicare Ad", 159.68), ("median_amount|Anthem|Medicare Advantage", 159.04),
               ("median_amount|Key Benefit Administrators", 156.81)), pc=8, bc="facility", s="out"), **none}
        fluzone = {**item("Fluzone vacc 3 yrs & > im", "Q2038", (("median_amount|Cigna|Open Access Plus/HMO", 283.79), ("median_amount|Humana|Medicare Advantage", 282.08),
                   ("median_amount|Aetna|Medicare Advantage", 221.32), ("median_amount|BlueAdvantage|Medicare Adv", 220.78), ("median_amount|Cigna|Local Plus", 220.78)),
                   pc=10, bc="facility", s="out"), **none}
        now = {**item("Fluzone vacc 3 yrs & > im", "Q2038", (("Humana", 24.88), ("United", 6.02)), min=6.02, max=24.88, bc="facility", s="out"), "gross": None, "cash": None}
        for row in (flu, fluzone):
            for proven in (False, True):
                self.assertIn("services", g.losses(page(row, item()), page(item()), proven=proven))
        self.assertIn("payer_rates", g.losses(page(fluzone), page(now)))           # 10 counted, 2 there: only the file can tell
        self.assertEqual(g.losses(page(fluzone), page(now), proven=True), {})

    def test_a_rate_below_the_top_five_is_looked_for_in_the_build(self):
        """030115, LIFILEUCEL: the page said inpatient; the file has Aetna 1,567,608.50 as an outpatient rate."""
        name, more = "LIFILEUCEL TIL/DOSE 7.5B-72B SNIJ", {"gross": 3141500.0, "cash": None, "min": None, "max": None}
        old = page(item(name, "6883060", (("Arizona Medical Network", 2019984.5), ("Aetna", 1611589.5), ("Aetna", 1567608.5)), s="inp", **more))
        inp, high = (("Quiktrip", 1680702.5), ("Aetna", 1611589.5)), (("Arizona Medical Network", 2019984.5),) + tuple((f"P{n}", 1700000 + n) for n in range(4))
        lc = {"lc": "6883060", **more}
        new = page(item(name, "J9999", inp, s="inp", **lc), item(name, "J9999", high, s="out", pc=6, **lc))
        build = lambda *hidden: lambda: [item(name, "J9999", inp, s="inp", **lc), item(name, "J9999", high + hidden, s="out", **lc)]
        full = build(("Aetna", 1567608.5))
        self.assertEqual(g.losses(old, new, full, proven=True), {})
        self.assertIn("payer_rate_values", g.losses(old, new, build(), proven=True))              # dropped from the build
        self.assertIn("payer_rate_values", g.losses(old, new, full))                              # another setting's rate, not proven
        other = lambda: [{**i, "lc": "7"} if i["s"] == "out" else i for i in full()]
        self.assertIn("payer_rate_values", g.losses(old, new, other, proven=True))                # another charge number's rate

    def test_one_description_on_many_rows_is_looked_up_by_code(self):
        """060011: 54,065 rows named "Ambulatory Surgery Groups - CPT/HCPCS". The work grows with the rows, not with their square."""
        n, name = 400, "Ambulatory Surgery Groups - CPT/HCPCS"
        top = tuple((f"H{i}", 90 + i) for i in range(5))
        rows = lambda pay, **k: [item(name, str(10000 + i), pay, **k) for i in range(n)]
        full = rows(top + (("A", 50), ("B", 40)))
        with unittest.mock.patch.object(g, "_codes", wraps=g._codes) as codes, unittest.mock.patch.object(g, "_label", wraps=g._label) as label:
            self.assertEqual(g.losses(page(*rows((("A", 50), ("B", 40)), s="inp")), page(*rows(top, pc=7, s="inp")), lambda: full), {})
            self.assertLess(codes.call_count, 20 * n); self.assertLess(label.call_count, 40 * n)
        lost = g.losses(page(*rows((("A", 50), ("B", 40)))), page(*rows(top, pc=7)), lambda: full[:-1] + [item(name, str(10000 + n - 1), top + (("B", 40),))])
        self.assertEqual(lost, {"payers": (1, f"{10000 + n - 1} {name[:40]}: A 50")})

    def test_capitals_in_a_setting_or_billing_class_are_no_difference(self):
        """281365, code 74178: the list-price row says "facility", the payer row "Facility"."""
        old = page(item(bc="facility", s="out"))
        for bc, s in (("Facility", "out"), ("FACILITY", "Out")):
            self.assertEqual(g.losses(old, page(item(bc=bc, s=s), item(bc="professional", s=s, gross=7.0))), {})
            self.assertEqual(g.losses(page(item(bc=bc, s=s)), old), {})
        parts = page(item(bc="facility", payers=(), gross=5573.85), item(bc="Facility", gross=None, max=3198.7))
        self.assertEqual(g.losses(page(item(bc="facility", gross=5573.85, max=3198.7)), parts), {})
        self.assertIn("billing_class", g.losses(old, page(item(bc="Professional", s="out"))))
        top = tuple((f"H{i}", 90 + i) for i in range(5))
        full = lambda bc: lambda: [item(bc=bc, payers=top + (("A", 50), ("B", 40)))]
        self.assertEqual(g.losses(page(item(bc="facility")), page(item(bc="Facility", payers=top, pc=7)), full("Facility")), {})
        self.assertIn("payers", g.losses(page(item(bc="facility")), page(item(bc="Facility", payers=top, pc=7)), lambda: [item(bc="Facility", payers=top), *full("Professional")()]))

    def test_a_proven_build_clears_old_labels_and_counts_but_no_price(self):
        both = (("A", 50), ("B", 40), ("C", 30))
        old, split = page(item(payers=both, pc=9, s="inp")), page(item(payers=both[:2], s="inp"), item(payers=both[2:], s="out"))
        self.assertEqual(g.losses(old, split, proven=True), {})
        self.assertIn("payers", g.losses(old, split))
        self.assertIn("payers", g.losses(old, page(item(payers=both[:2], s="inp"), item(payers=(("D", 30),), s="out")), proven=True))
        self.assertIn("payers", g.losses(old, page(item(payers=both[:2], s="inp"), item(payers=(("C", 31),), s="out")), proven=True))
        self.assertIn("gross", g.losses(page(item(payers=both, s="inp", gross=9.0)), page(item(payers=both, s="inp", gross=8.0), item(payers=both, s="out", gross=9.0)), proven=True))
        # two rows merged into one must still hold the rates of both
        self.assertIn("payer_rates", g.losses(page(item(pc=3, s="inp"), item(pc=3, s="out")), page(item(pc=3))))
        # shown under both settings, now there once: one of the two is gone
        twice = page(item(payers=both, s="inp"), item(payers=both, s="out"))
        self.assertIn("payers", g.losses(twice, split, proven=True))

    def test_only_an_ok_check_on_the_same_file_counts_as_proof(self):
        both = (("A", 50), ("B", 40), ("C", 30))
        old, new = page(item(payers=both, s="inp")), page(item(payers=both[:2], s="inp"), item(payers=both[2:], s="out"))
        judge = lambda o, n, c: g.judge("000001", json.dumps(o).encode(), json.dumps(n).encode(), None, c)
        self.assertIsNone(judge(old, new, {"ok": True}))
        for checked in (None, {}, {"ok": False}, {"ok": "yes"}):
            self.assertIn("loss", judge(old, new, checked))
        self.assertIn("loss", judge(old, {**new, "source_updated": "2026-02-01"}, {"ok": True}))
        undated = {**old, "source_updated": None}
        self.assertIsNone(judge({**undated, "fetched_at": "2026-05-01T00:00:00Z"}, new, {"ok": True}))
        self.assertIn("loss", judge({**undated, "fetched_at": "2025-05-01T00:00:00Z"}, new, {"ok": True}))
        self.assertIn("loss", judge(undated, new, {"ok": True}))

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
    def run_gate(self, old, new, put_ok=True, canonical=None, checked=None):
        run, out, saved = tempfile.mkdtemp(), tempfile.mkdtemp(), {}
        os.makedirs(os.path.join(out, "prices"))
        with open(os.path.join(run, "jobs.json"), "w") as f: json.dump([{"ccn": "000001", "why": "reparse"}], f)
        with open(os.path.join(out, "prices", "000001.json"), "w") as f: json.dump(new, f)

        if canonical:
            os.makedirs(os.path.join(run, "out"))
            with gzip.open(os.path.join(run, "out", "000001.json.gz"), "wt") as f: json.dump(canonical, f)
        with open(os.path.join(run, "reparse.jsonl"), "w") as f: f.write(json.dumps({"ccn": "000001", "source_check": checked}) + "\n")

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

    def test_the_check_reads_the_whole_build_and_the_source_check_of_the_run(self):
        top = [{"payer": f"H{i}", "rate_dollar": 90 + i} for i in range(5)]
        now = page(item(payers=tuple((p["payer"], p["rate_dollar"]) for p in top), pc=7))
        canonical = lambda *low: {"ccn": "000001", "items": [{"code": "71046", "local_code": "9", "description": "Chest x-ray", "setting": None,
                                  "payer_rates": top + [{"payer": p, "rate_dollar": r} for p, r in low]}]}
        self.assertEqual(self.run_gate(page(item()), now, canonical=canonical(("A", 50), ("B", 40)))[0], {})
        self.assertIn("payers", self.run_gate(page(item()), now, canonical=canonical(("A", 50)))[0]["000001"])
        self.assertIn("could not judge", self.run_gate(page(item()), now)[0]["000001"])      # no build at hand: held
        old = page(item(pc=9))
        self.assertIn("payer_rates", self.run_gate(old, page(item(), item("MRI", "70551")))[0]["000001"])
        self.assertEqual(self.run_gate(old, page(item(), item("MRI", "70551")), checked={"ok": True})[0], {})

    def test_a_page_the_live_guard_would_refuse_is_held_first(self):
        holds, saved = self.run_gate(page(item()), page(item(), item("MRI", "70551"), source_updated="2025-01-01"))
        self.assertIn("guard would refuse", holds["000001"]); self.assertEqual(saved, {})

    def test_gain_saves_the_old_page_first_and_holds_if_it_cannot(self):
        old, new = page(item()), page(item(), item("MRI", "70551"))
        holds, saved = self.run_gate(old, new)
        self.assertEqual(holds, {})
        self.assertEqual(json.loads(saved["_pipeline/cloud/reparse/rollback/R1/000001.json"]), old)
        self.assertIn("rollback", self.run_gate(old, new, put_ok=False)[0]["000001"])


class LargeServices(unittest.TestCase):
    """6,225 rows of one service (180138) kept the check busy for hours: every rate was searched for in every row."""
    def rows(self, n, lc=True):
        return [{"code": "C1713", "desc": "ANCHOR/SCREW", "gross": 100.0 + k, "pc": 5, "s": "out", "payers": [{"p": f"Payer {j}", "r": 50.0 + k + j / 10} for j in range(5)],
                 **({"lc": f"C{k}"} if lc else {})} for k in range(n)]

    def test_work_grows_with_the_rows_not_their_square(self):
        def calls(n, lc):
            old, new, seen, text = self.rows(n, lc), self.rows(n), [0], g._text
            def counted(s): seen[0] += 1; return text(s)
            with unittest.mock.patch.object(g, "_text", counted): self.assertEqual(g.losses({"items": old}, {"items": new}), {})
            return seen[0]
        for lc in (True, False): self.assertLess(calls(400, lc), 4.4 * calls(100, lc))

    def test_charge_numbers_are_added_up_once(self):
        old, new = self.rows(300), self.rows(300); rates, made = g.Rates.tables, []
        with unittest.mock.patch.object(g.Rates, "tables", lambda s, lines: made.append(rates(s, lines)) or made[-1]): g.losses({"items": old}, {"items": new})
        self.assertEqual({len(t) for t in made}, {1}); self.assertEqual(len({id(t) for t in made}), 1)

    def test_one_lost_rate_among_many_rows_is_found(self):
        new = self.rows(300); new[150]["payers"] = new[150]["payers"][:4]; new[150]["pc"] = 5
        self.assertEqual(set(g.losses({"items": self.rows(300)}, {"items": new})), {"payer_rate_values"})

    def test_rows_without_a_charge_number_or_label_count_and_others_do_not(self):
        row = lambda **k: {"code": "C1", "desc": "A", "pc": 1, "payers": [{"p": "Aetna", "r": 5.0}], **k}
        loss = lambda old, new, *build: set(g.losses({"items": old}, {"items": new}, *build))
        self.assertEqual(loss([row(lc="1")], [row()]), set())
        self.assertEqual(loss([row(lc="1")], [row(lc="1", payers=[{"p": "UHC", "r": 5.0}]), row(lc="2")]), {"payers"})
        other = row(s="out", payers=[{"p": "UHC", "r": 9.0}])                 # the rate is in the build, but under another setting
        self.assertEqual(loss([row(s="inp")], [other], lambda: [row(s="out")]), {"setting", "payers"})

    def test_a_large_page_with_several_times_the_rows_is_held(self):
        page = lambda n, k=1: json.dumps({"source_updated": "2026-01-01", "items": [r for r in self.rows(n) for _ in range(k)]}).encode()
        with unittest.mock.patch.object(g, "GROWN_BYTES", len(page(10)) * 2):
            self.assertRegex(g.judge("000001", page(10), page(10, 4)), "^grown: 10 to 40 rows")
            self.assertIsNone(g.judge("000001", page(10), page(10, 3)))
            self.assertRegex(g.judge("000001", page(10), page(9, 9)), "^loss")
        self.assertIsNone(g.judge("000001", page(10), page(10, 4)))                          # small: let through


class SourceCheck(unittest.TestCase):
    HEAD = "description,code|1,code|1|type,code|2,code|2|type,billing_class,setting,standard_charge|gross,standard_charge|discounted_cash,payer_name,plan_name,standard_charge|negotiated_dollar,standard_charge|min,standard_charge|max,median_amount\n"
    ROWS = ("X-ray,71046,CPT,900,CDM,facility,inpatient,100,80,Aetna,PPO,50,40,60,7\nX-ray,71046,CPT,900,CDM,facility,inpatient,100,80,UHC,HMO,40,40,60,\n"
            "X-ray,71046,CPT,900,CDM,facility,outpatient,100,80,Aetna,PPO,50,40,60,\nX-ray,71046,CPT,901,CDM,facility,outpatient,120,80,,,,40,60,9\n")

    def items(self):
        def one(s, gross, lc, *rates):
            return {"code": "71046", "local_code": lc, "description": "X-ray", "setting": s, "billing_class": "facility", "gross_charge": gross, "cash_discount": 80.0,
                    "min_negotiated": 40.0, "max_negotiated": 60.0, "payer_rates": [{"payer": p, "plan": "", "rate_dollar": r} for p, r in rates]}
        return [one("inpatient", 100.0, "900", ("Aetna", 50.0), ("UHC", 40.0)), one("outpatient", 100.0, "900", ("Aetna", 50.0)), one("outpatient", 120.0, "901")]

    def check(self, items, text=None):
        d = tempfile.mkdtemp()
        with open(d + "/src", "w") as f: f.write("hospital_name,last_updated_on\nX,2026-01-01\n" + self.HEAD + self.ROWS if text is None else text)
        with gzip.open(d + "/c.json.gz", "wt") as f: json.dump({"ccn": "000001", "items": items}, f)
        return source_check.safe(d + "/src", d + "/c.json.gz")

    def test_a_build_with_every_price_of_the_file_is_ok(self):
        self.assertEqual(self.check(self.items()), {"ok": True, "rows": 4, "rates": 3})

    def test_every_difference_is_refused(self):
        def changed(f):
            items = self.items(); f(items); return self.check(items)["ok"]
        changes = {"rate gone": lambda i: i[0]["payer_rates"].pop(), "rate changed": lambda i: i[0]["payer_rates"][0].update(rate_dollar=51.0),
                   "rate under the other setting": lambda i: i[1]["payer_rates"].append(i[0]["payer_rates"].pop()),
                   "rate under the other charge number": lambda i: i[2]["payer_rates"].append(i[1]["payer_rates"].pop()),
                   "all under the other charge number": lambda i: (i[2]["payer_rates"].extend(i[1]["payer_rates"]), i.pop(1)),
                   "payers swapped": lambda i: (i[0]["payer_rates"][0].update(payer="UHC"), i[0]["payer_rates"][1].update(payer="Aetna")),
                   "rate twice": lambda i: i[1]["payer_rates"].append(dict(i[1]["payer_rates"][0])), "item gone": lambda i: i.pop(),
                   "list price gone": lambda i: i[2].update(gross_charge=100.0), "cash gone": lambda i: [x.update(cash_discount=None) for x in i],
                   "minimum widened": lambda i: i[0].update(min_negotiated=1.0), "invented price": lambda i: i.append({**i[2], "gross_charge": 7.0, "payer_rates": []}),
                   "other code": lambda i: [x.update(code="71047", local_code="1") for x in i], "billing class": lambda i: i[0].update(billing_class="professional")}
        for name, f in changes.items(): self.assertFalse(changed(f), name)

    def test_rates_stand_under_their_own_charge_number(self):
        """Two charge numbers with one description, one CPT and the same prices: only the payer rates tell them apart."""
        row = lambda lc, payer, rate: f"X-ray,71046,CPT,{lc},CDM,facility,inpatient,100,80,{payer},PPO,{rate},40,60,\n"
        one = lambda lc, *rates: {**self.items()[0], "local_code": lc, "payer_rates": [{"payer": p, "plan": "", "rate_dollar": r} for p, r in rates]}
        text = self.HEAD + row("900", "Aetna", 50) + row("900", "UHC", 40) + row("901", "Cigna", 45)
        self.assertTrue(self.check([one("900", ("Aetna", 50.0), ("UHC", 40.0)), one("901", ("Cigna", 45.0))], text)["ok"])
        for wrong in ([one("900", ("Aetna", 50.0)), one("901", ("Cigna", 45.0), ("UHC", 40.0))], [one("900"), one("901", ("Aetna", 50.0), ("UHC", 40.0), ("Cigna", 45.0))],
                      [one("901", ("Aetna", 50.0), ("UHC", 40.0), ("Cigna", 45.0))], [one("901", ("Aetna", 50.0), ("UHC", 40.0)), one("900", ("Cigna", 45.0))]):
            self.assertFalse(self.check(wrong, text)["ok"], wrong)
        # the parser's own "REV 450" label is not a code of the file; a charge number outside the code columns is unknown, not wrong
        alone = self.HEAD + row("900", "Aetna", 50)
        self.assertTrue(self.check([{**one("REV 71046", ("Aetna", 50.0)), "code_type": "REV"}], alone)["ok"])
        self.assertTrue(self.check([one("77777", ("Aetna", 50.0))], alone)["ok"])
        # a row with two codes that both have an entry: the code the file names first, a revenue code last
        three, one5 = lambda kind: self.HEAD.replace("code|2|type,", "code|2|type,code|3,code|3|type,", 1) + row("900", "Aetna", 50).replace("71046,CPT", kind), {**one("900", ("Aetna", 50.0)), "code": "5"}
        for codes, entry, other in (("71046,CPT,5,LOCAL", one("900", ("Aetna", 50.0)), {**one5, "payer_rates": []}), ("5,RC,71046,CPT", one("900", ("Aetna", 50.0)), {**one5, "payer_rates": []}),
                                    ("5,LOCAL,71046,CPT", one5, one("900"))):
            self.assertTrue(self.check([entry, other], three(codes))["ok"], codes)
        # 351309: a second row without the CPT stands under its revenue code, not under the CPT of the first
        both = self.HEAD + row("900", "Aetna", 50) + row("900", "UHC", 40).replace("71046,CPT", "0250,RC")
        self.assertTrue(self.check([one("900", ("Aetna", 50.0)), {**one("REV 0250", ("UHC", 40.0)), "code": "0250"}], both)["ok"])
        # a row without its charge number, and two entries that differ in nothing else: it cannot tell
        bare = self.HEAD + row("", "Aetna", 50)
        for rates in (((("Aetna", 50.0),), ()), ((), (("Aetna", 50.0),))):
            self.assertFalse(self.check([one("900", *rates[0]), one("901", *rates[1])], bare)["ok"])

    def test_one_description_with_many_codes_is_placed_by_code(self):
        """060011: 54,065 codes under one description. A row is compared with the entries of its own codes only."""
        n, seen, place = 300, [], source_check.place
        line = lambda c: f"Surgery Groups,{c},CPT,,,facility,outpatient,100,80,Aetna,PPO,50,40,60,\n"
        items = [{**self.items()[1], "description": "Surgery Groups", "code": str(c), "local_code": None} for c in range(10000, 10000 + n)]
        with unittest.mock.patch.object(source_check, "place", lambda codes, rc, entries: seen.append(len(entries)) or place(codes, rc, entries)):
            text = self.HEAD + "".join(line(c) for c in range(10000, 10000 + n))
            self.assertEqual(self.check(items, text), {"ok": True, "rows": n, "rates": n})
            self.assertEqual((len(seen), max(seen)), (n, 1))
            self.assertFalse(self.check(items[1:] + [{**items[0], "code": "9"}], text)["ok"])

    def test_one_code_with_many_charge_numbers_is_placed_by_charge_number(self):
        """050239: 25,245 charge numbers under one code. And near() never changes what place() decides."""
        n, seen, place = 300, [], source_check.place
        line = lambda c: f"ANCHOR,C1713,HCPCS,{c},CDM,facility,outpatient,100,80,Aetna,PPO,50,40,60,\n"
        items = [{**self.items()[1], "description": "ANCHOR", "code": "C1713", "local_code": str(c)} for c in range(10000, 10000 + n)]
        with unittest.mock.patch.object(source_check, "place", lambda codes, rc, entries: seen.append(len(entries)) or place(codes, rc, entries)):
            self.assertEqual(self.check(items, self.HEAD + "".join(line(c) for c in range(10000, 10000 + n))), {"ok": True, "rows": n, "rates": n})
        self.assertEqual((len(seen), max(seen)), (n, 1))
        r = random.Random(7)
        for _ in range(4000):
            entries = {}
            for _ in range(r.randint(1, 7)):
                e = frozenset(r.sample(range(6), r.randint(0, 2)))
                for c in e or (None,): entries.setdefault((1, c), set()).add(e)
            codes = tuple(r.sample(range(6), r.randint(0, 4))); rc = set(r.sample(range(6), 1))
            every = set().union(*(entries.get((1, c), ()) for c in (*codes, None)))
            if every: self.assertEqual(place(codes, rc, source_check.near(1, codes, entries)), place(codes, rc, every), (codes, rc, every))

    def test_own_rates_as_minimum_and_maximum_may_be_joined(self):
        """520062: each payer row repeats its own rate as minimum and maximum; the build joins them and marks the item."""
        row = lambda payer, rate, lo, hi, gross=100: f"X-ray,71046,CPT,900,CDM,facility,inpatient,{gross},80,{payer},PPO,{rate},{lo},{hi},\n"
        text = self.HEAD + row("Aetna", 50, 50, 50) + row("UHC", 40, 40, 40) + row("Cigna", 45, 45, 45)
        rates = [{"payer": p, "plan": "", "rate_dollar": r} for p, r in (("Aetna", 50.0), ("UHC", 40.0), ("Cigna", 45.0))]
        item = {**self.items()[0], "min_negotiated": 40.0, "max_negotiated": 50.0, "payer_rates": rates, "min_max_source": "payer_rates"}
        self.assertEqual(self.check([item], text), {"ok": True, "rows": 3, "rates": 3})
        self.assertTrue(self.check([item], text + row("", "", "", "").replace(",100,", ",,"))["ok"])
        # blank list price on the payer rows, filled from a row of its own
        self.assertTrue(self.check([item], text.replace(",100,", ",,") + row("", "", "", ""))["ok"])
        unmarked = {k: v for k, v in item.items() if k != "min_max_source"}
        # 150169: a row without a dollar rate states the pair, so the item needs no mark
        self.assertTrue(self.check([unmarked], text + row("MVP", "", 40, 50))["ok"])
        for name, items, source in (("no mark", [unmarked], text), ("not the lowest", [{**item, "min_negotiated": 45.0}], text), ("no rate", [{**item, "min_negotiated": 1.0}], text),
                                    ("one value", [{**item, "max_negotiated": 40.0}], text), ("rate gone", [{**item, "payer_rates": rates[:2]}], text),
                                    ("a minimum of another row", [{**item, "min_negotiated": 30.0}, {**unmarked, "min_negotiated": 30.0, "max_negotiated": 60.0, "payer_rates": []}], text + row("", "", 30, 60)),
                                    ("another list price", [item, {**unmarked, "gross_charge": 200.0, "payer_rates": []}], text.replace(",100,80,Cigna", ",200,80,Cigna")),
                                    ("a row with a real range", [item, {**unmarked, "min_negotiated": 30.0, "max_negotiated": 60.0, "payer_rates": [{"payer": "MVP", "plan": "", "rate_dollar": 42.0}]}], text + row("MVP", 42, 30, 60))):
            self.assertFalse(self.check(items, source)["ok"], name)
        # a real range in another group (list price) is no reason
        other = {**unmarked, "gross_charge": 200.0, "min_negotiated": 30.0, "max_negotiated": 60.0, "payer_rates": [{"payer": "MVP", "plan": "", "rate_dollar": 42.0}]}
        self.assertTrue(self.check([item, other], text + row("MVP", 42, 30, 60, 200))["ok"])

    def test_a_price_under_another_code_is_refused_without_any_rate(self):
        text = self.HEAD + "X-ray,71046,CPT,900,CDM,facility,inpatient,100,80,,,,40,60,\n"
        bare = {**self.items()[0], "payer_rates": []}
        self.assertTrue(self.check([bare], text)["ok"])
        self.assertFalse(self.check([{**bare, "code": "71047", "local_code": "1"}], text)["ok"])
        self.assertFalse(self.check([], self.HEAD)["ok"])            # a file without rows proves nothing

    def test_a_check_that_runs_out_of_memory_or_time_is_not_ok(self):
        d = tempfile.mkdtemp()
        with open(d + "/src", "w") as f: f.write(self.HEAD + self.ROWS)
        with gzip.open(d + "/c.json.gz", "wt") as f: json.dump({"ccn": "000001", "items": self.items()}, f)
        self.assertEqual(source_check.limited(d + "/src", d + "/c.json.gz"), {"ok": True, "rows": 4, "rates": 3})
        saved = source_check.MEMORY, source_check.SECONDS
        try:
            source_check.MEMORY = 20 * 2**20; self.assertIs(source_check.limited(d + "/src", d + "/c.json.gz")["ok"], False)
            source_check.MEMORY, source_check.SECONDS = saved[0], 0.001; self.assertIs(source_check.limited(d + "/src", d + "/c.json.gz")["ok"], False)
        finally: source_check.MEMORY, source_check.SECONDS = saved

    def test_what_it_cannot_read_is_never_ok(self):
        for text in ("", "<html></html>", "a,b\n1,2\n", "[]", "{", '{"standard_charge_information": []}', self.HEAD.replace("negotiated_dollar", "rate") + self.ROWS,
                     self.HEAD.replace("median_amount", "standard_charge|gross") + self.ROWS):
            r = self.check(self.items(), text); self.assertIs(r["ok"], False, text[:40]); self.assertTrue(r["why"])
        self.assertIs(source_check.safe("/none", "/none")["ok"], False)

    def test_a_price_it_skips_is_never_ok(self):
        """The build lacks a rate of the file. Nothing the reader passes over may make that look equal (review of 6a7e865, finding A)."""
        lacks = self.items(); lacks[0]["payer_rates"].pop(); rows = self.ROWS
        uhc = "X-ray,71046,CPT,900,CDM,facility,inpatient,100,80,UHC,HMO,40,40,60,\n"; self.assertIn(uhc, rows)
        put = lambda cell, payer="UHC": self.HEAD + rows.replace(uhc, uhc.replace("UHC,HMO,40", f"{payer},HMO,{cell}"))
        self.assertTrue(self.check(lacks, put(""))["ok"]); self.assertTrue(self.check(lacks, put("N/A"))["ok"])
        for cell in ("12.50 per day", "USD 12", "12*", "12 - 15", "€12", "1 200.50", "~12", "(12.50)"): self.assertIn("cannot read", self.check(lacks, put(cell))["why"], cell)
        self.assertIn("without a payer", self.check(lacks, put("40", ""))["why"])
        other = "description,setting,payer_name,code|1\nX-ray,inpatient,UHC,71046\n"
        moved = rows.replace(uhc, "")
        for text, why in ((self.HEAD + moved + other, "second heading"), (self.HEAD + rows.replace(uhc, '"' + uhc), "cut off|quoted|fits|cannot|states"),
                          (self.HEAD + moved + uhc[:60], "cut off"), (self.HEAD.replace("median_amount", "standard_charge|uhc|hmo|negotiated_dollars") + rows, "does not know")):
            r = self.check(lacks, text); self.assertIs(r["ok"], False, why); self.assertRegex(r["why"], why)
        quoted = self.HEAD + moved + '"X-ray,71046,CPT,900,CDM,facility,inpatient,100,80,UHC,HMO,40,40,60,\n' + moved + '",,,,,,,,,,,,,,\n'
        self.assertIn("quoted", self.check(lacks, quoted)["why"])
        payer = lambda **k: {"payer_name": "Aetna", "plan_name": "PPO", "standard_charge_dollar": 50, **k}
        doc = lambda payers, **k: json.dumps({"standard_charge_information": [{"description": "X-ray", "code_information": [{"code": "71046", "type": "CPT"}, {"code": "900", "type": "CDM"}],
            "standard_charges": [{"setting": "inpatient", "billing_class": "facility", "gross_charge": 100, "discounted_cash": 80, "minimum": 40, "maximum": 60, "payers_information": payers, **k}]}]})
        one = lacks[:1]; self.assertTrue(self.check(one, doc([payer()]))["ok"])
        for text in (doc([payer(), {"payer_name": "UHC", "negotiated_dollar": 40}]), doc([payer(), payer(payer_name="UHC", standard_charge_dollar="$40 per unit")]),
                     doc([payer(), payer(payer_name=None, standard_charge_dollar=40)]), doc([payer()], payer_information=[payer(payer_name="UHC")])):
            self.assertIs(self.check(one, text)["ok"], False, text[-200:])

    def test_wide_and_json_files(self):
        items = self.items()[:1]
        wide = ("description,code|1,code|1|type,setting,billing_class,standard_charge|gross,standard_charge|discounted_cash,standard_charge|Aetna|PPO|negotiated_dollar,"
                "standard_charge|UHC|HMO|negotiated_dollar,median_amount|UHC|HMO,standard_charge|min,standard_charge|max\nX-ray,71046,CPT,inpatient,facility,100,80,50,40,9,40,60\n")
        charge = lambda uhc: {"setting": "inpatient", "billing_class": "facility", "gross_charge": 100, "discounted_cash": 80, "minimum": 40, "maximum": 60,
                              "payers_information": [{"payer_name": "Aetna", "standard_charge_dollar": 50}, {"payer_name": "UHC", "standard_charge_dollar": uhc}]}
        doc = lambda uhc: json.dumps({"standard_charge_information": [{"description": "X-ray", "code_information": [{"code": "71046", "type": "CPT"}], "standard_charges": [charge(uhc)]}]})
        for text in (wide, doc(40)): self.assertTrue(self.check(items, text)["ok"], self.check(items, text))
        for text in (wide.replace(",50,40,9", ",50,41,9"), doc(41)): self.assertFalse(self.check(items, text)["ok"])

    def test_the_builder_ships_and_runs_it_for_reruns_only(self):
        here = os.path.dirname(os.path.abspath(__file__))
        for name, files in (("daytona_reparse.py", '"preslim.py", "source_check.py", "reviewed_dates.json"):'), ("cloud_consume.py", '"normhash.py", "source_check.py", "reviewed_dates.json"]')):
            with open(os.path.join(here, name)) as f: self.assertIn(files, f.read(), name)
        before, real = cloud_consume.build_code(), open                # a batch built before a change of the check is built again
        changed = lambda path, *m, **k: io.BytesIO(b"other") if str(path).endswith("source_check.py") else real(path, *m, **k)
        with unittest.mock.patch("builtins.open", changed): self.assertNotEqual(cloud_consume.build_code(), before)
        saved = reparse.mc.build, reparse.normhash, reparse.source_check.limited
        run = tempfile.mkdtemp(); os.makedirs(run + "/out")
        with open(run + "/out/000001.rust-receipt.json", "w") as f: json.dump({"input_sha256": "a", "build_id": "b", "items": 1}, f)
        reparse.mc.build, reparse.normhash, reparse.source_check.limited = lambda *a: {}, lambda p: ("n",), lambda s, c: {"ok": True}
        try:
            self.assertEqual(reparse._one(({"ccn": "000001", "why": "reparse"}, run, False))["source_check"], {"ok": True})
            self.assertNotIn("source_check", reparse._one(({"ccn": "000001"}, run, False)))
        finally: reparse.mc.build, reparse.normhash, reparse.source_check.limited = saved


class ReviewedDates(unittest.TestCase):
    """reviewed_dates.json: a date a person read, for one file by its sha256. The parser reads it (HPT_REVIEWED_DATES)."""
    LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reviewed_dates.json")

    def test_every_entry_is_one_the_parser_accepts_and_says_where_the_date_stands(self):
        with open(self.LIST) as f: entries = json.load(f, object_pairs_hook=lambda pairs: pairs)
        self.assertEqual(len({sha for sha, _ in entries}), len(entries), "a file is listed twice")
        for sha, entry in entries:
            entry = dict(entry)
            self.assertRegex(sha, r"\A[0-9a-f]{64}\Z")
            day = datetime.date.fromisoformat(entry["date"])
            self.assertEqual(str(day), entry["date"], sha)
            self.assertTrue(datetime.date(2019, 1, 1) <= day <= datetime.date.today(), (sha, entry["date"]))
            self.assertTrue(entry["evidence"].strip() and entry["url"].startswith("http") and entry["ccns"], sha)

    def test_the_parser_gets_the_list_beside_reparse_py(self):
        self.assertEqual(os.environ["HPT_REVIEWED_DATES"], self.LIST)
        run = tempfile.mkdtemp()
        stub = os.path.join(run, "stub")
        with open(stub, "w") as f: f.write('#!/bin/sh\nsha256sum "$HPT_REVIEWED_DATES" >&2; exit 1\n')
        os.chmod(stub, 0o755)
        with open(self.LIST, "rb") as f: sha = hashlib.sha256(f.read()).hexdigest()
        with unittest.mock.patch.object(reparse.mc, "INGEST", stub):
            self.assertIn(sha, reparse.mc.build({"ccn": "000001", "name": "x", "url": "u"}, run)["skip"])

    def test_it_is_deployed_and_a_change_makes_older_builds_stale(self):
        import follow_main
        self.assertEqual(follow_main.layout("probe", "ops/probe/reviewed_dates.json"), "reviewed_dates.json")
        before, real = cloud_consume.build_code(), open
        changed = lambda path, *m, **k: io.BytesIO(b"{}") if str(path).endswith("reviewed_dates.json") else real(path, *m, **k)
        with unittest.mock.patch("builtins.open", changed): self.assertNotEqual(cloud_consume.build_code(), before)

    def test_the_publish_checks_take_the_date_for_a_page_without_one(self):
        items = [{"desc": "Chest", "code": "71046", "gross": 100.0}]
        live = {"source_updated": None, "fetched_at": "2026-12-20T00:00:00+00:00", "source_url": "u", "items": items}
        def held(date, floor=None):
            stats = {"source_updated": date, "rows": 1, "priced_share": 1.0}
            with unittest.mock.patch.multiple(mini_consume, get=lambda p: json.dumps(live).encode(), raw_over=lambda *a: False, canonical_stats=lambda p: stats):
                return mini_consume.validate({"ccn": "000001", "why": "reparse", **({"floor": floor} if floor else {})}, "/x").get("hold")
        self.assertEqual(held(None), "file declares no update date")
        self.assertIsNone(held("2022-07-01"))
        self.assertIn("older than the publisher's own file", held("2022-07-01", "2026-01-01"))       # a person's date is no way around it
        old, new = json.dumps(live).encode(), {**live, "source_updated": "2022-07-01"}
        self.assertIsNone(g.judge("000001", old, json.dumps(new).encode()))
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(new, f); f.flush()
            self.assertFalse(guard.check([(f.name, "prices/000001.json")], lambda key: (old, None), {})[0])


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
        self.saved = {k: getattr(reparse_all, k) for k in ("D", "RUNS", "READY", "consumer", "quiet_seconds", "room_for")}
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

    def slow_publish(self, polls, during=lambda n: None, build=0):
        """Publishing takes `polls` looks and a build `build`; `during(n)` runs at each look at a publish step."""
        quick = self.consumer
        def consumer(jobs, limit, lane, *mode):
            p = quick(jobs, limit, lane, *mode)
            n, act, prepare = [0], p.act, mode == ("--prepare",)
            def slow():
                n[0] += 1
                if not prepare: during(n[0])
                if n[0] > (build if prepare else polls): return act()
                if not prepare: self.log.append(("publishing", ()))
            p.act = slow
            return p
        reparse_all.consumer = consumer

    def test_batches_are_prepared_while_one_publishes(self):
        slots = []
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(40)})
        self.slow_publish(6, lambda n: slots.append(len(reparse_all.read("preparing.json", []))), build=3)
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        kinds = [k for k, _ in self.log]
        during = [k for i, k in enumerate(kinds) if k == "prepared" and kinds[i - 1] == "publishing"]
        self.assertTrue(during)                                                      # built between two looks at a running publish step
        self.assertEqual(max(slots), reparse_all.PREPARING + reparse_all.READY)       # never more, the one that publishes included
        out = [c for kind, ccns in self.log if kind == "published" for c in ccns]
        self.assertEqual(sorted(out), sorted(reparse_all.read("plan.json", {})))      # each page once
        self.assertEqual(sum(k == "prepared" for k in kinds), sum(k == "published" for k in kinds))

    def test_nothing_new_begins_after_stop_while_one_publishes(self):
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(40)})
        begun, reparse_all.READY = [], 9                                              # places stay free
        batches = lambda: sum(n.endswith(".json") for n in os.listdir(os.path.join(reparse_all.D, "batches")))
        def stop(n): open(os.path.join(reparse_all.D, "STOP"), "w").close(); begun.append(batches())
        self.slow_publish(6, stop, build=3)
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        kinds = [k for k, _ in self.log]
        self.assertEqual(batches(), begun[0])
        self.assertEqual(kinds.count("published"), 1)                                # the one under way ends and is recorded
        self.assertFalse(os.path.exists(os.path.join(reparse_all.D, "inflight.json")))

    def test_pages_of_a_cut_off_publish_are_not_built_again_while_another_batch_can_finish_it(self):
        """A kill after the upload began: the consumer's recover() finishes that run in the next publish step."""
        reparse_all.write("plan.json", {c: {"url": f"https://x.test/{c}", "total": 10 ** 9} for c in ("000000", "000001")})
        jobs, run = self.published(["000000"]); os.remove(os.path.join(run, "report.json"))     # inflight.json names it
        pending, quick, load = [True], self.consumer, reparse_all.consume.load
        def consumer(jobs, limit, lane, *mode):
            p, act = quick(jobs, limit, lane, *mode), None
            if "--live" in mode:
                act = p.act
                def recover():
                    if pending:
                        with open(os.path.join(run, "report.json"), "w") as f: json.dump({"status": "ok", "published": ["000000"], "ccns": {}}, f)
                        pending.clear(); return None                                 # its own batch takes longer
                    return act()
                p.act = recover
            return p
        reparse_all.consumer = consumer
        reparse_all.consume.load = lambda name, default: {"run": run, "batch": [{"ccn": "000000"}]} if pending and name == "cloud_inflight.json" else default
        other = os.path.join(reparse_all.D, "2.json")
        with open(other, "w") as f: json.dump([{"ccn": "000001"}], f)
        quick(other, 40, "auto", "--prepare").wait()
        reparse_all.write("preparing.json", [{"jobs": other, "ccns": ["000001"]}])
        self.log.clear()
        try: self.assertEqual(reparse_all.run(40, "auto"), 0)
        finally: reparse_all.consume.load = load
        self.assertEqual(self.count("prepared", "000000"), 0)
        self.assertEqual({r["state"] for r in reparse_all.checkpoint().values()}, {"published"})

    def test_a_fault_while_a_batch_publishes_never_leaves_the_publish_step(self):
        """A full disk at the start of a build: the publish step under way ends and is recorded, then the run stops."""
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(40)})
        real, self.looks, reparse_all.READY = reparse_all.new_slot, 0, 9             # places stay free
        def during(n):
            self.looks = n
            reparse_all.new_slot = lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        self.slow_publish(6, during, build=3)
        try:
            with self.assertRaises(OSError): reparse_all.run(40, "auto")
        finally: reparse_all.new_slot = real
        self.assertEqual(self.looks, 7)                                              # looked at until it ended
        self.assertEqual(sum(k == "published" for k, _ in self.log), 1)
        self.assertEqual(sorted(r["state"] for r in reparse_all.checkpoint().values()), ["published"] * 3)

    def test_a_start_that_fails_costs_no_page_a_try(self):
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(40)})
        self.slow_publish(6, build=3); good, failed, reparse_all.READY = reparse_all.consumer, [], 9
        def consumer(jobs, limit, lane, *mode):
            if mode == ("--prepare",) and not failed and any(k == "publishing" for k, _ in self.log):
                failed.append(jobs); raise OSError(11, "Resource temporarily unavailable")
            return good(jobs, limit, lane, *mode)
        reparse_all.consumer = consumer
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(len(failed), 1)
        self.assertEqual({(r["state"], r["tries"]) for r in reparse_all.checkpoint().values()}, {("published", 1)})

    def test_pages_of_a_cut_off_publish_are_built_again_when_no_other_batch_is_left(self):
        """Nothing else would finish it, so the run must not end with "every planned page has a result"."""
        reparse_all.write("plan.json", {"000000": {"url": "https://x.test/0", "total": 10 ** 9}})
        jobs, run = self.published(["000000"]); os.remove(os.path.join(run, "report.json"))
        load = reparse_all.consume.load
        reparse_all.consume.load = lambda name, default: {"run": run, "batch": [{"ccn": "000000"}]} if name == "cloud_inflight.json" else default
        try: self.assertEqual(reparse_all.run(40, "auto"), 0)
        finally: reparse_all.consume.load = load
        self.assertEqual(reparse_all.checkpoint()["000000"]["state"], "published")

    def test_never_more_than_two_preparations_and_none_without_room(self):
        reparse_all.write("plan.json", {f"{i:06d}": {"url": f"https://x.test/{i}", "total": 10 ** 9} for i in range(40)})
        self.slow_publish(6, build=3); under_way, most, asked, good, reparse_all.READY = [], [], [], reparse_all.consumer, 9
        def consumer(jobs, limit, lane, *mode):
            p = good(jobs, limit, lane, *mode)
            if mode == ("--prepare",):
                self.assertTrue(asked and asked[-1])                                 # only after the disk said yes
                under_way.append(p); most.append(sum(q.returncode is None for q in under_way))
            return p
        reparse_all.consumer = consumer
        reparse_all.room_for = lambda *a: asked.append(len(asked) % 3 != 1) or asked[-1]
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual(max(most), reparse_all.PREPARING)
        self.assertIn(False, asked)

    def test_no_room_on_the_disk_means_waiting_not_a_busy_loop(self):
        reparse_all.room_for = lambda ccns, planned, slots: not slots
        self.slow_publish(3)
        self.assertEqual(reparse_all.run(40, "auto"), 0)
        self.assertEqual({r["state"] for r in reparse_all.checkpoint().values()}, {"published"})
        self.assertEqual(self.naps.count(reparse_all.POLL_S), 3 * sum(k == "published" for k, _ in self.log))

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
