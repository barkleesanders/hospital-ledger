#!/usr/bin/env python3
"""The Daytona check never holds the token and uploads nothing; the upload from here is exactly the checked files, guarded."""
import contextlib, gzip, hashlib, http.client, io, json, os, sys, tarfile, tempfile, threading, types, unittest, urllib.error, urllib.request
from unittest import mock

os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp())
os.environ.update(HL_DISK_ROOTS=tempfile.mkdtemp(), HL_DISK_BOOK=os.path.join(tempfile.mkdtemp(), "claims.json"), HL_DISK_WAIT_S="0", HL_DISK_RESERVE_BYTES="1")      # not this host's disk
HERE = os.path.dirname(os.path.abspath(__file__)); SCRIPTS = os.path.join(HERE, "..", "..", "scripts")
sys.path[:0] = [HERE, SCRIPTS]
import cloud_consume, daytona_publish as D, daytona_reparse, hl_r2_guard, preslim, r2_cloud, snapshot_site

C = "010001"
PRICE, INDEX, MANIFEST = f"prices/{C}.json", "prices/index.json", "meta/manifest.json"
dump = lambda o: json.dumps(o).encode()
sha = lambda b: hashlib.sha256(b).hexdigest()


def site(items, day, at, others=()):
    """A small, self-consistent set of live objects."""
    rows = [{"ccn": C, "n": items}, *({"ccn": c, "n": 1} for c in others)]
    o = {PRICE: dump({"source_url": "https://h.example/a.csv", "source_updated": day, "items": [{}] * items}), INDEX: dump({"hospitals": rows}),
         "meta/hospitals.json": dump([{"ccn": C}]),
         "meta/summary.json": dump({"generated_at": at, "standardized_price_index_hospitals": len(rows), "standardized_price_hospitals": len(rows),
                                    "standardized_price_rows": items + len(others), "total_facilities": 1, "cms_required_total": 0, "compliant": 0})}
    for c in others: o[f"prices/{c}.json"] = dump({"source_url": "https://h.example/other.csv", "items": [{}]})
    o[MANIFEST] = dump({"generated_at": at, "artifacts": {k: {"sha256": sha(o[k])} for k in (INDEX, "meta/hospitals.json", "meta/summary.json")}})
    return o


class Fake(unittest.TestCase):
    """A stand-in for the hl-publish Worker and the site: snapshot_site over a directory of `live` objects."""
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.live = site(2, "2026-01-01", "2026-12-01T00:00:00Z", ("010002",))
        snap, self.over = os.path.join(self.d, "live"), os.path.join(self.d, "written")
        os.makedirs(snap); known = {"prices/999999.json": None}
        for i, (k, b) in enumerate(self.live.items()):
            with open(os.path.join(snap, str(i)), "wb") as f: f.write(b)
            known[k] = {"etag": f"e{i}", "size": len(b), "file": str(i), "sha256": sha(b)}
        self.known = known
        with open(os.path.join(snap, "index.json"), "w") as f: json.dump(known, f)
        srv = snapshot_site.serve(snap, self.over, 0); self.url = f"http://127.0.0.1:{srv.server_port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start(); self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        for p in (mock.patch.dict(os.environ, HL_PUBLISH_URL=self.url, HL_PUBLISH_TOKEN="secret-token", PYTHONPATH=SCRIPTS),
                  mock.patch.object(D.mc, "SITE", self.url), mock.patch.object(D.time, "sleep"), mock.patch.object(r2_cloud.time, "sleep")):
            p.start(); self.addCleanup(p.stop)

    def written(self):
        return sorted(os.path.relpath(os.path.join(d, n), self.over) for d, _, ns in os.walk(self.over) for n in ns)

    def sandbox(self, new, side=()):
        """The files a finished sandbox run would bring back."""
        work = tempfile.mkdtemp(dir=self.d)
        for k, b in [*new.items(), *side]:
            p = os.path.join(work, "overlay", k); os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f: f.write(b)
        return work

    def apply(self, work, published=(C,)):
        run = os.path.join(self.d, "r1"); os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, "log"), "w+") as log:
            rep = D.apply(run, work, self.known, {"published": list(published), "status": "published and verified live"}, log)
            log.seek(0); return rep, log.read()


class Snapshot(Fake):
    def get(self, path):
        try:
            with urllib.request.urlopen(self.url + path) as r: return r.status, r.read()
        except urllib.error.HTTPError as e: return e.code, b""

    def test_absent_is_404_and_never_read_fails(self):
        self.assertEqual(self.get("/api/prices/999999")[0], 404)
        self.assertEqual(self.get("/api/prices/123456")[0], 500)
        self.assertEqual(self.get("/o/meta/other.json")[0], 500)
        self.assertEqual(self.get(f"/api/prices/{C}?cb=1"), (200, self.live[PRICE]))

    def test_a_head_only_file_is_never_served_as_a_page(self):
        e = dict(self.known[PRICE], head=True)
        with open(os.path.join(self.d, "live", "index.json"), "w") as f: json.dump({PRICE: e}, f)
        srv = snapshot_site.serve(os.path.join(self.d, "live"), self.over, 0); self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start(); self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_port}"
        self.assertEqual(self.get(f"/api/prices/{C}")[0], 500); self.assertEqual(self.get(f"/o/{PRICE}")[0], 200)

    def test_writes_stay_in_the_overlay_and_honour_compare_and_swap(self):
        src = os.path.join(self.d, "x"); cas = os.path.join(self.d, "cas")
        with open(src, "wb") as f: f.write(b"new")
        with open(cas, "w") as f: json.dump({INDEX: "stale"}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.dict(os.environ, HL_CAS_FILE=cas): self.assertFalse(r2_cloud.put(src, INDEX))
            self.assertTrue(r2_cloud.put(src, INDEX))
            with mock.patch.object(r2_cloud, "PART", 2): self.assertTrue(r2_cloud.put(src, PRICE))      # multipart
            self.assertFalse(r2_cloud.put(src, "../../escape"))
        self.assertEqual(self.get("/data/prices/index.json")[1], b"new"); self.assertEqual(self.get(f"/api/prices/{C}")[1], b"new")
        self.assertFalse(os.path.exists(os.path.join(self.d, "escape")))

    def test_snapshot_reads_denied_listed_pages_by_their_head(self):
        with mock.patch.object(hl_r2_guard, "load_denylist", return_value={"010002": [], "010003": []}):
            known = D.snapshot(os.path.join(self.d, "s"), [C])
        self.assertEqual({k for k, v in known.items() if v["head"]}, {"prices/010002.json"})       # 010003 is not listed
        self.assertEqual(known[PRICE]["sha256"], sha(self.live[PRICE])); self.assertEqual(set(known), {*D.META, PRICE, "prices/010002.json"})


class Apply(Fake):
    def test_the_checked_files_go_live_rollback_first(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        rb = f"_pipeline/cloud/reparse/rollback/r1/{C}.json"
        rep, log = self.apply(self.sandbox(new, [(rb, self.live[PRICE])]))
        self.assertEqual((rep["status"], rep["published"]), ("published and verified live", [C]), log)
        self.assertEqual(self.written(), sorted([*new, rb]))
        self.assertLess(log.index("PUT " + PRICE), log.index("PUT " + INDEX)); self.assertLess(log.index("PUT " + INDEX), log.index("PUT " + MANIFEST))

    def refused(self, work, why, status="LIVE PUBLISH FAILED "):
        rep, log = self.apply(work)
        self.assertEqual(rep["published"], []); self.assertTrue(rep["status"].startswith(status), rep["status"]); self.assertIn(why, rep["status"] + log)
        self.assertEqual([k for k in self.written() if not k.startswith("_pipeline/")], [])

    def test_the_live_guard_still_refuses(self):
        new = site(1, "2026-01-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        self.refused(self.sandbox(new), "rows would drop", status="LIVE PUBLISH FAILED rc=1;")

    def test_a_live_change_since_the_snapshot_uploads_nothing(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        self.known[MANIFEST] = dict(self.known[MANIFEST], etag="older")
        work = self.sandbox(new, [("_pipeline/staging/r1/pending.json", b"{}")])
        self.refused(work, "live changed", status="live changed under us"); self.assertEqual(self.written(), [])    # nor a pending record
        with mock.patch.object(r2_cloud, "etag", side_effect=lambda k: self.known[k]["etag"]):       # changed between the two tests
            self.refused(self.sandbox(new), "live changed since the base was read", status="LIVE PUBLISH FAILED rc=1;")

    def test_an_interrupted_publish_stays_interrupted_when_live_moved(self):
        self.known[MANIFEST] = dict(self.known[MANIFEST], etag="older")
        with open(os.path.join(self.d, "log"), "w") as log:
            rep = D.apply(self.d, self.sandbox(site(3, "2026-02-01", "2026-12-02T00:00:00Z")), self.known, {"published": [C], "status": "x"}, log, "--resume")
        with open(os.path.join(self.d, "report.json"), "w") as f: json.dump(rep, f)
        self.assertFalse(cloud_consume.finished(self.d))

    def test_the_lock_is_held_until_the_read_back_is_done(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        order, get = [], D.mc.get
        with mock.patch.object(r2_cloud, "lock", side_effect=lambda a, *_: order.append(a) or True), \
             mock.patch.object(D.mc, "get", side_effect=lambda p: order.append("read") or get(p)): self.apply(self.sandbox(new))
        self.assertEqual((order[0], order[-1]), ("acquire", "release")); self.assertIn("read", order)

    def test_lock_or_rollback_failure_uploads_nothing(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        with mock.patch.object(r2_cloud, "lock", return_value=False): self.refused(self.sandbox(new), "lock held elsewhere")
        with mock.patch.object(r2_cloud, "put", return_value=False):
            self.refused(self.sandbox(new, [("_pipeline/staging/r1/pending.json", b"{}")]), "could not save")

    def test_files_must_match_the_report(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z")
        for work, pub in ((self.sandbox({**new, "prices/010009.json": b"{}"}), [C]), (self.sandbox(new), [C, "010009"]),
                          (self.sandbox({k: v for k, v in new.items() if k != MANIFEST}), [C]), (self.sandbox({**new, "submissions/x": b""}), [C]),
                          (self.sandbox(new, [(f"_pipeline/cloud/reparse/rollback/r1/{C}.json", b"not the live page")]), [C])):
            with self.assertRaises(RuntimeError): self.apply(work, pub)
        self.assertEqual(self.written(), [])

    def test_a_page_the_site_does_not_serve_is_not_published(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        with mock.patch.object(D.mc, "get", return_value=b"old"): rep, _ = self.apply(self.sandbox(new))
        self.assertEqual(rep["published"], []); self.assertTrue(rep["status"].startswith("uploaded but live read-back mismatched"))

    def test_an_unreadable_page_is_a_mismatch_not_a_crash(self):
        new = site(3, "2026-02-01", "2026-12-02T00:00:00Z", ("010002",)); del new["prices/010002.json"]
        for cut in (OSError("404"), http.client.IncompleteRead(b"")):
            for k in (INDEX, MANIFEST): self.known[k] = dict(self.known[k], etag=r2_cloud.etag(k), sha256=r2_cloud.get_sha256(k))
            for k in ("meta/summary.json", "meta/hospitals.json"): self.known[k] = dict(self.known[k], sha256=r2_cloud.get_sha256(k))
            with mock.patch.object(D.mc, "get", side_effect=cut): rep, _ = self.apply(self.sandbox(new))
            self.assertTrue(rep["status"].startswith("uploaded but live read-back mismatched"))


class Publish(unittest.TestCase):
    def setUp(self):
        self.run_ = tempfile.mkdtemp(); os.makedirs(os.path.join(self.run_, "prebuilt"))
        for n, b in (("jobs.json", json.dumps([{"ccn": C}])), ("reparse.jsonl", "")):
            with open(os.path.join(self.run_, n), "w") as f: f.write(b)

    def go(self, check, apply=None):
        with mock.patch.object(D, "snapshot", return_value={}), mock.patch.object(D, "check", side_effect=check), \
             mock.patch.object(D, "apply", side_effect=apply or AssertionError("apply called")), contextlib.redirect_stderr(io.StringIO()):
            return D.publish(self.run_, "bundle", "--live")

    def result(self, rc, rep, text="", oom=0):
        def check(run, bundle, mode, work, mem):
            self.mems.append(mem); os.makedirs(os.path.join(work, "run"))
            for n, b in (("rc", str(rc)), ("publish.log", text), ("oom", f"{oom}\n"), *([("run/report.json", json.dumps(rep))] if rep else [])):
                with open(os.path.join(work, n), "w") as f: f.write(b)
            return {}
        self.mems = []; return check

    def test_two_failed_sandboxes_leave_no_report(self):
        n = []
        self.assertEqual(self.go(lambda *a: n.append(1) or (_ for _ in ()).throw(RuntimeError("dt create rc=75"))), 1)
        self.assertEqual(len(n), 2); self.assertFalse(os.path.exists(os.path.join(self.run_, "report.json")))

    def test_held_batch_and_failed_check_never_reach_the_upload(self):
        self.assertEqual(self.go(self.result(0, {"published": [], "status": "every candidate held"})), 0)
        self.assertEqual(self.go(self.result(1, {"published": [], "status": "diff check failed: x"})), 1)
        self.assertEqual(self.mems, [daytona_reparse.MEM])

    def test_out_of_memory_is_tried_once_more_with_more(self):
        self.go(self.result(1, {"published": [], "status": "publisher dry run failed rc=3"}, "slim chunk rc=-9: "))
        self.assertEqual(self.mems, [daytona_reparse.MEM, 8])

    def test_a_batch_with_a_large_canonical_starts_in_the_larger_sandbox(self):
        import gzip
        path = os.path.join(self.run_, "prebuilt", "000001.json.gz"); os.makedirs(os.path.dirname(path), exist_ok=True)
        held = {"published": [], "status": "every candidate held"}
        for size, want, reason in ((2000, 8, "build: "), (1000, daytona_reparse.MEM, None)):
            with gzip.open(path, "wb") as f: f.write(b"x" * size)
            with mock.patch.object(D, "LARGE_RAW", 1000):
                self.assertEqual(D.largest_raw(self.run_), size)
                self.go(self.result(0, held)); self.assertEqual(self.mems, [want])
                calls = []
                def dt(cmd, **kw): calls.append(cmd); raise RuntimeError("stop")
                for n in ("reparse.jsonl", "jobs.json"): open(os.path.join(self.run_, n), "a").close()
                work = tempfile.mkdtemp(); os.makedirs(os.path.join(work, "snap"))
                with mock.patch.object(D.subprocess, "run", side_effect=dt), mock.patch.object(D.tarfile, "open"), self.assertRaises(RuntimeError):
                    D.check(self.run_, "bundle", "", work, want)
                given = [c for c in calls if "create" in c][0]
                self.assertEqual(given[given.index("--reason") + 1].startswith("build: ") if "--reason" in given else None, True if reason else None)

    def test_every_way_of_running_out_gets_the_larger_sandbox(self):
        failed = {"published": [], "status": "LIVE PUBLISH FAILED rc=1"}
        for args, want in (((137, None), 8), ((1, failed, "FATAL: r2_put upload failed: ", 1), 8), ((1, failed), daytona_reparse.MEM)):
            self.go(self.result(*args)); self.assertEqual(self.mems, [daytona_reparse.MEM, want], args)
        self.go(self.result(0, {"published": [], "status": "every candidate held"}, "", 1))      # finished in spite of it
        self.assertEqual(self.mems, [daytona_reparse.MEM])

    def test_a_disk_that_fills_while_unpacking_is_seen_in_the_error(self):
        def full(*a): mems.append(a[-1]); raise RuntimeError("dt exec rc=2: tar: No space left on device")
        mems = []; self.go(full); self.assertEqual(mems, [daytona_reparse.MEM, 8])

    def test_nothing_but_logs_stays_on_this_disk(self):
        def left(): return sorted({n for _, ds, _ in os.walk(self.run_) for n in ds} & {"snap", "overlay", "run", "pages"})
        ok = {"published": [C], "status": "published and verified live"}
        def boom(*a): raise RuntimeError("the sandbox's files do not match its report")
        for check, apply in ((self.result(1, None), None), (self.result(0, ok), lambda *a: ok), (self.result(0, ok), boom)):
            for d in ("pages", "publish/1/snap"): os.makedirs(os.path.join(self.run_, d), exist_ok=True)
            with contextlib.suppress(RuntimeError): self.go(check, apply)
            self.assertEqual(left(), [])

    def test_an_operator_can_finish_an_interrupted_publish_here(self):
        with mock.patch.object(cloud_consume.consume, "load", return_value={"run": self.run_, "batch": [{"ccn": C}]}), \
             mock.patch.object(cloud_consume, "pending_in_r2", return_value=True), mock.patch.object(cloud_consume, "publish") as box, \
             mock.patch.object(D, "publish") as sandbox, contextlib.redirect_stdout(io.StringIO()):
            for lane in ("oracle", "auto"):
                with self.assertRaises(SystemExit): cloud_consume.recover("b", lane)
        self.assertEqual((box.call_count, sandbox.call_count), (1, 1))

    def test_a_failed_upload_is_unfinished_so_the_consumer_resumes_it(self):
        ok = {"published": [C], "status": "published and verified live"}
        rc = self.go(self.result(0, ok), lambda *a: {**ok, "published": [], "status": "LIVE PUBLISH FAILED rc=1"})
        self.assertEqual(rc, 1); self.assertFalse(cloud_consume.finished(self.run_))
        self.assertEqual(self.go(self.result(0, ok), lambda *a: ok), 0); self.assertTrue(cloud_consume.finished(self.run_))

    def test_the_sandbox_is_never_given_the_token(self):
        work = os.path.join(self.run_, "w"); os.makedirs(os.path.join(work, "snap")); calls = []
        bundle = os.path.join(self.run_, "b"); open(bundle, "w").close(); lib = tempfile.mkdtemp(); open(os.path.join(lib, "hl-ingest.x86_64"), "w").close()
        def fake(cmd, env=None, **kw):
            calls.append((cmd, env))
            if cmd[1] == "exec":
                self.assertFalse(os.path.exists(os.path.join(work, "in.tar")))       # half a gigabyte is not kept here while the checks run
                raise RuntimeError("stop here")
            if cmd[1] == "put" and len(calls) == 2:      # pages are gzipped already: a second gzip took 161 s of a 392 s publish
                with tarfile.open(cmd[2], "r:") as tf: self.assertIn("bundle.tgz", tf.getnames())
                self.assertIn(f"tar xf {cmd[3]} ", D.STAGE)
            for a in cmd:
                if os.path.isfile(str(a)) and a != D.daytona_reparse.DT:
                    with open(a, "rb") as f: b = f.read()
                    self.assertNotIn(b"secret-token", gzip.decompress(b) if a.endswith(".tgz") else b)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, HL_PUBLISH_TOKEN="secret-token"), mock.patch.object(D.subprocess, "run", fake), mock.patch.object(D, "LIB", lib):
            with self.assertRaises(RuntimeError): D.check(self.run_, bundle, "--live", work)
        self.assertEqual([c[1] for c, _ in calls], ["create", "put", "put", "exec", "delete"])      # deleted after a failure too
        for cmd, env in calls:
            self.assertNotIn("HL_PUBLISH_TOKEN", env); self.assertNotIn("secret-token", " ".join(cmd) + " ".join(env.values()))

    def test_which_batches_use_the_container_here(self):
        job = {"ccn": C, "why": "reparse"}
        self.assertIs(cloud_consume.publisher("daytona", [job]), D.publish)
        self.assertIs(cloud_consume.publisher("oracle", [job]), cloud_consume.publish)
        self.assertIs(cloud_consume.publisher("daytona", [job, {"ccn": "2", "why": "restore"}]), cloud_consume.publish)


class GuardHead(unittest.TestCase):
    def test_same_verdict_from_the_header_as_from_the_file(self):
        body = lambda url: dump({"source_url": url, "items": ["x" * 200000]})
        for url, denied in (("https://h.example/bad.csv", True), ("https://h.example/good.csv", False)):
            idx = dump({"hospitals": [{"ccn": C, "n": 1}]})
            full = lambda k: (idx, "e") if k == INDEX else (body(url), "e")
            def headed(k): return full(k)
            headed.head = lambda k: (full(k)[0][:r2_cloud.HEAD_BYTES], "e")
            entry = {"ccn": C, "source_url": "https://h.example/bad.csv", "registry_name": "a", "file_name": "b", "file_address": ""}
            with tempfile.NamedTemporaryFile() as f, mock.patch.object(hl_r2_guard, "load_denylist", return_value={C: [entry]}):
                f.write(idx); f.flush()
                a, b = (hl_r2_guard.check([(f.name, INDEX)], g, {})[0] for g in (full, headed))
            self.assertEqual(a, b); self.assertEqual(bool([p for p in a if p.startswith("identity")]), denied)

    def test_head_falls_back_to_the_whole_file(self):
        class R(io.BytesIO): headers = {"x-etag": "e", "x-size": "0"}
        whole = dump({"items": ["x" * 100000], "source_url": "u"})
        with mock.patch.object(r2_cloud, "call", return_value=R(whole)), mock.patch.object(r2_cloud, "guard_fetch", return_value=("whole", "e")):
            self.assertEqual(r2_cloud.guard_head("k"), ("whole", "e"))
        with mock.patch.object(r2_cloud, "call", return_value=R(dump({"source_url": "u", "items": ["x" * 100000]}))):
            self.assertEqual(len(r2_cloud.guard_head("k")[0]), r2_cloud.HEAD_BYTES)


class Preslim(unittest.TestCase):
    def test_page_and_sidecar_name_the_canonical_and_big_files_are_left(self):
        run = tempfile.mkdtemp(); os.makedirs(os.path.join(run, "out"))
        src = os.path.join(run, "out", C + ".json.gz")
        with gzip.open(src, "wt") as f:
            json.dump({"ccn": C, "hospital_name": "H", "source_url": "u", "source_updated": "2026-01-01",
                       "items": [{"code": "99213", "code_type": "CPT", "description": "VISIT", "gross_charge": 10.0}]}, f)
        with contextlib.redirect_stdout(io.StringIO()): preslim.main(run, SCRIPTS)
        with open(os.path.join(run, "pages", C + ".slimsrc.json")) as f: side = json.load(f)
        with open(src, "rb") as f: self.assertEqual(side["canonical_sha256"], sha(f.read()))
        with gzip.open(os.path.join(run, "pages", C + ".json.gz")) as f: self.assertEqual(len(json.load(f)["items"]), side["items"])
        self.assertEqual(sorted(os.listdir(run)), ["out", "pages"])
        with mock.patch.object(preslim, "MAX_RAW", 10): self.assertIsNone(preslim.one(C, run, SCRIPTS))


if __name__ == "__main__":
    unittest.main()
