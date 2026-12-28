#!/usr/bin/env python3
"""Restore preflight: the real guard is asked per CCN before the upload; only a stored denied pair is exempted."""
import json, os, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
# the guard sits beside this file where it is installed (ops/probe), and in scripts/ in the repo
GUARD_DIR = next(d for d in (HERE, os.path.join(HERE, "..", "..", "scripts")) if os.path.exists(os.path.join(d, "hl_r2_guard.py")))
sys.path.insert(0, HERE); sys.path.insert(0, GUARD_DIR)
import hl_r2_guard as G
import restore_preflight as P

WRONG = "https://www.example-system.org/charges/250965547_saint-vincent-health-center_standardcharges.csv"
RIGHT = "https://www.example-hospital.org/060646966_st-vincents-medical-center_standardcharges.csv"
OTHER = "https://www.example-hospital.org/old/060646966_st-vincents-medical-center_standardcharges.csv"
C = "070028"


def entry(ccn=C, url=WRONG):
    return {"ccn": ccn, "source_url": url, "registry_name": "ST VINCENT'S MEDICAL CENTER", "file_name": "SAINT VINCENT HEALTH CENTER",
            "file_address": "232 WEST 25TH STREET, ERIE, PA 16544", "reason": "name-mismatch-address-contradicts", "decided": "test fixture"}


def price(url, n, day, ccn=C):
    return {"ccn": ccn, "source_url": url, "source_updated": day, "items": [{}] * n}


class Preflight(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.addCleanup(__import__("shutil").rmtree, self.d)
        os.makedirs(os.path.join(self.d, "prices"))
        deny = os.path.join(self.d, "deny.json")
        with open(deny, "w") as f: json.dump({"version": 1, "entries": [entry(), entry("000002")]}, f)
        p = mock.patch.object(G, "DENYLIST", deny); p.start(); self.addCleanup(p.stop)
        self.stored, self.reads, self.logs = {}, [], []

    def new(self, ccn, doc):
        with open(os.path.join(self.d, "prices", ccn + ".json"), "w") as f: json.dump(doc, f)

    def fetch(self, key):
        self.reads.append(key)
        return (json.dumps(self.stored[key]).encode(), "e") if key in self.stored else (None, None)

    def run_pre(self, ccns, restore=None, listed=None):
        return P.preflight(G, self.d, ccns, set(ccns if restore is None else restore), self.fetch, listed or {})

    def guard_says(self, ccns, env):
        """What the unmodified guard answers for the batch's price files under `env`."""
        return G.check([(os.path.join(self.d, "prices", c + ".json"), f"prices/{c}.json") for c in ccns], self.fetch, env)[0]

    def test_stored_denied_pair_is_exempted_and_only_then_the_guard_passes(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(RIGHT, 600, "2026-04-01"))
        self.assertEqual(len(self.guard_says([C], {})), 2)                       # rows and date: refused as before
        allow, holds = self.run_pre([C])
        self.assertEqual((allow, holds), ({P.ROW_DROP: [C], P.OLDER: [C]}, {}))
        self.assertEqual(self.guard_says([C], {k: ",".join(v) for k, v in allow.items()}), [])
        self.assertEqual(self.reads.count(f"prices/{C}.json") - 2, 1, "the stored object is read once per preflight")

    def test_only_the_needed_variable_is_set(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-03-01")
        self.new(C, price(RIGHT, 600, "2026-03-01"))
        self.assertEqual(self.run_pre([C]), ({P.ROW_DROP: [C], P.OLDER: []}, {}))

    def test_stored_object_that_is_not_a_denied_pair_gets_no_exemption(self):
        self.stored[f"prices/{C}.json"] = price(OTHER, 9000, "2026-06-01")       # this hospital's own earlier file
        self.new(C, price(RIGHT, 600, "2026-07-01"))
        allow, holds = self.run_pre([C])
        self.assertEqual(allow, {P.ROW_DROP: [], P.OLDER: []})
        self.assertIn("not a denied pair", holds[C]); self.assertIn("rows would drop 9000 -> 600", holds[C])

    def test_a_pair_denied_for_another_ccn_gets_no_exemption(self):
        self.stored["prices/000003.json"] = price(WRONG, 9000, "2026-06-01", "000003")
        self.new("000003", price(RIGHT, 600, "2026-07-01", "000003"))
        allow, holds = self.run_pre(["000003"])
        self.assertEqual(allow[P.ROW_DROP], []); self.assertIn("not a denied pair", holds["000003"])

    def test_under_500_rows_is_held_for_a_person(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(RIGHT, 499, "2026-07-01"))
        allow, holds = self.run_pre([C])
        self.assertEqual(allow[P.ROW_DROP], []); self.assertIn("499 rows, under 500: held for a person", holds[C])
        self.new(C, price(RIGHT, 500, "2026-07-01"))
        self.assertEqual(self.run_pre([C]), ({P.ROW_DROP: [C], P.OLDER: []}, {}))

    def test_ccn_listed_with_rows_gets_no_exemption(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(RIGHT, 600, "2026-07-01"))
        allow, holds = self.run_pre([C], listed={C: 9000})
        self.assertEqual(allow[P.ROW_DROP], []); self.assertIn("index lists 070028 with 9000 rows", holds[C])
        self.assertEqual(self.run_pre([C], listed={C: 0})[1], {})

    def test_a_new_file_that_is_itself_denied_is_held_and_never_exempted(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(WRONG, 8000, "2026-05-01"))
        allow, holds = self.run_pre([C])
        self.assertEqual(allow, {P.ROW_DROP: [], P.OLDER: []}); self.assertIn("identity:", holds[C])

    def test_no_stored_object_or_a_clean_compare_needs_nothing(self):
        self.new(C, price(RIGHT, 5, "2026-07-01"))
        self.assertEqual(self.run_pre([C]), ({P.ROW_DROP: [], P.OLDER: []}, {}))
        self.stored[f"prices/{C}.json"] = price(WRONG, 400, "2026-06-01")
        self.new(C, price(RIGHT, 600, "2026-07-01"))
        self.assertEqual(self.run_pre([C]), ({P.ROW_DROP: [], P.OLDER: []}, {}))

    def test_normal_jobs_are_not_touched_and_failures_hold(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(RIGHT, 600, "2026-07-01"))
        self.assertEqual(self.run_pre([C], restore=[]), ({P.ROW_DROP: [], P.OLDER: []}, {}))
        self.assertEqual(self.reads, [])
        self.assertIn("no price file", self.run_pre(["000009"])[1]["000009"])
        def boom(key): raise OSError("no route")
        allow, holds = P.preflight(G, self.d, [C], {C}, boom, {})
        self.assertEqual(allow[P.ROW_DROP], []); self.assertIn("guard could not verify", holds[C])
        with mock.patch.object(G, "DENYLIST", os.path.join(self.d, "missing.json")):
            self.assertIn("deny list unreadable", self.run_pre([C])[1][C])

    # -- the wrapper round mini_consume.diff_check ---------------------------------------------------
    def wrapped(self, env, inner=lambda outdir, base, ccns, restore=(): ([], {})):
        return P.wrap(inner, GUARD_DIR, self.fetch, env, log=self.logs.append)

    def test_wrap_holds_the_refused_drops_them_and_exempts_exactly_the_rest(self):
        self.stored["prices/index.json"] = {"hospitals": [{"ccn": "000001", "n": 3}]}
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.stored["prices/000002.json"] = price(WRONG, 9000, "2026-06-01", "000002")
        self.stored["prices/000004.json"] = price(OTHER, 9000, "2026-06-01", "000004")
        self.new(C, price(RIGHT, 600, "2026-04-01"))
        self.new("000002", price(RIGHT, 35, "2026-07-01", "000002"))
        self.new("000004", price(RIGHT, 600, "2026-07-01", "000004"))
        self.new("000005", price(RIGHT, 700, "2026-07-01", "000005"))
        env = {"HL_R2_ALLOW_ROW_DROP": "000004", "HL_R2_ALLOW_TAKEDOWN": "000004", "HOME": "/h"}     # typed by hand
        batch = [C, "000002", "000004", "000005"]
        check = self.wrapped(env)
        problems, holds = check(self.d, {"index": {}}, batch, set(batch))
        self.assertEqual((problems, sorted(holds)), ([], ["000002", "000004"]))
        self.assertEqual(env, {"HOME": "/h"}, "no exemption while a CCN is still to be dropped; hand-typed values removed")
        keep = [c for c in batch if c not in holds]
        self.assertTrue(self.guard_says(keep, env), "without the exemption the guard refuses the batch as before")
        self.assertEqual(check(self.d, {"index": {}}, keep, set(batch)), ([], {}))
        self.assertEqual(env, {"HOME": "/h", P.ROW_DROP: C, P.OLDER: C})
        self.assertEqual(self.guard_says(keep, env), [])
        self.assertTrue(self.guard_says(batch, env), "the exemption does not cover the dropped CCNs")

    def test_wrap_uses_the_site_index_too_and_keeps_inner_results(self):
        self.stored[f"prices/{C}.json"] = price(WRONG, 9000, "2026-06-01")
        self.new(C, price(RIGHT, 600, "2026-07-01"))
        env = {}
        self.assertIn("index lists", self.wrapped(env)(self.d, {"index": {C: {"ccn": C, "n": 7}}}, [C], {C})[1][C])
        inner = lambda outdir, base, ccns, restore=(): (["drift"], {})
        self.assertEqual(self.wrapped(env, inner)(self.d, {"index": {}}, [C], {C}), (["drift"], {}))
        inner = lambda outdir, base, ccns, restore=(): ([], {C: "restore built no priced rows"})
        self.assertEqual(self.wrapped(env, inner)(self.d, {"index": {}}, [C], {C}), ([], {C: "restore built no priced rows"}))
        self.assertEqual(env, {})
        env = {"HL_R2_ALLOW_ROW_DROP": C}                  # a normal run: nothing judged, nothing inherited
        self.reads.clear()
        self.assertEqual(self.wrapped(env)(self.d, {"index": {}}, [C], set()), ([], {}))
        self.assertEqual((env, self.reads), ({}, []))

    def test_the_preflight_is_wired_into_the_publish_container(self):
        with open(os.path.join(HERE, "publish_stage.py")) as f: stage = f.read()
        with open(os.path.join(HERE, "cloud_consume.py")) as f: cloud = f.read()
        self.assertIn("mc.diff_check = restore_preflight.wrap(mc.diff_check,", stage)
        self.assertLess(stage.index("mc.diff_check = restore_preflight.wrap("), stage.index("rc = mc.main()"))
        self.assertIn('"restore_preflight.py"', cloud)


if __name__ == "__main__":
    unittest.main()
