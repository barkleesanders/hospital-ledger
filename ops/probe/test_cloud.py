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
print("cloud consumer: ok")
