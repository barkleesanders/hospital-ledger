import datetime, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor, universe

NOW = datetime.datetime(2026, 12, 26, 12, tzinfo=datetime.timezone.utc)
M = {"generated_at": "2026-12-26T01:48:27Z"}
R = {"at": "2026-12-26T10:00:00+00:00"}

class Monitor(unittest.TestCase):
    def test_healthy_is_silent(self):
        self.assertEqual(monitor.problems(M, R, NOW), {})
    def test_problems(self):
        self.assertIn("stale_publish", monitor.problems({"generated_at": "2026-12-10T00:00:00Z"}, R, NOW))
        self.assertEqual(set(monitor.problems(None, None, NOW)), {"manifest", "detect_dead"})
        self.assertIn("detect_exception", monitor.problems(M, {**R, "exception": "x"}, NOW))
    def test_identity_sweep(self):
        fresh = {"at": "2026-12-25T00:00:00Z", "live_priced": 3,
                 "rows": [{"ccn": "000001", "class": "ok"}, {"ccn": "000002", "class": "suspect"}, {"ccn": "000003", "class": "no-header"}]}
        self.assertEqual(monitor.identity_problems(fresh, NOW), {})
        self.assertEqual(set(monitor.identity_problems(None, NOW)), {"identity_sweep_missing"})
        self.assertEqual(set(monitor.identity_problems({**fresh, "at": "2026-12-01T00:00:00Z"}, NOW)), {"identity_sweep_stale"})
        got = monitor.identity_problems({**fresh, "live_priced": 1, "rows": [{"ccn": "070028", "class": "wrong"}]}, NOW)
        self.assertIn("070028", got["identity_wrong"])
        dark = {**fresh, "rows": [{"ccn": c, "class": "unreachable"} for c in ("000001", "000002", "000003")]}
        self.assertEqual(set(monitor.identity_problems(dark, NOW)), {"identity_sweep_thin"})
    def test_aggregate_age(self):
        fresh, old = "Fri, 25 Dec 2026 00:00:00 GMT", "Sat, 01 Aug 2026 00:00:00 GMT"
        self.assertEqual(monitor.problems(M, R, NOW, {"/a": fresh}), {})
        got = monitor.problems(M, R, NOW, {"/a": fresh, "/b": old})
        self.assertEqual(set(got), {"stale_aggregates"})
        self.assertIn("/b", got["stale_aggregates"])
        self.assertNotIn("/a", got["stale_aggregates"])
        self.assertEqual(set(monitor.problems(M, R, NOW, {"/a": None})), {"aggregates_age_unknown"})

    def test_stale_aggregates_alert_once(self):
        found = monitor.problems(M, R, NOW, {"/b": "Sat, 01 Aug 2026 00:00:00 GMT"})
        self.assertEqual(self.step(found), "sent")
        self.assertEqual(self.step(found, ack=True, hours=1), "acked")
        self.assertEqual(self.step(found, hours=72), "acked")
        self.assertEqual(len(self.sent), 1)

    def setUp(self):
        self.p = os.path.join(tempfile.mkdtemp(), "a.json"); self.sent = []

    def step(self, found, ack=False, hours=0, ok=True):
        send = lambda t: (self.sent.append(t) or f"fleet-{len(self.sent)}") if ok else None
        return monitor.step(found, self.p, send, lambda eid: ack, NOW + datetime.timedelta(hours=hours))

    def test_undelivered_is_retried(self):
        self.assertEqual(self.step({"k": "v"}, ok=False), "send-failed")
        self.assertEqual(self.step({"k": "v"}), "sent")
        self.assertEqual(self.sent, ["[Hospital Ledger] v"])

    def test_unacked_is_resent_as_a_distinct_item_until_acked(self):
        self.step({"k": "v"})
        self.assertEqual(self.step({"k": "v"}, hours=1), "unacked")
        self.assertEqual(self.step({"k": "v"}, hours=2), "resent")
        self.assertEqual(self.step({"k": "v"}, hours=3), "unacked")
        self.assertEqual(self.step({"k": "v"}, hours=4), "resent")
        self.assertEqual(len(set(self.sent)), 3)
        self.assertEqual(self.step({"k": "v"}, ack=True, hours=5), "acked")
        self.assertEqual(self.step({"k": "v"}, hours=50), "acked")
        self.assertEqual(len(self.sent), 3)

    def test_unreadable_ack_is_not_an_ack(self):
        self.step({"k": "v"})
        self.assertEqual(self.step({"k": "v"}, ack=None, hours=2), "resent")

    def test_failed_resend_stays_due(self):
        self.step({"k": "v"})
        self.assertEqual(self.step({"k": "v"}, hours=2, ok=False), "send-failed")
        self.assertEqual(self.step({"k": "v"}, hours=2), "resent")

    def test_new_problem_and_recovery(self):
        self.step({"k": "v"}); self.step({"k": "v"}, ack=True)
        self.assertEqual(self.step({"k": "v", "j": "w"}), "sent")
        self.assertEqual(self.step({}), "healthy")
        self.assertEqual(self.step({"k": "v"}), "sent")

    def test_old_list_state_is_unconfirmed(self):
        with open(self.p, "w") as f: f.write('["k"]')
        self.assertEqual(self.step({"k": "v"}), "sent")

class Universe(unittest.TestCase):
    def test_newest_fetch_wins_then_seed(self):
        old, new = {"url": "https://a", "fetched_at": "2026-05-01"}, {"url": "https://b", "fetched_at": "2026-11-01"}
        self.assertEqual(universe.pick(old, new, "https://s")[1]["url"], "https://b")
        self.assertEqual(universe.pick(None, None, "https://s")[0], "seed")
        self.assertIsNone(universe.pick(None, None, None))

if __name__ == "__main__":
    unittest.main()
