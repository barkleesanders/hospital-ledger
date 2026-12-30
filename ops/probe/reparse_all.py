#!/usr/bin/env python3
"""reparse_all plan|run|report — re-run every live priced page from its own source file, resumably.

State in ~/.local/state/hl-reparse/: plan.json {ccn: {url, source_updated, total}} read from each live
record; done.jsonl, one line per finished CCN (the checkpoint; the last line for a CCN wins).

`run` feeds batches to `cloud_consume.py --reparse FILE --live`, so fetch, build, gates, lock and publisher
are the consumer's own. The consumer lock is held by one batch at a time and no batch starts close to an
hl-consume tick. Stop it with `touch ~/.local/state/hl-reparse/STOP`; start again to continue.
"""
import collections, datetime, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import consume

D = os.environ.get("HL_REPARSE_STATE") or os.path.expanduser("~/.local/state/hl-reparse")
SITE = "https://hospitalledger.com"
NEVER = {"150042", "050616"}                # quarantine; owner keeps 050616 unpublished
UNKNOWN_BYTES = 5 * 10**8                   # batch budget for a source the detector never sized
TICKS_UTC, QUIET_MIN = (1, 7, 13, 19), 30   # hl-consume (05/11/17/23 PT)
MAX_TRIES = 3
# reasons that are about this run or this host, not about the file: tried again, up to MAX_TRIES
TRANSIENT = ("rollback copy", "reparse gate could not judge", "unreadable after", "fetch error", "fetch host error",
             "validation error", "deny list unreadable", "guard would refuse: guard could not")


def read(name, default):
    try:
        with open(os.path.join(D, name)) as f: return json.load(f)
    except FileNotFoundError:
        return default


def write(name, obj):
    path = os.path.join(D, name)
    with open(path + ".tmp", "w") as f: json.dump(obj, f)
    os.replace(path + ".tmp", path)


def checkpoint():
    out = {}
    try:
        with open(os.path.join(D, "done.jsonl")) as f:
            for line in f:
                try: r = json.loads(line)
                except ValueError: continue
                out[r["ccn"]] = r
    except FileNotFoundError:
        pass
    return out


def mark(ccn, state, why="", **more):
    with open(os.path.join(D, "done.jsonl"), "a") as f:
        f.write(json.dumps({"ccn": ccn, "state": state, "why": why, "at": time.time(), **more}) + "\n")


def get(url, size=-1):
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "hl-consume/1"})
            with urllib.request.urlopen(req, timeout=180) as r: return r.read(size)
        except urllib.error.HTTPError as e:
            if e.code == 404: raise
        except OSError:
            pass
        time.sleep(5 * (i + 1))
    raise OSError(f"cannot read {url}")


def head_fields(head):
    """source_url / source_updated from the first bytes of a price file (they precede `items`)."""
    out = {}
    for k in ("source_url", "source_updated"):
        m = re.search(rb'"%s"\s*:\s*("(?:[^"\\]|\\.)*")' % k.encode(), head)
        out[k] = json.loads(m.group(1)) if m else ""
    return out


def plan():
    index = json.loads(get(f"{SITE}/data/prices/index.json"))["hospitals"]
    live = sorted(h["ccn"] for h in index if (h.get("n") or 0) > 0)
    have = read("plan.json", {})
    sizes = {u: (v.get("seen") or {}).get("total") for u, v in consume.load("state.json", {"urls": {}})["urls"].items()}

    def one(c):
        if c in have: return c, have[c]
        try:
            f = head_fields(get(f"{SITE}/api/prices/{c}?cb={time.time_ns()}", 4096))
        except OSError:
            return c, None
        return c, {"url": f["source_url"], "source_updated": f["source_updated"], "total": sizes.get(f["source_url"])}

    with ThreadPoolExecutor(8) as ex:
        for n, (c, v) in enumerate(ex.map(one, live), 1):
            if v: have[c] = v
            if n % 200 == 0: write("plan.json", have); print(f"plan: {n}/{len(live)}", flush=True)
    write("plan.json", have)
    missing = [c for c in live if c not in have]
    print(f"plan: {len(live)} live priced pages, {len(have)} planned, {len(missing)} unread", flush=True)
    return missing


def next_batch(planned, done, limit, max_bytes):
    """Smallest sources first. Pages sharing a file stay together. A CCN deferred or errored is retried,
    alone once it has been deferred, up to MAX_TRIES."""
    todo = []
    for c, v in planned.items():
        r = done.get(c)
        if r and not (r["state"] == "retry" and r.get("tries", 0) < MAX_TRIES): continue
        todo.append((bool(r), v.get("total") or UNKNOWN_BYTES, v.get("url") or "", c))
    batch, size = [], 0
    for retried, n, url, c in sorted(todo):
        if batch and (retried or size + n > max_bytes or len(batch) >= limit): break
        batch.append(c); size += n
        if retried: break
    return batch


def classify(line, published, c):
    """(state, why) of one CCN from a finished run's report."""
    if c in published: return "published", ""
    why = line.get("skip") or line.get("hold")
    if why:
        if why.startswith(TRANSIENT): return "retry", why
        if why.startswith("unchanged:"): return "unchanged", why
        return "held", why
    if line.get("defer"): return "retry", "deferred: " + str(line["defer"])
    return "retry", "no result for this CCN"


def quiet_seconds(now):
    """Seconds to wait so a batch does not start just before an hl-consume tick."""
    for h in TICKS_UTC:
        tick = now.replace(hour=h, minute=0, second=0, microsecond=0)
        left = (tick - now).total_seconds()
        if -90 <= left <= QUIET_MIN * 60: return int(left + 120)
    return 0


def record(c, state, why, done, **more):
    tries = done.get(c, {}).get("tries", 0) + 1
    if state == "retry" and tries >= MAX_TRIES: state = "failed"
    mark(c, state, why[:600], tries=tries, **more)


def read_report(run):
    try:
        with open(os.path.join(run, "report.json")) as f: return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def settle_batch(jobs_path, batch, done):
    """Record a dispatched batch from its run's report. A run that died without one counts as a try for each
    CCN. False when the batch did not finish."""
    try:
        with open(jobs_path + ".run") as f: run = f.read().strip()
    except FileNotFoundError:
        return False
    rep = read_report(run)
    status = str(rep.get("status", "no report (the run died)"))
    published = set(rep.get("published") or [])
    finished = bool(published) or status in ("every candidate held", "nothing to publish")
    for c in batch:
        state, why = classify(rep.get("ccns", {}).get(c, {}), published, c)
        if not finished and state in ("published", "retry"): state, why = "retry", "batch did not finish: " + status[:200]
        record(c, state, why, done, run=run)
    for d in ("src", "daytona") + (("prebuilt",) if finished else ()):    # published canonicals are in R2
        shutil.rmtree(os.path.join(run, d), ignore_errors=True)
    return finished


def reconcile():
    """A publish the consumer finished later (recover()) is recorded as published."""
    for c, r in checkpoint().items():
        if r["state"] in ("retry", "failed") and r.get("run") and c in (read_report(r["run"]).get("published") or []):
            mark(c, "published", run=r["run"])


def run(limit, lane):
    bad = 0
    while not os.path.exists(os.path.join(D, "STOP")):
        reconcile()
        planned, done = read("plan.json", {}), checkpoint()
        inflight = read("inflight.json", None)
        if inflight:       # a killed driver: the consumer may have finished (or recovered) the batch
            settle_batch(inflight["jobs"], inflight["ccns"], done)
            os.remove(os.path.join(D, "inflight.json")); continue
        ccns = next_batch(planned, done, limit, consume.MAX_BATCH_BYTES)
        if not ccns:
            print("reparse: every planned page has a result", flush=True); return 0
        wait = quiet_seconds(datetime.datetime.now(datetime.timezone.utc))
        if wait:
            print(f"reparse: leaving room for hl-consume, waiting {wait}s", flush=True); time.sleep(wait); continue
        jobs = os.path.join(D, "batches", f"{int(time.time())}.json")
        os.makedirs(os.path.dirname(jobs), exist_ok=True)
        with open(jobs, "w") as f:
            json.dump([{"ccn": c, "url": planned[c]["url"], "total": planned[c].get("total") or 0} for c in ccns], f)
        write("inflight.json", {"jobs": jobs, "ccns": ccns})
        t = time.time()
        rc = subprocess.run([sys.executable, os.path.join(HERE, "cloud_consume.py"), "--reparse", jobs,
                             "--limit", str(limit), "--lane", lane, "--live"]).returncode
        left = []
        try:
            with open(jobs + ".left") as f: left = json.load(f).items()
        except FileNotFoundError:
            pass
        for c, why in left: record(c, *classify({"hold": why}, (), c), done)
        ran = os.path.exists(jobs + ".run")
        left = list(left)
        ok = settle_batch(jobs, [c for c in ccns if c not in dict(left)], done) if ran else False
        os.remove(os.path.join(D, "inflight.json"))
        states = collections.Counter(r["state"] for c, r in checkpoint().items() if c in ccns)
        print(f"reparse: batch of {len(ccns)} rc={rc} {round(time.time() - t)}s {dict(states)}; "
              f"{len(checkpoint())}/{len(planned)} recorded", flush=True)
        if ok or (not ran and len(left) == len(ccns) and not any(w.startswith("deny list") for _, w in left)):
            bad = 0
        elif not ran and rc == 0:
            print("reparse: the consumer did not start a run (lock held); waiting", flush=True); time.sleep(240)
        else:
            bad += 1
            if bad >= 8:
                print("reparse: 8 batches in a row failed; stopping", file=sys.stderr); return 1
            time.sleep(min(1800, 120 * bad))
    print("reparse: STOP file present", flush=True)
    return 0


def reason(why):
    """One line per cause: "loss: gross", "refused by publisher gate: ... name-mismatch", ..."""
    m = re.match(r"(loss[^:]*: \w+)", why)
    if m: return m.group(1)
    m = re.search(r"category=([\w:-]+)", why)
    if m: return "publisher gate: " + m.group(1)
    return re.split(r"[:(;]", why)[0].strip()


def report():
    planned, done = read("plan.json", {}), checkpoint()
    states = collections.Counter(r["state"] for r in done.values())
    reasons = collections.Counter(reason(r["why"]) for r in done.values() if r["state"] in ("held", "failed", "retry"))
    print(json.dumps({"planned": len(planned), "recorded": len(done), "pending": len(set(planned) - set(done)),
                      "states": dict(states), "reasons": dict(reasons.most_common(30))}, indent=1))


def main(argv):
    os.makedirs(D, exist_ok=True)
    cmd = argv[0] if argv else ""
    if cmd == "plan": return 1 if plan() else 0
    if cmd == "report": report(); return 0
    if cmd == "run":
        limit = int(argv[argv.index("--limit") + 1]) if "--limit" in argv else 40
        lane = argv[argv.index("--lane") + 1] if "--lane" in argv else "auto"
        if not read("plan.json", {}): plan()
        return run(limit, lane)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
