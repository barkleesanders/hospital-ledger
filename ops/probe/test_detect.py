import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detect, probe

def row(u, sha="a", total=10, status=206, upd=None):
    return {"url": u, "status": status, "total": total, "head_sha": sha, "updated_on": upd}

class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.web = {}
        json.dump({c: {"url": f"https://h.test/{c}", "source_updated": "2026-01-01", "published": True} for c in ("000001", "000002", "150042")},
                  open(f"{self.d}/universe.json", "w"))
        probe.run_worker = lambda urls, *a, **k: [self.web.get(u, row(u)) for u in urls]
        probe.run_direct = lambda urls, *a, **k: [self.web.get(u, row(u)) for u in urls]
        self.mini, self.mini_calls = {}, []
        def run_mini(urls, prefer=None):
            self.mini_calls.append((list(urls), dict(prefer or {})))
            return [self.mini.get(u, row(u, status=None)) for u in urls]
        probe.run_mini = run_mini
    def run_(self, *extra):
        sys.argv = ["detect", "--dir", self.d, *extra]; rc = detect.main()
        return rc, json.load(open(f"{self.d}/report.json")) if not extra else None
class Detect(Base):
    def test_flow(self):
        u = "https://h.test/000001"
        rc, r = self.run_(); self.assertEqual((rc, r["baselined"], r["changed"], r["urls"]), (0, 2, 0, 2))  # 150042 excluded
        self.web[u] = row(u, sha="b", upd="2026-05-01")
        rc, r = self.run_(); self.assertEqual((r["changed"], r["stale_vs_published"]), (1, 1))
        rc, r = self.run_(); self.assertEqual(r["changed"], 1)          # stays changed until acked
        json.dump(json.load(open(f"{self.d}/changed.json")), open(f"{self.d}/ack.json", "w"))
        self.web[u] = row(u, sha="c"); self.run_()                       # changed again before the ack
        self.run_("--ack", f"{self.d}/ack.json"); rc, r = self.run_(); self.assertEqual(r["changed"], 1)
        json.dump(json.load(open(f"{self.d}/changed.json")), open(f"{self.d}/ack.json", "w"))
        self.web[u] = row(u, status=503)
        probe.run_direct = probe.run_worker = lambda urls, *a, **k: [self.web.get(x, row(x)) for x in urls]
        self.run_(); self.assertIn(u, open(f"{self.d}/changed.json").read())   # survives a bad day
        del self.web[u]; self.web[u] = row(u, sha="c")
        self.run_("--ack", f"{self.d}/ack.json"); rc, r = self.run_(); self.assertEqual(r["changed"], 0)
    def test_outage_fails_closed(self):
        self.run_(); before = open(f"{self.d}/state.json").read()
        for c in ("000001", "000002"):
            u = f"https://h.test/{c}"; self.web[u] = row(u, status=None)
        rc, r = self.run_(); self.assertEqual(rc, 2); self.assertIn("exception", r)
        self.assertEqual(open(f"{self.d}/state.json").read(), before)

    def test_stale_universe_is_loud(self):
        os.utime(f"{self.d}/universe.json", (0, 0))
        rc, r = self.run_(); self.assertEqual(rc, 2); self.assertIn("universe.json", r["exception"])

    def test_worker_down_is_loud(self):
        probe.run_worker = lambda urls, *a, **k: [dict(row(u, status=None), error="shard: HTTPError 401") for u in urls]
        rc, r = self.run_(); self.assertEqual(rc, 2); self.assertIn("Worker lane failed", r["exception"])

class PublishedDate(Base):
    """state.json keeps the date of the published bytes while a newer version of the same URL waits."""
    def test_change_keeps_the_published_date_until_ack(self):
        u = "https://h.example/a.csv"
        json.dump({"000001": {"url": u}}, open(f"{self.d}/universe.json", "w"))
        state = lambda: json.load(open(f"{self.d}/state.json"))["urls"][u]
        import unittest.mock as mock
        def pas(date, sha):
            row = {"url": u, "status": 200, "total": 10, "head_sha": sha, "updated_on": date}
            with mock.patch.object(detect.probe, "run_worker", return_value=[row]), \
                 mock.patch.object(detect.probe, "run_direct", side_effect=lambda urls, n: [row for _ in urls]), \
                 mock.patch.object(detect.sys, "argv", ["detect.py", "--dir", self.d]), mock.patch("builtins.print"):
                self.assertEqual(detect.main(), 0)
        pas("2026-03-21", "a")
        self.assertEqual(state()["consumed_updated_on"], "2026-03-21")
        legacy = json.load(open(f"{self.d}/state.json")); del legacy["urls"][u]["consumed_updated_on"]
        json.dump(legacy, open(f"{self.d}/state.json", "w"))
        pas("2024-10-14", "b")                                  # an older file put back at the same URL
        self.assertEqual((state()["updated_on"], state()["consumed_updated_on"]), ("2024-10-14", "2026-03-21"))
        json.dump([{"url": u, "total": 10, "head_sha": "b"}], open(f"{self.d}/ack.json", "w"))
        with mock.patch.object(detect.sys, "argv", ["detect.py", "--dir", self.d, "--ack", f"{self.d}/ack.json"]):
            self.assertEqual(detect.main(), 0)
        self.assertEqual(state()["consumed_updated_on"], "2024-10-14")

    def test_a_date_unreadable_at_baseline_is_filled_later(self):
        u = "https://h.test/000001"
        state = lambda: json.load(open(f"{self.d}/state.json"))["urls"][u]
        self.web[u] = row(u)
        self.run_()
        self.assertIsNone(state()["consumed_updated_on"])
        self.web[u] = row(u, upd="2026-01-01")
        self.run_()
        self.assertEqual(state()["consumed_updated_on"], "2026-01-01")

class MiniLeg(Base):
    U = "https://h.test/000001"
    def setUp(self):
        super().setUp()
        self.web[self.U] = row(self.U, status=403)        # Worker and this host are refused
        self.mini[self.U] = dict(row(self.U), method="curl-chrome")
        json.dump([{"url": self.U, "ccns": ["000001"], "status": "readable-from-mini"},
                   {"url": "https://h.test/000002", "ccns": ["000002"], "status": "skipped-unreadable"}],
                  open(f"{self.d}/unreadable.json", "w"))
    def state(self): return json.load(open(f"{self.d}/state.json"))["urls"]

    def test_baseline_entry_is_consumable_and_sticky(self):
        rc, r = self.run_(); self.assertEqual((rc, r["mini_leg"], r["mini_read"], r["baselined"]), (0, 1, 1, 2))
        s = self.state()[self.U]
        self.assertEqual(s["seen"], {"total": 10, "head_sha": "a"}); self.assertTrue(s["mini_leg"])
        self.assertEqual(self.mini_calls[0][0], [self.U])            # only listed URLs go to the Mini
        os.remove(f"{self.d}/unreadable.json"); self.mini_calls.clear()  # unreadable.py rewrote the list
        self.run_(); self.assertEqual(self.mini_calls[0], ([self.U], {self.U: "curl-chrome"}))

    def test_change_confirmed_through_mini(self):
        self.run_()
        self.mini[self.U] = dict(row(self.U, sha="b", upd="2026-05-01"), method="curl-chrome")
        self.mini_calls.clear(); rc, r = self.run_()
        self.assertEqual((r["changed"], r["stale_vs_published"], r["volatile"]), (1, 1, 0))
        self.assertEqual(len(self.mini_calls), 3)                    # probe + two confirms
        self.assertEqual(json.load(open(f"{self.d}/changed.json"))[0]["head_sha"], "b")

    def test_volatile_mini_page_not_flagged(self):
        self.run_(); n = []
        def run_mini(urls, prefer=None):
            n.append(1); return [dict(row(u, sha=f"v{len(n)}"), method="curl-hl") for u in urls]
        probe.run_mini = run_mini
        rc, r = self.run_(); self.assertEqual((r["changed"], r["volatile"]), (0, 1))

    def test_mini_away_is_loud_and_keeps_state(self):
        self.run_(); before = self.state()[self.U]; self.mini.clear()
        d = json.load(open(f"{self.d}/state.json")); d["best_share"] = 0   # in the real universe the leg is ~1%
        json.dump(d, open(f"{self.d}/state.json", "w"))
        rc, r = self.run_(); self.assertEqual(rc, 2); self.assertIn("Mini leg", r["exception"])
        self.assertEqual(r["mini_failed"], [self.U])
        self.assertEqual(self.state()[self.U], before)

    def test_url_the_worker_reads_again_is_not_a_mini_failure(self):
        self.run_(); del self.web[self.U]; self.mini_calls.clear()
        rc, r = self.run_(); self.assertEqual((rc, r["mini_sent"], r["mini_failed"]), (0, 0, []))
        self.assertTrue(self.state()[self.U]["mini_leg"])

    def test_mini_only_merges(self):
        self.run_(); best = json.load(open(f"{self.d}/state.json"))["best_share"]
        other = "https://h.test/000002"
        self.web[other] = row(other, sha="z"); self.run_()           # an unrelated pending change
        json.dump([{"ccn": "999999", "url": "x"}], open(f"{self.d}/stale.json", "w"))
        report = open(f"{self.d}/report.json").read()
        self.mini[self.U] = dict(row(self.U, sha="b", upd="2026-05-01"), method="curl-chrome")
        sys.argv = ["detect", "--dir", self.d, "--mini-only"]; self.assertEqual(detect.main(), 0)
        self.assertEqual({e["url"] for e in json.load(open(f"{self.d}/changed.json"))}, {self.U, other})
        self.assertEqual({e["ccn"] for e in json.load(open(f"{self.d}/stale.json"))}, {"999999", "000001"})
        self.assertEqual(open(f"{self.d}/report.json").read(), report)
        self.assertEqual(json.load(open(f"{self.d}/state.json"))["best_share"], best)

class MiniSelect(Base):
    def test_consumer_selects_a_mini_baselined_stale_url(self):
        import consume
        u = "https://h.test/000001"
        self.web[u] = row(u, status=403)
        self.mini[u] = dict(row(u, upd="2026-05-01"), method="curl-hl")
        json.dump([{"url": u, "status": "readable-from-mini"}], open(f"{self.d}/unreadable.json", "w"))
        self.run_()
        consume.S = self.d
        self.assertEqual(consume.select(5, None, set(), {"000001": "A"}, 0),
                         [{"ccn": "000001", "name": "A", "url": u, "why": "stale", "total": 10, "head_sha": "a"}])

class MiniRow(unittest.TestCase):
    def test_same_fingerprint_as_other_lanes(self):
        import base64, hashlib
        head = b'{"hospital_name":"x","last_updated_on":"2026-03-01"}'
        r = probe.mini_row({"url": "u", "status": 206, "head": base64.b64encode(head).decode()})
        self.assertEqual((r["head_sha"], r["updated_on"], r["html"]), (hashlib.sha256(head).hexdigest(), "2026-03-01", False))
        self.assertNotIn("head", r)

if __name__ == "__main__":
    unittest.main()
