"""Every batch builds on Daytona. A failure is tried once more there and then deferred; the shared 2-core
Oracle host builds only when --lane oracle is given (oracle-load-bug-20261230: all 53 logged batches had
built on it).

main() runs for real over a stubbed fetch, sandbox fan-out and publisher: no network, docker or sandbox.
"""
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp())
sys.path.insert(0, os.path.join(REPO, "ops", "probe"))
sys.path.insert(0, os.path.join(REPO, "tests"))
import cloud_consume  # noqa: E402
import daytona_reparse  # noqa: E402
from hl_disk_env import own_disk_limit  # noqa: E402

REAL_RUN = subprocess.run
MB = 10**6


def built(ccn):
    return {"ccn": ccn, "bytes": 1, "build_s": 1, "build_id": "b1", "norm_sha": "n" + ccn}


class Batch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        os.makedirs(os.path.join(self.tmp, ".config", "hl-cloud"))
        with open(os.path.join(self.tmp, ".config", "hl-cloud", "token"), "w") as f:
            f.write("not-a-token")
        self.bundle = os.path.join(self.tmp, "state.tar.gz")
        with tarfile.open(self.bundle, "w:gz") as tf:
            for name, text in (("adjudicated_holds.txt", "999999 held\n"), ("header_aliases.json", "{}")):
                path = os.path.join(self.tmp, name)
                with open(path, "w") as f:
                    f.write(text)
                tf.add(path, "hl-fleet/" + ("data/" if name.endswith("json") else "") + name)
        self.fanouts, self.boxes, self.published = [], [], []
        own_disk_limit(self, cloud_consume.hl_disk, free=10**12)

    def run_batch(self, sizes, attempts=(), lane="auto", mode=()):
        """attempts[k](ccns) -> (rc, [lines]) of the k-th Daytona fan-out; the default builds everything."""
        jobs = os.path.join(self.tmp, "jobs.json")
        if "--prepared" not in mode:
            self.runs = tempfile.mkdtemp(dir=self.tmp)               # run directories are named by the second
        with open(jobs, "w") as f:
            json.dump([], f)
        batch = [{"ccn": c, "name": c, "url": "https://x.test/" + c, "why": "reparse", "total": sizes[c], "head_sha": "r"} for c in sizes]

        def run(cmd, **kw):
            if cmd[-1] == "--version":
                return subprocess.CompletedProcess(cmd, 0, stdout="hl-ingest b1")
            if any(str(x).endswith("fetch.py") for x in cmd):
                for c, n in sizes.items():
                    with open(os.path.join(cmd[-1], "src", c), "wb") as f:
                        f.truncate(n)                                # sparse
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(
                    {"fetch_s": 1, "bytes": sum(sizes.values()), "failed": {}, "deferred": {}}))
            at = next((i for i, x in enumerate(cmd) if str(x).endswith("daytona_reparse.py")), None)
            if at is not None:
                work = cmd[at + 1]
                with open(os.path.join(work, "jobs.json")) as f:
                    ccns = [j["ccn"] for j in json.load(f)]
                k = len(self.fanouts)
                self.fanouts.append((cmd, ccns))
                rc, lines = attempts[k](ccns) if k < len(attempts) else (0, [built(c) for c in ccns])
                if lines:
                    out = os.path.join(work, "sb0", "out")
                    os.makedirs(out)
                    with open(os.path.join(work, "sb0", "reparse.jsonl"), "w") as f:
                        f.writelines(json.dumps(r) + "\n" for r in lines)
                    for r in lines:
                        open(os.path.join(out, r["ccn"] + ".json.gz"), "w").close()
                if rc and kw.get("check"):
                    raise subprocess.CalledProcessError(rc, cmd)
                return subprocess.CompletedProcess(cmd, rc)
            return REAL_RUN(cmd, **kw)

        test = self

        class Box:                                                   # any container started for a build
            def __init__(self, name, *a, **kw):
                test.boxes.append(name)
                raise AssertionError("a build container was started on Oracle")

        def publish(run_dir, bundle, mode):
            with open(os.path.join(run_dir, "reparse.jsonl")) as f:
                self.published.append({r["ccn"]: r for r in map(json.loads, f)})
            with open(os.path.join(run_dir, "report.json"), "w") as f:
                json.dump({"ccns": {}, "published": [], "status": "nothing to publish"}, f)
            return 0

        index = mock.MagicMock()
        index.__enter__.return_value.read.return_value = b'{"hospitals": []}'
        self.staged = mock.Mock()
        with mock.patch.dict(os.environ, {"HOME": self.tmp}), \
                mock.patch.object(sys, "argv", ["cloud_consume.py", "--reparse", jobs, "--lane", lane, *mode]), \
                mock.patch.object(cloud_consume, "RUNS", self.runs), \
                mock.patch.object(cloud_consume.sync_state, "sync", lambda: (self.bundle, "test", "b1")), \
                mock.patch.object(cloud_consume.urllib.request, "urlopen", lambda *a, **k: index), \
                mock.patch.object(cloud_consume, "reparse_jobs", lambda *a: (batch, {})), \
                mock.patch.object(cloud_consume, "live_urls", lambda b: {j["ccn"]: j["url"] for j in b}), \
                mock.patch.object(cloud_consume.consume, "floor_replaced", lambda b, urls: b), \
                mock.patch.object(cloud_consume, "stage", self.staged), \
                mock.patch.object(cloud_consume, "publish", publish), \
                mock.patch.object(cloud_consume.daytona_publish, "publish", publish), \
                mock.patch.object(cloud_consume, "Box", Box), \
                mock.patch.object(cloud_consume.r2_cloud, "put", lambda *a: True), \
                mock.patch.object(subprocess, "run", run), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            cloud_consume.main()
        if "--prepare" in mode:
            return None
        with open(os.path.join(cloud_consume.S, "consume.jsonl")) as f:
            return json.loads(f.readlines()[-1])["cloud"]

    def sandboxes(self, k=0):
        cmd = self.fanouts[k][0]
        return int(cmd[cmd.index("--sandboxes") + 1])

    def runs_left(self, *parts):
        run, = os.listdir(self.runs)
        return os.path.exists(os.path.join(self.runs, run, *parts))

    def test_a_batch_built_ahead_is_published_later_without_a_second_build(self):
        real, book = cloud_consume.fcntl.flock, cloud_consume.hl_disk.BOOK + ".lock"

        def flock(f, how):                                           # the claims book is the only lock a preparation may take
            if getattr(f, "name", f) != book:
                raise AssertionError("--prepare took the consumer lock")
            return real(f, how)
        with mock.patch.object(cloud_consume.fcntl, "flock", flock):
            self.run_batch({"000001": 10, "000002": 10}, mode=("--prepare",))
        self.assertEqual((len(self.fanouts), self.published), (1, []))
        with open(os.path.join(self.tmp, "jobs.json.preparing")) as f:
            run = f.read()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "jobs.json.run")))
        cloud = self.run_batch({"000001": 10}, mode=("--prepared", run))          # 000002 may no longer be published
        self.assertEqual(len(self.fanouts), 1)
        self.assertEqual(cloud["lane"], "daytona")
        with open(os.path.join(run, "jobs.json")) as f:
            self.assertEqual([j["ccn"] for j in json.load(f)], ["000001"])
        with open(os.path.join(self.tmp, "jobs.json.run")) as f:
            self.assertEqual(f.read(), run)

    # -- lane and sandbox count
    def test_the_ordinary_batch_builds_on_daytona(self):
        cloud = self.run_batch({f"{i:06d}": 25 * MB for i in range(40)})
        self.assertEqual((cloud["lane"], self.sandboxes(), self.boxes), ("daytona", 4, []))
        self.assertEqual(len(self.published[0]), 40)

    def test_a_tiny_batch_opens_one_sandbox(self):
        cloud = self.run_batch({f"{i:06d}": 3000 for i in range(40)})
        self.assertEqual((cloud["lane"], self.sandboxes()), ("daytona", 1))

    def test_a_full_batch_opens_eight_and_never_more_than_it_has_sources(self):
        self.run_batch({f"{i:06d}": 100 * MB for i in range(30)})
        self.assertEqual(self.sandboxes(), 8)
        self.fanouts.clear()
        self.run_batch({"340084": 3_442_779_351})
        self.assertEqual((self.sandboxes(), self.boxes), (1, []))

    # -- failure
    def test_a_failed_fan_out_is_tried_once_more_on_daytona(self):
        cloud = self.run_batch({"000001": 10, "000002": 10}, [lambda ccns: (1, [])])
        self.assertEqual(len(self.fanouts), 2)
        self.assertEqual((cloud["lane"], self.boxes), ("daytona", []))
        self.assertEqual({c: r["norm_sha"] for c, r in self.published[0].items()}, {"000001": "n000001", "000002": "n000002"})

    def test_two_failures_stop_the_batch_and_nothing_builds_on_oracle(self):
        with self.assertRaisesRegex(SystemExit, "nothing built, staged or published"):
            self.run_batch({"000001": 10, "000002": 10}, [lambda ccns: (1, [])] * 5)
        self.assertEqual((len(self.fanouts), self.boxes, self.published), (2, [], []))
        self.staged.assert_not_called()
        self.assertFalse(self.runs_left("src"), "gigabytes of sources left behind")
        # reparse_all.py counts a try (three make a page "failed") only for a run it can see
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "jobs.json.run")), "an outage would be held against the pages")
        with self.assertRaises(SystemExit):
            self.run_batch({"000001": 10}, [lambda ccns: (1, [])] * 5)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "jobs.json.run")), "a page that always fails alone would be picked for ever")

    def test_only_the_missing_source_is_retried_then_deferred(self):
        self.run_batch({"000001": 10, "000002": 10}, [lambda ccns: (1, [built("000001")]), lambda ccns: (1, [])])
        self.assertEqual([c for _, c in self.fanouts], [["000001", "000002"], ["000002"]])
        self.assertIn("norm_sha", self.published[0]["000001"])
        self.assertIn("two attempts", self.published[0]["000002"]["defer"])

    def test_a_build_that_ran_out_of_memory_gets_more_and_is_not_a_bad_file(self):
        for line in ({"ccn": "000001", "skip": "build rc=-9: "}, {"ccn": "000001", "skip": "build rc=137: HL_RESOURCE"}, {"ccn": "000001", "defer": "host resources (hl-ingest rc=75)"}):
            self.fanouts.clear(); self.published.clear()
            self.run_batch({"000001": 10}, [lambda ccns: (0, [line]), lambda ccns: (0, [line])])
            self.assertNotIn("--mem", self.fanouts[0][0])
            self.assertEqual(self.fanouts[1][0][-2:], ["--mem", "8"])
            self.assertIn("defer", self.published[0]["000001"])
            self.assertNotIn("skip", self.published[0]["000001"])

    def test_a_file_the_parser_refuses_is_not_retried(self):
        self.run_batch({"000001": 10}, [lambda ccns: (0, [{"ccn": "000001", "skip": "build rc=1: no layout"}])])
        self.assertEqual(len(self.fanouts), 1)
        self.assertIn("no layout", self.published[0]["000001"]["skip"])

    def test_oracle_builds_when_asked_by_name(self):
        with self.assertRaisesRegex(AssertionError, "on Oracle"):
            self.run_batch({"000001": 10}, lane="oracle")
        self.assertTrue(self.boxes[0].startswith("hl-build-"))


class Container(unittest.TestCase):
    def test_every_container_has_a_cpu_limit(self):
        seen = []
        with mock.patch.object(cloud_consume, "sh", lambda cmd, **kw: seen.append(cmd)):
            cloud_consume.Box("t")
        cmd = seen[0]
        self.assertIn("--cpus", cmd)
        self.assertLessEqual(float(cmd[cmd.index("--cpus") + 1]), 1)
        self.assertLess(cmd.index("--cpus"), cmd.index(cloud_consume.IMAGE))


class Sandbox(unittest.TestCase):
    def setUp(self):
        own_disk_limit(self, daytona_reparse.hl_disk, free=10**12)

    def one(self, size, fail_on, result=b"", sources=(("000001", 1000),), **kw):
        """one() over a stubbed dt: the call that mentions `fail_on` fails; `result` is what `dt get` writes."""
        calls = []

        def run(cmd, **k):
            calls.append(cmd[1:])
            if cmd[1] == "get":
                with open(cmd[3], "wb") as f:
                    f.write(result)
            said = f"out-bytes={len(result)}\n" if "out-bytes" in str(cmd[2:3]) else ""      # as the packing step prints it
            return subprocess.CompletedProcess(cmd, int(any(fail_on in str(x) for x in cmd[1:4])), stdout=said, stderr="boom")
        extract = tarfile.TarFile.extractall                         # Python before 3.11.4 (the gate image) has no filter=
        old = {} if hasattr(tarfile, "data_filter") else {"extractall": lambda tf, path, filter=None: extract(tf, path)}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(subprocess, "run", run), \
                mock.patch.multiple(tarfile.TarFile, **(old or {"extractall": extract})):
            for ccn, n in sources:
                with open(os.path.join(d, ccn), "wb") as f:
                    f.truncate(n)
            t = daytona_reparse.one(0, [{"ccn": c, "total": size} for c, _ in sources], d, "app.tgz", False, d, **kw)
            return calls, t, sorted(os.listdir(os.path.join(d, "sb0")))

    def test_disk_grows_with_the_shard_and_the_default_needs_no_reason(self):
        small = self.one(1100 * MB, "put")[0][0]
        self.assertEqual(small[small.index("--disk") + 1], "5")
        self.assertNotIn("--reason", small)
        big = self.one(3_442_779_351, "put")[0][0]
        self.assertGreaterEqual(int(big[big.index("--disk") + 1]) * 1024**3, 2 * 3_442_779_351 + 1024**3)
        most = int((cloud_consume.TMPFS_BYTES - cloud_consume.WORK_FLOOR) / cloud_consume.WORK_FACTOR)     # fit_build's largest
        self.assertEqual(daytona_reparse.disk_gib(most), 10)                    # Daytona refuses 11
        self.assertLess(max(2 * most, cloud_consume.build_need(most)), 9.3 * 1024**3)    # free in a 10 GiB sandbox, measured
        self.assertTrue(big[big.index("--reason") + 1].startswith("disk: 3442779351 "))
        more = self.one(10, "put", mem=8)[0][0]
        self.assertTrue(more[more.index("--reason") + 1].startswith("oom-retry: "))
        self.assertEqual((more[more.index("--disk") + 1], more[more.index("--mem") + 1]), ("10", "8"))

    def test_a_failed_shard_is_deleted_and_leaves_no_archive_or_half_result(self):
        for op in ("create", "app.tgz", "src.tar.gz", "exec", "out.tar"):
            calls, t, left = self.one(10, op)
            self.assertIn("boom", t["error"], op)
            self.assertEqual(calls[-1], ["delete"], op)
            self.assertEqual([n for n in left if n.endswith((".tar", ".gz", "out", "reparse.jsonl"))], [], op)

    def test_every_source_is_sent_once_and_a_large_one_is_never_packed(self):
        added, add = [], tarfile.TarFile.add
        large, small = daytona_reparse.LARGE, daytona_reparse.LARGE - 1
        with mock.patch.object(tarfile.TarFile, "add", lambda tf, p, arcname=None, **k: (added.append(arcname), add(tf, p, arcname, **k))[1]):
            calls, t, left = self.one(10, "HL_INGEST", sources=(("000001", small), ("000002", large), ("000003", 5), ("000004", 2 * large)))
        self.assertEqual(added, ["src/000001", "src/000003"])
        sent = [c[2] for c in calls if c[0] == "put" and c[2].startswith("/data/run/src/")]
        self.assertEqual(sent, ["/data/run/src/000002", "/data/run/src/000004"])
        unpack = next(i for i, c in enumerate(calls) if "src.tar.gz -C" in str(c))
        self.assertLess(unpack, next(i for i, c in enumerate(calls) if c[-1] == sent[0]))      # the folder exists first
        self.assertEqual([n for n in left if n.endswith((".tar", ".gz"))], [])

    def test_a_large_source_that_cannot_be_sent_fails_the_shard(self):
        calls, t, _ = self.one(10, "/data/run/src/000002", sources=(("000002", daytona_reparse.LARGE),))
        self.assertIn("boom", t["error"])
        self.assertFalse(any("HL_INGEST" in str(c) for c in calls))                            # nothing is built from half a set
        self.assertEqual(calls[-1], ["delete"])

    RESULT = {"reparse.jsonl": b'{"ccn": "000001"}\n', "out/000001.json.gz": os.urandom(40000)}

    def result(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name, data in self.RESULT.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def test_a_cut_result_is_no_result(self):
        self.assertEqual(self.one(10, "nothing", self.result())[2], ["dt.log", "jobs.json", "out", "reparse.jsonl"])
        _, t, left = self.one(10, "nothing", self.result()[:20000])
        self.assertIn("error", t)
        self.assertEqual(left, ["dt.log", "jobs.json"])

    def test_a_build_command_that_dies_keeps_the_files_it_finished(self):
        calls, t, left = self.one(10, "HL_INGEST", self.result())
        self.assertIn("error", t)                                    # the caller retries the rest
        self.assertIn("reparse.jsonl", left)
        self.assertEqual(calls[-1], ["delete"])


if __name__ == "__main__":
    unittest.main()
