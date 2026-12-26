#!/usr/bin/env python3
"""hl_r2_guard: a publish built on an older copy of live is refused; a newer one passes."""
import io, json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hl_r2_guard as G
import r2_put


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


class GuardFetch(unittest.TestCase):
    """The VM proxy cuts GET bodies short; the guard's read resumes, stays bounded, fails closed."""

    def fetch(self, piece):
        body = b"x" * 1000

        class R(io.BytesIO):
            def __init__(self, start):
                super().__init__(body[start:start + piece])
                self.status = 206 if start else 200
                self.headers = {"Content-Length": str(len(body) - start), "ETag": '"e-1"',
                                "Content-Range": f"bytes {start}-999/1000"}

        def opened(method, key, **kw):
            return R(int((kw.get("extra_headers") or {}).get("range", "bytes=0-")[6:-1]))

        with mock.patch.object(r2_put, "_open_signed", opened), mock.patch.object(r2_put.time, "sleep"):
            return body, r2_put._fetch_live("meta/summary.json")

    def test_cut_off_download_is_resumed(self):
        body, got = self.fetch(300)
        self.assertEqual(got, (body, '"e-1"'))

    def test_no_progress_raises(self):
        with self.assertRaises(OSError):
            self.fetch(0)


if __name__ == "__main__":
    unittest.main()
