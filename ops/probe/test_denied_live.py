#!/usr/bin/env python3
"""denied_live_check on planted fixtures: a denied (CCN, file) pair that is live again (070028, 2026-12-28)."""
import datetime, json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import denied_live_check as D

NOW = datetime.datetime(2026, 12, 28, 11, 30, tzinfo=datetime.timezone.utc)
ERIE = "https://www.example-system.org/250965547_saint-vincent-health-center_standardcharges.csv"
OWN = "https://www.example-hospital.org/060646966_st-vincents-medical-center_standardcharges.csv"
ENTRY = {"ccn": "070028", "source_url": ERIE, "registry_name": "ST VINCENT'S MEDICAL CENTER (BRIDGEPORT, CT)",
         "file_name": "SAINT VINCENT HEALTH CENTER", "file_address": "232 WEST 25TH STREET, ERIE, PA 16544",
         "reason": "name-mismatch-address-contradicts", "decided": "2026-12-28 test fixture"}
CLEAN = {"hospitals": [{"ccn": "000001", "n": 5}]}
RELISTED = {"hospitals": [{"ccn": "000001", "n": 5}, {"ccn": "070028", "n": 3}]}


def price(url):
    return json.dumps({"ccn": "070028", "hospital_name": "x", "source_url": url, "items": []}).encode()


class DeniedLive(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.deny = os.path.join(self.dir, "deny.json")
        with open(self.deny, "w") as f:
            json.dump({"version": 1, "entries": [ENTRY]}, f)
        self.sent, self.takedowns, self.heads = [], [], []
        self.takedown_ok = True

    def run_check(self, index, url=ERIE, minutes=0, deny=None, send_ok=True):
        def read_index():
            if isinstance(index, Exception):
                raise index
            return index

        def read_head(ccn):
            self.heads.append(ccn)
            if isinstance(url, Exception):
                raise url
            return price(url)

        def takedown(hits, work):
            self.takedowns.append(sorted(h["ccn"] for h in hits))
            return (True, "removed") if self.takedown_ok else (False, "publish lock held elsewhere")

        send = lambda t: (self.sent.append(t) or f"fleet-{len(self.sent)}") if send_ok else None
        return D.check(self.dir, deny or self.deny, read_index, read_head, takedown, send, lambda eid: False,
                       NOW + datetime.timedelta(minutes=minutes))

    def test_clean_index_is_silent(self):
        rc, rep = self.run_check(CLEAN)
        self.assertEqual((rc, rep["hits"], rep["problems"], rep["takedown"]), (0, [], {}, None))
        self.assertEqual((self.sent, self.takedowns, self.heads), ([], [], []))    # no price file is read either
        self.assertFalse(os.path.exists(os.path.join(self.dir, D.LOG)))

    def test_planted_denied_pair_is_alerted_and_taken_down(self):
        rc, rep = self.run_check(RELISTED)
        self.assertEqual(rc, 0)
        self.assertEqual(rep["hits"], [{"ccn": "070028", "n": 3, "live_source_url": ERIE}])
        self.assertEqual(self.takedowns, [["070028"]])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("[Hospital Ledger] DENIED PAIR LIVE: 070028", self.sent[0])
        self.assertTrue(rep["takedown"]["ok"])

    def test_url_is_compared_the_guards_way(self):
        rc, rep = self.run_check(RELISTED, url=ERIE.replace("https://www.example", "HTTPS://WWW.Example").replace("-health-", "%2Dhealth-"))
        self.assertEqual(self.takedowns, [["070028"]])

    def test_same_ccn_with_its_own_file_is_logged_not_removed(self):
        rc, rep = self.run_check(RELISTED, url=OWN)
        self.assertEqual((rc, rep["hits"], self.takedowns, self.sent), (0, [], [], []))
        self.assertEqual(rep["other_file"], [{"ccn": "070028", "live_source_url": OWN}])
        self.run_check(RELISTED, url=OWN, minutes=10)
        with open(os.path.join(self.dir, D.LOG)) as f:
            self.assertEqual(len(f.readlines()), 1)                                # the same note is logged once

    def test_unreadable_index_alerts_and_takes_nothing_down(self):
        for bad in (OSError("timed out"), {"hospitals": []}, {"nope": 1}, []):
            self.setUp()
            rc, rep = self.run_check(bad)
            self.assertEqual((rc, self.takedowns), (1, []), bad)
            self.assertEqual(set(rep["problems"]), {"denied_check_index"})
            self.assertEqual(len(self.sent), 1)

    def test_missing_or_invalid_deny_list_alerts_and_takes_nothing_down(self):
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "w") as f:
            json.dump({"version": 1, "entries": [dict(ENTRY, source_url="not a url")]}, f)
        for path in (os.path.join(self.dir, "absent.json"), bad):
            self.sent, self.takedowns, self.heads = [], [], []
            for name in os.listdir(self.dir):
                if name.startswith("denied-live"):
                    os.remove(os.path.join(self.dir, name))
            rc, rep = self.run_check(RELISTED, deny=path)
            self.assertEqual((rc, self.takedowns, self.heads), (1, [], []))
            self.assertEqual(set(rep["problems"]), {"denied_check_denylist"})
            self.assertEqual(len(self.sent), 1)

    def test_unreadable_source_alerts_and_takes_nothing_down(self):
        for bad in (OSError("404"), None, ""):
            self.setUp()
            rc, rep = self.run_check(RELISTED, url=bad)
            self.assertEqual((rc, self.takedowns), (1, []), bad)
            self.assertEqual(set(rep["problems"]), {"denied_check_source:070028"})
            self.assertEqual(len(self.sent), 1)

    def test_repeat_run_does_not_alert_again_but_keeps_taking_down(self):
        self.run_check(RELISTED)
        rc, _ = self.run_check(RELISTED, minutes=10)       # the site copy can lag the takedown by 5 minutes
        self.assertEqual((rc, len(self.sent), self.takedowns), (0, 1, [["070028"]] * 2))
        rc, rep = self.run_check(CLEAN, minutes=20)
        self.assertEqual((rc, rep["alert"], len(self.sent)), (0, ["healthy"], 1))
        self.run_check(RELISTED, minutes=30)               # listed again later: a new alert
        self.assertEqual(len(self.sent), 2)

    def test_failed_takedown_is_loud_and_retried_until_it_lands(self):
        self.takedown_ok = False
        rc, rep = self.run_check(RELISTED)
        self.assertEqual(rc, 1)
        self.assertIn("denied_takedown_failed", rep["problems"])
        self.assertEqual(len(self.sent), 2)                # the pair, then the failure
        self.assertIn("takedown FAILED (publish lock held elsewhere)", self.sent[1])
        self.assertTrue(os.path.exists(os.path.join(self.dir, D.FAILED)))
        # the index landed but the summary did not: the site index is clean, the takedown is still owed
        rc, rep = self.run_check(CLEAN, minutes=10)
        self.assertEqual((rc, self.takedowns[-1]), (1, []))
        self.takedown_ok = True
        rc, rep = self.run_check(CLEAN, minutes=20)
        self.assertEqual((rc, rep["problems"]), (0, {}))
        self.assertFalse(os.path.exists(os.path.join(self.dir, D.FAILED)))
        self.assertEqual(len(self.takedowns), 3)
        rc, rep = self.run_check(CLEAN, minutes=30)
        self.assertEqual((rc, len(self.takedowns)), (0, 3))

    def test_owed_takedown_is_not_run_blind(self):
        self.takedown_ok = False
        self.run_check(RELISTED)
        rc, rep = self.run_check(OSError("timed out"), minutes=10)
        self.assertEqual((rc, len(self.takedowns)), (1, 1))
        self.assertEqual(set(rep["problems"]), {"denied_check_index", "denied_takedown_failed"})

    def test_takedown_that_raises_is_a_failed_takedown(self):
        def boom(hits, work):
            raise RuntimeError("no token")
        rc, rep = D.check(self.dir, self.deny, lambda: RELISTED, lambda c: price(ERIE), boom,
                          lambda t: "fleet-1", lambda e: False, NOW)
        self.assertEqual((rc, rep["takedown"]["ok"]), (1, False))

    def test_alert_that_does_not_queue_is_a_failure_but_the_takedown_still_runs(self):
        rc, rep = self.run_check(RELISTED, send_ok=False)
        self.assertEqual((rc, self.takedowns), (1, [["070028"]]))

    def test_the_shipped_deny_list_loads(self):
        deny = D.G.load_denylist()
        self.assertIn("070028", deny)


class Plan(unittest.TestCase):
    """run_takedown never applies a plan that removes anything but what this check saw."""
    def run_with(self, plan, hits, apply_rc=0):
        work, calls = tempfile.mkdtemp(), []

        class R:
            stdout = stderr = ""
            def __init__(self, rc): self.returncode = rc

        def fake(cmd, **kw):
            calls.append(cmd[2])
            if cmd[2] == "plan":
                with open(os.path.join(work, "plan.json"), "w") as f:
                    json.dump(plan, f)
                return R(0)
            return R(apply_rc)

        real, D.subprocess.run = D.subprocess.run, fake
        os.environ["HL_PUBLISH_TOKEN"] = "test"
        try:
            return D.run_takedown([{"ccn": c} for c in hits], work), calls
        finally:
            D.subprocess.run = real
            del os.environ["HL_PUBLISH_TOKEN"]

    def test_plan_rules(self):
        self.assertEqual(self.run_with({"remove": ["070028"]}, ["070028"])[1], ["plan", "apply"])
        (ok, detail), calls = self.run_with({"remove": ["070028", "100228"]}, ["070028"])
        self.assertEqual((ok, calls), (False, ["plan"]))
        (ok, detail), calls = self.run_with({"remove": []}, ["070028"])            # R2 already clean
        self.assertEqual((ok, calls), (True, ["plan"]))
        (ok, detail), calls = self.run_with({"remove": [], "repair": True}, [])    # index landed, summary owed
        self.assertEqual((ok, calls), (True, ["plan", "apply"]))
        (ok, detail), calls = self.run_with({"remove": ["070028"]}, ["070028"], apply_rc=1)
        self.assertEqual((ok, calls), (False, ["plan", "apply"]))


if __name__ == "__main__":
    unittest.main()
