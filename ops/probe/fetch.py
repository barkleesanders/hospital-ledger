#!/usr/bin/env python3
"""fetch RUN_DIR — stage every source in RUN_DIR/jobs.json into RUN_DIR/src (same 3-method fetch as the Mini)."""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mini_consume as mc

run = os.path.abspath(sys.argv[1]); os.makedirs(os.path.join(run, "src"), exist_ok=True)
with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)
t = time.time()
with ThreadPoolExecutor(8) as ex:
    res = dict(zip([j["ccn"] for j in jobs], ex.map(lambda j: mc.fetch(j, run), jobs)))
print(json.dumps({"fetch_s": round(time.time() - t, 1), "ok": sum("bytes" in v for v in res.values()), "of": len(jobs),
                  "bytes": sum(v.get("bytes", 0) for v in res.values()), "failed": {c: v["skip"][:120] for c, v in res.items() if "skip" in v}}))
