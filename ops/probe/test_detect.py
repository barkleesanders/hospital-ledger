import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import detect, probe

def row(u, sha="a", total=10, status=206, upd=None):
    return {"url": u, "status": status, "total": total, "head_sha": sha, "updated_on": upd}

class Detect(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.web = {}
        json.dump({c: {"url": f"https://h.test/{c}", "source_updated": "2026-01-01", "published": True} for c in ("000001", "000002", "150042")},
                  open(f"{self.d}/universe.json", "w"))
        probe.run_worker = lambda urls, *a, **k: [self.web.get(u, row(u)) for u in urls]
        probe.run_direct = lambda urls, *a, **k: [self.web.get(u, row(u)) for u in urls]
    def run_(self, *extra):
        sys.argv = ["detect", "--dir", self.d, *extra]; rc = detect.main()
        return rc, json.load(open(f"{self.d}/report.json")) if not extra else None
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

if __name__ == "__main__":
    unittest.main()
