#!/usr/bin/env python3
"""hl_r2_guard: a publish built on an older copy of live is refused; a newer one passes."""
import json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hl_r2_guard as G


class Guard(unittest.TestCase):
    def check(self, key, live, new, env=None):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            json.dump(new, f)
        self.addCleanup(os.remove, f.name)
        return G.check([(f.name, key)], lambda k: (json.dumps(live).encode(), "e") if k == key else (None, None), env or {})[0]

    def price(self, day, n):
        return {"source_updated": day, "items": [{}] * n}

    def test_older_date_and_fewer_rows_refused(self):
        live = self.price("2026-12-01", 10)
        self.assertTrue(self.check("prices/000001.json", live, self.price("2026-11-01", 10)))
        self.assertTrue(self.check("prices/000001.json", live, self.price("2026-12-01", 9)))

    def test_newer_passes_and_takedown_needs_opt_in(self):
        live = self.price("2026-12-01", 10)
        self.assertEqual(self.check("prices/000001.json", live, self.price("2026-12-02", 12)), [])
        index = {"hospitals": [{"ccn": "000001", "n": 10}]}
        self.assertTrue(self.check("prices/index.json", index, {"hospitals": []}))
        self.assertEqual(self.check("prices/index.json", index, {"hospitals": []}, {"HL_R2_ALLOW_TAKEDOWN": "000001"}), [])

    def test_stale_summary_refused(self):
        old = {"generated_at": "2026-12-01T00:00:00Z"}
        self.assertTrue(self.check("meta/manifest.json", {"generated_at": "2026-12-02T00:00:00Z"}, old))

    def test_unreadable_live_fails_closed(self):
        def boom(key):
            raise OSError("no route")
        self.assertTrue(G.check([(__file__, "prices/index.json")], boom, {})[0])


if __name__ == "__main__":
    unittest.main()
