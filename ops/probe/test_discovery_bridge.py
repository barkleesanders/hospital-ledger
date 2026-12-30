#!/usr/bin/env python3
"""Discovery intake and follow-main: offline checks."""
import gzip, io, json, os, shutil, sqlite3, subprocess, sys, tarfile, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import unittest.mock
import consume, discovery_bridge as B, follow_main as F

U = "https://h.example/"
DENY = {("999999", U + "other.csv"), ("000004", U + "000004-new.csv")}


def make_db(path, rows):
    plain = path + ".plain"
    db = sqlite3.connect(plain)
    db.execute("create table mrf_seed (ccn text, mrf_url text, mrf_url_status text, entry_date text)")
    db.executemany("insert into mrf_seed values (?,?,?,?)", rows)
    db.commit(); db.close()
    with open(plain, "rb") as s, gzip.open(path, "wb") as d: d.write(s.read())


def make_bundle(path, text):
    with tarfile.open(path, "w:gz") as tf:
        data = text.encode()
        info = tarfile.TarInfo("hl-fleet/adjudicated_holds.txt"); info.size = len(data)
        tf.addfile(info, io.BytesIO(data))


class Bridge(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db, self.bundle = os.path.join(self.d, "db.gz"), os.path.join(self.d, "state.tar.gz")
        new = "promoted-2026-12-29"
        make_db(self.db, [(c, U + c + "-new.csv", new, "t") for c in
                          ["000001", "000002", "000003", "000004", "000005", "150042"]]
                + [("000006", U + "old.csv", "promoted-2026-10-25", "t"), ("000007", U + "seed.csv", "up", "t")])
        make_bundle(self.bundle, "000003 adjudicated\n")

    def run_merge(self, **kw):
        self.uni = {"000001": {"url": U + "publisher.csv", "from": "r2", "published": True}}
        judge = lambda c, u, r: ("wrong", "state", None, None) if c == "000005" else ("ok", "address-anchored", 10, "sha" + c)
        with mock.patch.object(B, "deny_pairs", lambda: DENY):
            return B.merge(self.d, self.uni, {"000001"}, db=self.db, bundle=self.bundle, registry={}, judge=judge,
                           declared=lambda u: "2026-03-21", **kw)

    def test_new_urls_enter_and_publisher_urls_are_kept(self):
        counts = self.run_merge()
        self.assertEqual(self.uni["000001"]["url"], U + "publisher.csv")
        self.assertEqual(self.uni["000002"]["url"], U + "000002-new.csv")
        for c in ("000003", "000004", "150042", "000006", "000007"): self.assertNotIn(c, self.uni)
        with open(os.path.join(self.d, "candidates.json")) as f: got = {e["ccn"]: e for e in json.load(f)}
        self.assertEqual(sorted(got), ["000001", "000002"])          # 000005 refused by the identity gate
        self.assertTrue(got["000001"]["published"]); self.assertFalse(got["000002"]["published"])
        self.assertEqual((got["000001"]["floor"], got["000002"]["floor"]), ("2026-03-21", ""))
        self.assertEqual((counts["entered_universe"], counts["kept_publisher_url"], counts["held_or_denied"], counts["refused"]), (2, 1, 3, 1))

    def test_a_live_ccn_is_never_written_into_the_universe(self):
        self.uni = {}
        with mock.patch.object(B, "deny_pairs", lambda: DENY):
            B.merge(self.d, self.uni, {"000001"}, db=self.db, bundle=self.bundle, registry={},
                    judge=lambda c, u, r: ("ok", "a", 10, "s"), declared=lambda u: "")
        self.assertNotIn("000001", self.uni); self.assertIn("000002", self.uni)
        with open(os.path.join(self.d, "candidates.json")) as f:
            self.assertIn("000001", [e["ccn"] for e in json.load(f)])

    def test_unreadable_discovery_or_holds_fails_closed(self):
        for path, body in ((self.db, b"not a gzip"), (self.bundle, b"not a tar")):
            with open(path, "rb") as f: good = f.read()
            with open(path, "wb") as f: f.write(body)
            with self.assertRaises(Exception): self.run_merge()
            self.assertFalse(os.path.exists(os.path.join(self.d, "candidates.json")))
            with open(path, "wb") as f: f.write(good)
        os.remove(self.db)
        with self.assertRaises(Exception): self.run_merge()

    def test_universe_keeps_the_old_file_and_says_so(self):
        import universe, sqlite3 as s3
        seed = os.path.join(self.d, "seed.db")
        db = s3.connect(seed); db.execute("create table mrf_seed (ccn text, mrf_url text)"); db.commit(); db.close()
        with open(os.path.join(self.d, "universe.json"), "w") as f: f.write('{"old": 1}')
        get = lambda url, data=None, headers=None: ({"hospitals": [{"ccn": "000001"}]} if url == universe.INDEX
                                                    else {"rows": [{"ccn": "000001", "url": U + "p.csv"}]})
        with mock.patch.object(universe, "get", get), mock.patch.object(universe, "mini_urls", lambda: {}), \
                mock.patch.object(universe, "STATE", self.d), mock.patch.object(universe, "SEED_DB", seed), \
                mock.patch.object(B, "DB", os.path.join(self.d, "absent.gz")), \
                mock.patch("builtins.open", _token(open)):
            with self.assertRaises(SystemExit) as e: universe.main()
        self.assertIn("DISCOVERY BRIDGE FAILED", str(e.exception))
        with open(os.path.join(self.d, "universe.json")) as f: self.assertEqual(f.read(), '{"old": 1}')
        self.assertTrue(os.path.exists(os.path.join(self.d, "discovery-failed")))


def _token(real):
    return lambda path, *a, **k: io.StringIO("t") if str(path).endswith("hl-probe/token") else real(path, *a, **k)


class Batch(unittest.TestCase):
    def take(self, denied=frozenset(DENY), skips=None, limit=9, holds=(), room=10**9):
        cands = [{"ccn": c, "url": U + c + "-new.csv", "total": 10, "head_sha": "h"} for c in ["000001", "000002", "000003", "000004"]]
        jobs, left = consume.discovery_batch(cands, None, set(holds), {"000001": "Live"}, {c: {"name": "N"} for c in ["000002", "000003", "000004"]},
                                             denied, skips or {}, tempfile.mkdtemp(), limit, room, 1000.0)
        return {j["ccn"]: j for j in jobs}, left

    def test_listed_ccn_refreshes_and_unlisted_uses_the_restore_path(self):
        jobs, left = self.take(holds=["000003"])
        self.assertEqual({c: j["why"] for c, j in jobs.items()}, {"000001": "discovery", "000002": "restore"})
        self.assertIn("hold", left["000003"]); self.assertIn("denied", left["000004"])

    def test_a_file_older_than_the_publishers_is_held(self):
        import mini_consume as mc
        job = {"ccn": "000001", "why": "discovery", "floor": "2026-03-21"}
        new = {"rows": 5, "priced_share": 1.0, "source_updated": "2024-10-14"}
        d = tempfile.mkdtemp(); os.makedirs(os.path.join(d, "out"))
        with open(os.path.join(d, "out", "000001.json.gz"), "wb") as f: f.write(gzip.compress(b"{}"))
        with mock.patch.object(mc, "canonical_stats", lambda p: new), mock.patch.object(mc, "get", lambda p: b"{}"):
            self.assertIn("older than", mc.validate(job, d)["hold"])
            new["source_updated"] = "2026-04-01"
            self.assertNotIn("hold", mc.validate(job, d))

    def test_bounds_skips_and_unreadable_deny_list(self):
        jobs, left = self.take(denied={("000001", U + "000001-new.csv")})      # a denied pair on a listed CCN
        self.assertNotIn("000001", jobs); self.assertIn("denied", left["000001"])
        self.assertEqual(self.take(denied=None)[0], {})
        self.assertEqual(sorted(self.take(limit=1)[0]), ["000001"])
        self.assertEqual(self.take(room=5)[0], {})
        skip = {"000001:discovery": {"url": U + "000001-new.csv", "head_sha": "h", "at": 1000.0}}
        self.assertNotIn("000001", self.take(skips=skip)[0])

    def test_ack_ignores_discovery_and_restore_jobs(self):
        consume.S = d = tempfile.mkdtemp()
        with mock.patch.object(consume.subprocess, "run"):
            self.assertEqual(consume.ack([{"ccn": "000001", "why": "discovery", "url": "u", "total": 1, "head_sha": "h"}], {"000001"}), 0)
        self.assertEqual(consume.load("published.json", {}), {})


def tarball(files):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name); info.size = len(data); info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return b.getvalue()


def deny_doc(n):
    return json.dumps({"version": 1, "entries": [{"ccn": str(i), "source_url": "u"} for i in range(n)]}).encode()


class Follow(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.root, self.state = os.path.join(d, "app"), os.path.join(d, "state.json")
        os.makedirs(self.root)
        self.files = {"run.sh": b"echo 1\n", "universe.py": b"x = 1\n", "cloud_consume.py": b"", "follow_main.py": b"",
                      # gate and publish-tree code comes from scripts/ on main; required, so a main without it is refused
                      **{n: b"" for n in ("hl_publish_gate.py", "hl_admission.py", "build_site_data.py")}}

    def go(self, sha, deny=2, fail=False, **change):
        files = {os.path.normpath("ops/probe/" + k): v for k, v in {**self.files, **change}.items()}
        files.update({"scripts/hl_r2_guard.py": b"", "scripts/hl_identity_denylist.json": deny_doc(deny)})

        def fetch(have, paths):
            if fail: raise RuntimeError("Mini courier rc=255")
            return sha, b"" if have == sha else tarball(files)
        return F.follow("probe", self.root, self.state, fetch)

    def read(self, name):
        with open(os.path.join(self.root, name), "rb") as f: return f.read()

    def test_installs_main_then_keeps_last_good_on_any_failure(self):
        ok, line = self.go("a" * 40)
        self.assertTrue(ok, line); self.assertEqual(self.read("universe.py"), b"x = 1\n")
        self.assertIn("current", self.go("a" * 40)[1])
        for kw in ({"fail": True}, {"universe.py": b"def (:\n"}, {"deny": 1}, {"run.sh": b"if\n"}):
            ok, line = self.go("b" * 40, **kw)
            self.assertFalse(ok); self.assertIn("FOLLOW-MAIN FAILED", line); self.assertIn("aaaaaaaaaa", line)
            self.assertEqual(self.read("universe.py"), b"x = 1\n")
        ok, line = self.go("c" * 40, **{"universe.py": b"x = 2\n"})
        self.assertTrue(ok, line); self.assertEqual(self.read("universe.py"), b"x = 2\n")

    def test_a_file_newly_listed_is_installed_although_main_did_not_move(self):
        with unittest.mock.patch.object(F, "GATES", tuple(n for n in F.GATES if n != "slim_parsed.py")):
            self.go("a" * 40, **{"../../scripts/slim_parsed.py": b"x = 1\n"})
        self.assertFalse(os.path.exists(os.path.join(self.root, "slim_parsed.py")))
        ok, line = self.go("a" * 40, **{"../../scripts/slim_parsed.py": b"x = 1\n"})
        self.assertTrue(ok, line); self.assertEqual(self.read("slim_parsed.py"), b"x = 1\n")
        self.assertIn("current", self.go("a" * 40)[1])

    def test_the_submissions_job_finds_every_module_in_the_flat_copy(self):
        repo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
        with tempfile.TemporaryDirectory() as flat:
            for sub in ("ops/probe", "scripts"):
                for name in os.listdir(os.path.join(repo, sub)):
                    to = F.layout("probe", f"{sub}/{name}")
                    if to and os.path.isfile(os.path.join(repo, sub, name)):
                        shutil.copy(os.path.join(repo, sub, name), os.path.join(flat, to))
            r = subprocess.run([sys.executable, "-B", "-c", "import sys; sys.path[:] = [p for p in sys.path if p] + ['.']\n"
                                "import process_submissions, mrf_parse, cloud_consume, mini_consume, consume, sync_state, r2_cloud"],
                               cwd=flat, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])

    def test_interrupted_install_does_not_block_later_updates(self):
        self.go("a" * 40)
        real = os.replace

        def die(src, dst):
            if dst.endswith("universe.py"): raise OSError("disk full")
            real(src, dst)
        with mock.patch.object(F.os, "replace", die):
            ok, _ = self.go("b" * 40, **{"run.sh": b"echo 2\n", "universe.py": b"x = 2\n"})
        self.assertFalse(ok); self.assertEqual(self.read("run.sh"), b"echo 2\n")
        ok, line = self.go("c" * 40, **{"run.sh": b"echo 3\n", "universe.py": b"x = 3\n"})
        self.assertTrue(ok, line); self.assertEqual(self.read("universe.py"), b"x = 3\n")

    def test_hand_edit_is_not_overwritten(self):
        self.go("a" * 40)
        with open(os.path.join(self.root, "universe.py"), "wb") as f: f.write(b"hotfix = 1\n")
        ok, line = self.go("b" * 40, **{"universe.py": b"x = 2\n"})
        self.assertFalse(ok); self.assertIn("by hand", line)
        self.assertEqual(self.read("universe.py"), b"hotfix = 1\n")
        ok, line = self.go("c" * 40, **{"universe.py": b"hotfix = 1\n"})      # merged: updates again
        self.assertTrue(ok, line)


if __name__ == "__main__":
    unittest.main()
