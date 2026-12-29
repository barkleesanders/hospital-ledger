#!/usr/bin/env python3
"""fetch RUN_DIR — stage every source in RUN_DIR/jobs.json into RUN_DIR/src (same 3-method fetch as the Mini)."""
import json, os, shlex, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mini_consume as mc

MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")

run = os.path.abspath(sys.argv[1]); os.makedirs(os.path.join(run, "src"), exist_ok=True)
with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)


def fetch(job):
    """This host first; a URL it cannot read is tried once through the Mini's connection."""
    r = mc.fetch(job, run)
    if not str(r.get("skip", "")).startswith("unreadable"): return r
    return via_mini(job) or r


def via_mini(job):
    """Browser user agent first, then the same with browser headers: some hosts answer only the second."""
    dest, t0 = os.path.join(run, "src", job["ccn"]), time.time()
    for extra in mc.METHODS[1:]:
        budget = mc.disk_budget(dest)
        if budget <= 0: return mc.no_room(dest)
        cmd = shlex.join(["curl", "-sS", "-L", "--fail", *mc.FETCH_LIMITS, "--max-filesize", str(budget), *extra, job["url"]])
        try:
            with open(dest, "wb") as out:
                rc, _ = mc.bounded(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", MINI, cmd], dest, stdout=out)
        except subprocess.TimeoutExpired:
            mc.drop(dest); return None
        if rc in (None, 63):
            mc.drop(dest); return mc.no_room(dest)
        if rc == 0 and os.path.getsize(dest) > 0 and not mc.is_html(dest):
            return {"bytes": os.path.getsize(dest), "fetch_s": round(time.time() - t0, 1), "via": "mini"}
        mc.drop(dest)
    return None


t = time.time()
with ThreadPoolExecutor(8) as ex:
    res = dict(zip([j["ccn"] for j in jobs], ex.map(fetch, jobs)))
print(json.dumps({"fetch_s": round(time.time() - t, 1), "ok": sum("bytes" in v for v in res.values()), "of": len(jobs),
                  "bytes": sum(v.get("bytes", 0) for v in res.values()), "failed": {c: v["skip"][:120] for c, v in res.items() if "skip" in v},
                  "deferred": {c: v["defer"] for c, v in res.items() if "defer" in v}}))
