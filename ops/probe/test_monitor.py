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
    def test_alert_once_and_retry_when_undelivered(self):
        p = os.path.join(tempfile.mkdtemp(), "a.json"); sent = []
        self.assertEqual(monitor.step({"k": "v"}, p, lambda t: False), "send-failed")
        self.assertEqual(monitor.step({"k": "v"}, p, lambda t: sent.append(t) or True), "sent")
        self.assertEqual(monitor.step({"k": "v"}, p, lambda t: sent.append(t) or True), "duplicate")
        self.assertEqual((monitor.step({}, p), len(sent)), ("healthy", 1))

class Universe(unittest.TestCase):
    def test_newest_fetch_wins_then_seed(self):
        old, new = {"url": "https://a", "fetched_at": "2026-05-01"}, {"url": "https://b", "fetched_at": "2026-11-01"}
        self.assertEqual(universe.pick(old, new, "https://s")[1]["url"], "https://b")
        self.assertEqual(universe.pick(None, None, "https://s")[0], "seed")
        self.assertIsNone(universe.pick(None, None, None))

if __name__ == "__main__":
    unittest.main()
