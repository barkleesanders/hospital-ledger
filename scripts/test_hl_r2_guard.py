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


class IdentityDenylist(unittest.TestCase):
    """A (CCN, source file) pair on the identity deny list can never be left live (070028, 2026-12-27)."""
    WRONG = "https://www.example-system.org/charges/250965547_saint-vincent-health-center_standardcharges.csv"
    RIGHT = "https://www.example-hospital.org/060646966_st-vincents-medical-center_standardcharges.csv"
    ENTRY = {"ccn": "070028", "source_url": WRONG, "registry_name": "ST VINCENT'S MEDICAL CENTER",
             "file_name": "SAINT VINCENT HEALTH CENTER", "file_address": "232 WEST 25TH STREET, ERIE, PA 16544",
             "reason": "name-mismatch-address-contradicts", "decided": "2026-12-28 test fixture"}

    def run_check(self, batch, live, entries=None, env=None, deny_path=None):
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        pairs = []
        for i, (key, doc) in enumerate(batch.items()):
            p = os.path.join(d, f"b{i}.json")
            with open(p, "w") as f:
                json.dump(doc, f)
            pairs.append((p, key))
        if deny_path is None:
            deny_path = os.path.join(d, "deny.json")
            with open(deny_path, "w") as f:
                json.dump({"version": 1, "entries": [self.ENTRY] if entries is None else entries}, f)
        fetch = lambda k: (json.dumps(live[k]).encode(), "e") if k in live else (None, None)
        with mock.patch.object(G, "DENYLIST", deny_path):     # the list beside the guard, never an env path
            return G.check(pairs, fetch, dict(env or {}))[0]

    def price(self, url, n=3, day="2026-12-01"):
        return {"ccn": "070028", "source_url": url, "source_updated": day, "items": [{}] * n}

    def test_planted_wrong_hospital_price_file_is_refused(self):
        got = self.run_check({"prices/070028.json": self.price(self.WRONG)}, {})
        self.assertEqual(len(got), 1)
        self.assertIn("identity: 070028", got[0])
        self.assertIn("SAINT VINCENT HEALTH CENTER", got[0])

    def test_url_spelling_does_not_slip_past(self):
        spelled = self.WRONG.replace("https://www.example-system.org", "HTTPS://WWW.Example-System.ORG").replace("saint-vincent", "saint%2Dvincent")
        self.assertTrue(self.run_check({"prices/070028.json": self.price(spelled)}, {}))

    def test_correct_hospital_file_passes(self):
        self.assertEqual(self.run_check({"prices/070028.json": self.price(self.RIGHT)}, {}), [])

    def test_same_file_under_another_ccn_is_not_this_lists_business(self):
        other = dict(self.price(self.WRONG), ccn="390009")
        self.assertEqual(self.run_check({"prices/390009.json": other}, {}), [])

    def test_index_listing_the_live_wrong_file_is_refused_and_takedown_passes(self):
        live = {"prices/070028.json": self.price(self.WRONG),
                "prices/index.json": {"hospitals": [{"ccn": "070028", "n": 3}, {"ccn": "000001", "n": 1}]}}
        keep = {"hospitals": [{"ccn": "070028", "n": 3}, {"ccn": "000001", "n": 1}]}
        got = self.run_check({"prices/index.json": keep}, live)   # even an unchanged index
        self.assertTrue(any("identity: index would list 070028" in p for p in got), got)
        gone = {"hospitals": [{"ccn": "000001", "n": 1}]}
        self.assertEqual(self.run_check({"prices/index.json": gone}, live, env={"HL_R2_ALLOW_TAKEDOWN": "070028"}), [])

    def test_no_env_opt_out(self):
        env = {"HL_R2_ALLOW_TAKEDOWN": "070028", "HL_R2_ALLOW_ROW_DROP": "070028", "HL_R2_ALLOW_OLDER_SOURCE": "070028"}
        self.assertTrue(self.run_check({"prices/070028.json": self.price(self.WRONG)}, {}, env=env))

    def test_no_env_redirect_to_another_list(self):
        """2026-12-28: HL_IDENTITY_DENYLIST aimed at an empty list was an opt-out. The guard ignores it."""
        with tempfile.TemporaryDirectory() as d:
            empty = os.path.join(d, "empty.json")
            with open(empty, "w") as f:
                json.dump({"version": 1, "entries": []}, f)
            got = self.run_check({"prices/070028.json": self.price(self.WRONG)}, {}, env={"HL_IDENTITY_DENYLIST": empty})
        self.assertTrue(any("identity" in p for p in got), got)

    def test_empty_list_fails_closed(self):
        ok = {"prices/000001.json": {"source_url": self.RIGHT, "items": [{}]}}
        self.assertTrue(self.run_check(ok, {}, entries=[]))

    def test_missing_or_invalid_list_fails_closed(self):
        ok = {"prices/000001.json": {"source_url": self.RIGHT, "items": [{}]}}
        self.assertTrue(self.run_check(ok, {}, deny_path="/nonexistent/deny.json"))
        self.assertTrue(self.run_check(ok, {}, entries=[{"ccn": "070028"}]))
        self.assertTrue(self.run_check(ok, {}, entries=[dict(self.ENTRY, source_url="not a url")]))
        self.assertTrue(self.run_check(ok, {}, entries=[self.ENTRY, self.ENTRY]))
        self.assertEqual(self.run_check(ok, {}), [])

    def test_shipped_list_is_valid(self):
        G.load_denylist()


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
