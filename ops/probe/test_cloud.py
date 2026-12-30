#!/usr/bin/env python3
"""Cloud consumer safety: upload order, abort when live moved, when an interrupted run is resumed."""
import json, os, sys, tempfile
os.environ.setdefault("HL_PROBE_STATE", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cloud_consume, r2_cloud

calls = []
import types
problems = []
sys.modules["hl_r2_guard"] = types.SimpleNamespace(protected=lambda k: True, check=lambda pairs, fetch, env: (list(problems), {}))
r2_cloud.put = lambda local, key: calls.append(key) or key != "prices/fail.json"
r2_cloud.etag = lambda key: {"prices/index.json": "a", "meta/manifest.json": "b"}[key]
d = tempfile.mkdtemp(); cas = os.path.join(d, "cas.json")
keys = ["meta/manifest.json", "meta/summary.json", "prices/index.json", "prices/000001.json", "meta/hospitals.json"]
argv = [x for k in keys for x in (k, k)]

with open(cas, "w") as f: json.dump({"prices/index.json": "a", "meta/manifest.json": "b"}, f)
os.environ["HL_CAS_FILE"] = cas
assert r2_cloud.main(argv) == 0
assert calls[0] == "prices/000001.json" and calls[1] == "prices/index.json" and calls[-1] == "meta/manifest.json", calls

calls.clear()                                       # a failed price file stops before index and manifest
assert r2_cloud.main(["prices/fail.json", "prices/fail.json", *argv]) == 1
assert not [k for k in calls if k.startswith("meta/") or k == "prices/index.json"], calls

for seen in ({"prices/index.json": "OLD", "meta/manifest.json": "b"}, {"prices/index.json": "a"}):
    with open(cas, "w") as f: json.dump(seen, f)
    calls.clear()
    assert r2_cloud.main(argv) == 1 and not calls, "moved or unrecorded base must upload nothing"


with open(cas, "w") as f: json.dump({"prices/index.json": "a", "meta/manifest.json": "b"}, f)
problems.append("000001: rows would drop 9 -> 1")        # a guard refusal uploads nothing
calls.clear()
assert r2_cloud.main(argv) == 1 and not calls
problems.clear()
assert r2_cloud.main(["--guard-check", *argv]) == 0 and not calls


def report(rep):
    with open(os.path.join(d, "report.json"), "w") as f: json.dump(rep, f)
    return cloud_consume.finished(d)


assert not cloud_consume.finished(tempfile.mkdtemp())
assert not report({"published": [], "status": "LIVE PUBLISH FAILED rc=1"})
assert not report({"published": [], "status": "uploaded but live read-back mismatched: ['manifest']"})
assert not report({"published": [], "status": "resume blocked by diff check: x"})
assert report({"published": [], "status": "every candidate held"})
assert report({"published": ["000001"], "status": "published and verified live"})


# The publish container gets its secrets from a 0600 env file. Nothing secret may be in argv, and sudo
# must never be asked to preserve a variable: sudo logs preserved VALUES (journal, /var/log/auth.log).
import stat, subprocess
SECRET = "sentinel-token-value-not-real"
seen = []


def fake_sh(cmd, **kw):
    rec = {"argv": list(cmd), "file": None}
    if "--env-file" in cmd:
        path = cmd[cmd.index("--env-file") + 1]
        with open(path) as f: rec.update(file=f.read(), mode=stat.S_IMODE(os.stat(path).st_mode), path=path)
    seen.append(rec)


real_sh, cloud_consume.sh = cloud_consume.sh, fake_sh
os.environ.update(HL_PUBLISH_TOKEN=SECRET, HL_RUN_ID="r1", HL_R2_ALLOW_ROW_DROP="000001")
try:
    cloud_consume.Box("t", env=("HL_PUBLISH_URL", "HL_PUBLISH_TOKEN", "HL_RUN_ID", "HL_R2_ALLOW_ROW_DROP"))
    start = seen[-1]
    assert not any("preserve-env" in a for a in start["argv"]), "sudo --preserve-env logs the values: " + " ".join(start["argv"][:4])
    assert "-E" not in start["argv"] and "-e" not in start["argv"] and "--env" not in start["argv"], start["argv"]
    assert not any(SECRET in a for a in start["argv"]), "the token value is in argv"
    assert start["file"] is not None, "values must reach docker through --env-file"
    assert f"HL_PUBLISH_TOKEN={SECRET}\n" in start["file"] and "HL_R2_ALLOW_ROW_DROP=000001\n" in start["file"]
    assert start["mode"] == 0o600, oct(start["mode"])
    assert not os.path.exists(start["path"]), "the env file must be removed once the container has started"
    cloud_consume.Box("t2")                               # the build box gets no environment at all
    assert "--env-file" not in seen[-1]["argv"] and not any("preserve-env" in a for a in seen[-1]["argv"])
    cloud_consume.Box("t2b", tmpfs=5, extra=("--network", "none"))
    argv = seen[-1]["argv"]
    assert argv.index("none") < argv.index(cloud_consume.IMAGE) and any("size=5," in a for a in argv), argv
    os.environ["HL_RUN_ID"] = "two\nlines"                # a value docker would split into two variables
    try: cloud_consume.Box("t3", env=("HL_RUN_ID",)); raise AssertionError("multi-line value accepted")
    except SystemExit: pass
    del os.environ["HL_RUN_ID"]
    try: cloud_consume.Box("t4", env=("HL_RUN_ID",)); raise AssertionError("unset variable accepted")
    except SystemExit: pass

    def boom(cmd, **kw):
        fake_sh(cmd, **kw); raise subprocess.CalledProcessError(1, cmd[:2])
    cloud_consume.sh = boom
    os.environ["HL_RUN_ID"] = "r1"
    try: cloud_consume.Box("t5", env=("HL_PUBLISH_TOKEN", "HL_RUN_ID"))
    except subprocess.CalledProcessError: pass
    assert not os.path.exists(seen[-1]["path"]), "the env file must be removed when docker fails too"
finally:
    cloud_consume.sh = real_sh
    for k in ("HL_PUBLISH_TOKEN", "HL_RUN_ID", "HL_R2_ALLOW_ROW_DROP"): os.environ.pop(k, None)
# Source size has no fixed cap; the build container and a Daytona sandbox hold what they measurably can.
big = 3_442_779_351                                            # CCN 340084
assert cloud_consume.fit_build({"340084": big}) == (["340084"], {})
keep, left = cloud_consume.fit_build({"a": big, "b": big, "c": 1000})
assert keep == ["a", "c"] and "work disk" in left["b"], (keep, left)
assert cloud_consume.fit_build({"100151": 14_771_333_430})[0] == []
jobs = [{"ccn": c} for c in "abcd"]
assert cloud_consume.pick_lane(jobs, dict.fromkeys("abcd", 500_000_000)) == "daytona"
assert cloud_consume.pick_lane([{"ccn": "a"}], {"a": big}) == "oracle", "a 3.4 GB source does not fit a 5 GiB sandbox"
assert cloud_consume.pick_lane(jobs, dict.fromkeys("abcd", 10)) == "oracle"
assert 0 <= cloud_consume.host_capacity(d) <= (cloud_consume.TMPFS_BYTES - cloud_consume.WORK_FLOOR) / cloud_consume.WORK_FACTOR
print("cloud consumer: ok")
