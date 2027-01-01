#!/usr/bin/env python3
"""reparse — cloud reparse of detector-flagged CCNs with the native parser (Linux).

  reparse.py RUN_DIR [--jobs N] [--keep-src]

RUN_DIR (under /Volumes/Share, any mounted filesystem) holds jobs.json [{ccn,name,url}].
Writes out/<ccn>.json.gz + Rust receipts and reparse.jsonl (one line per CCN).
Fetch, build and validate are the functions the Mini consumer uses (mini_consume.py),
so the gates cannot drift. Publishes nothing.
"""
import argparse, json, multiprocessing as mp, os, sys, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import mini_consume as mc
import source_check
from normhash import normhash

mc.INGEST = os.environ.get("HL_INGEST", os.path.join(HERE, "hl-ingest"))
os.environ.setdefault("HPT_HEADER_ALIASES", os.path.join(HERE, "header_aliases.json"))
# dates a person read in files that state none the parser accepts, by sha256 of the file. Without the list no build starts.
os.environ.setdefault("HPT_REVIEWED_DATES", os.path.join(HERE, "reviewed_dates.json"))


def _init(run):
    # hl-ingest holds one import lock per state dir: give each worker its own
    os.environ["HL_STATE_ROOT"] = os.path.join(run, "state", str(os.getpid()))


def _one(args):
    job, run, validate = args
    ccn, res = job["ccn"], {"ccn": job["ccn"]}
    try:
        res.update(mc.build(job, run))
        if not {"skip", "defer"} & set(res):
            with open(os.path.join(run, "out", ccn + ".rust-receipt.json")) as f:
                r = json.load(f)
            res.update(input_sha256=r["input_sha256"], build_id=r["build_id"], items=r["items"])
            res["norm_sha"] = normhash(os.path.join(run, "out", ccn + ".json.gz"))[0]
            if job.get("why") == "reparse":        # the loss check (reparse_gate.py) asks what the file itself says
                res["source_check"] = source_check.limited(os.path.join(run, "src", ccn), os.path.join(run, "out", ccn + ".json.gz"))
            if validate:
                res.update(mc.validate(job, run))
    except Exception as e:
        res["hold"] = f"{type(e).__name__}: {e}"
    return res


def reparse(run, jobs, workers=2, keep_src=False, validate=True):
    for d in ("src", "out", "state"):
        os.makedirs(os.path.join(run, d), exist_ok=True)
    t0 = time.time()
    def fetch(j):
        path = os.path.join(run, "src", j["ccn"])            # already staged by the dispatcher
        if os.path.exists(path): return {"bytes": os.path.getsize(path), "fetch_s": 0}
        return mc.fetch(j, run)
    with ThreadPoolExecutor(8) as ex:
        fetched = dict(zip([j["ccn"] for j in jobs], ex.map(fetch, jobs)))
    fetch_s = round(time.time() - t0, 1)
    results = {c: {"ccn": c, **v} for c, v in fetched.items()}
    todo = [(j, run, validate) for j in jobs if not {"skip", "defer"} & set(fetched[j["ccn"]])]
    todo.sort(key=lambda a: -fetched[a[0]["ccn"]]["bytes"])
    t = time.time()
    with mp.Pool(workers, initializer=_init, initargs=(run,)) as pool, open(os.path.join(run, "reparse.jsonl"), "w") as log:
        for c, r in results.items():
            if {"skip", "defer"} & set(r): log.write(json.dumps(r) + "\n")
        for r in pool.imap_unordered(_one, todo):
            results[r["ccn"]].update(r)
            log.write(json.dumps(results[r["ccn"]]) + "\n"); log.flush()
            print(json.dumps(results[r["ccn"]]), flush=True)
            if not keep_src:
                try: os.remove(os.path.join(run, "src", r["ccn"]))
                except FileNotFoundError: pass
    timing = {"fetch_s": fetch_s, "build_s": round(time.time() - t, 1), "total_s": round(time.time() - t0, 1),
              "bytes": sum(v.get("bytes", 0) for v in results.values()), "workers": workers}
    return results, timing


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("run"); ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--keep-src", action="store_true"); ap.add_argument("--no-validate", action="store_true")
    a = ap.parse_args()
    run = os.path.abspath(a.run)
    with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)
    results, timing = reparse(run, jobs, a.jobs, a.keep_src, not a.no_validate)
    with open(os.path.join(run, "timing.json"), "w") as f: json.dump(timing, f)
    print("TIMING " + json.dumps(timing))
