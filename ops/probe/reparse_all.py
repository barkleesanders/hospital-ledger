#!/usr/bin/env python3
"""reparse_all plan|run|report|requeue FILE WHY — re-run every live priced page from its own source file, resumably.

State in ~/.local/state/hl-reparse/: plan.json {ccn: {url, source_updated, total}} read from each live
record; done.jsonl, one line per finished CCN (the checkpoint; the last line for a CCN wins).

`run` feeds batches to `cloud_consume.py --reparse FILE`, so fetch, build, gates, lock and publisher are the
consumer's own. Up to PREPARING batches are fetched and built ahead (--prepare: no lock, nothing live) while one
publishes (--prepared RUN --live). Publishing stays one batch at a time under the consumer lock, and none starts
close to an hl-consume tick. Stop it with `touch ~/.local/state/hl-reparse/STOP`; start again to continue: batches
already built are kept, half-built ones are done again.

`requeue` runs pages again after a fix: FILE lists CCNs, WHY says which fix. It only adds lines to done.jsonl, so it
is safe beside a running driver; a page in a batch at that moment is named and must be queued later.
"""
import collections, datetime, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import consume, hl_disk

D = os.environ.get("HL_REPARSE_STATE") or os.path.expanduser("~/.local/state/hl-reparse")
SITE = "https://hospitalledger.com"
NEVER = {"150042", "050616"}                # quarantine; owner keeps 050616 unpublished
UNKNOWN_BYTES = 5 * 10**8                   # batch budget for a source the detector never sized
TICKS_UTC, QUIET_MIN = (1, 7, 13, 19), 30   # hl-consume (05/11/17/23 PT)
MAX_TRIES = 3
# Measured 2026-12-31, 58 batches of about 3 GB: fetch, build and copy took a median 273 s, checks and publishing
# 180 s. Two at a time keep the one publisher busy. READY bounds the built batches that wait on this disk.
PREPARING, READY = 2, 2
POLL_S = 10                                 # between looks at a running publish step
STALE, NO_ROOM = 3, 4                       # cloud_consume.STALE and NO_ROOM
RUNS = os.path.expanduser("~/.local/share/hl-cloud/runs")
# reasons that are about this run or this host, not about the file: tried again, up to MAX_TRIES
TRANSIENT = ("rollback copy", "reparse gate could not judge", "unreadable after", "fetch error", "fetch host error",
             "validation error", "deny list unreadable", "guard would refuse: guard could not",
             "moved: ", "live link unreadable")
# a page that failed for one of these cannot have broken its batch: such pages are tried again together
TOGETHER = ("unreadable after", "moved: ", "live link unreadable", "left out by the consumer", "queued again: ")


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


def next_batch(planned, done, limit, max_bytes, busy=()):
    """Smallest sources first, first tries before retries. Pages sharing a file stay together. A CCN deferred
    or errored is retried up to MAX_TRIES: alone, unless its reason is one that cannot break a batch (TOGETHER).
    `busy` pages are in a batch already."""
    todo = []
    for c, v in planned.items():
        r = done.get(c)
        if c in busy or r and not (r["state"] == "retry" and r.get("tries", 0) < MAX_TRIES): continue
        rank = 0 if not r else 1 if str(r.get("why", "")).startswith(TOGETHER) else 2
        todo.append((rank, v.get("total") or UNKNOWN_BYTES, v.get("url") or "", c))
    batch, size, kind = [], 0, None
    for rank, n, url, c in sorted(todo):
        if batch and (rank != kind or size + n > max_bytes or len(batch) >= limit): break
        batch.append(c); size += n; kind = rank
        if rank == 2: break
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
    if state == "retry" and hl_disk.about_room(why):     # this disk, not the page: no try. What was seen of its size makes
        seen, planned = re.search(r"it has over (\d+) bytes", why), read("plan.json", {})      # the next start wait for that room
        if seen and c in planned and int(seen.group(1)) > (planned[c].get("total") or 0):
            planned[c] = {**planned[c], "total": int(seen.group(1))}; write("plan.json", planned)
        tries -= 1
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
    run = path_in(jobs_path + ".run")
    if not run: return False
    rep = read_report(run)
    status = str(rep.get("status", "no report (the run died)"))
    published = set(rep.get("published") or [])
    finished = bool(published) or status in ("every candidate held", "nothing to publish")
    for c in batch:
        if done.get(c, {}).get("run") == run: continue                    # recorded before a kill
        state, why = classify(rep.get("ccns", {}).get(c, {}), published, c)
        if not finished and state in ("published", "retry") and not hl_disk.about_room(why): state, why = "retry", "batch did not finish: " + status[:200]
        record(c, state, why, done, run=run)
    # A consumer that ended between the publish and its last step still needs its pages: recover() stores them.
    stored = (consume.load("cloud_inflight.json", None) or {}).get("run") != run
    for d in ("src", "daytona") + (("prebuilt",) if finished and stored else ()):
        shutil.rmtree(os.path.join(run, d), ignore_errors=True)
    return finished


def follow_moves(left):
    """A page another run moved to a different file is re-run from the file it shows now."""
    moved = {c: w[len("moved: "):] for c, w in left.items() if w.startswith("moved: ")}
    if not moved: return
    planned = read("plan.json", {})
    for c, url in moved.items():
        if c in planned: planned[c] = {**planned[c], "url": url, "total": None}
    write("plan.json", planned)


def path_in(name):
    """The run directory a consumer wrote to `name`, only when it is one of ours."""
    try:
        with open(name) as f: run = os.path.realpath(f.read().strip())
    except FileNotFoundError:
        return None
    return run if os.path.dirname(run) == os.path.realpath(RUNS) else None


def discard(slot):
    """Remove what a failed or half-done preparation left on this disk. It published nothing."""
    run = path_in(slot["jobs"] + ".preparing")
    if run and not os.path.exists(os.path.join(run, "report.json")): shutil.rmtree(run, ignore_errors=True)


def ready(slot):
    """The slot's finished build, or None. One with a report was published before."""
    run = path_in(slot["jobs"] + ".preparing")
    has = lambda name: os.path.exists(os.path.join(run, name))
    return run if run and has("prepared.json") and not has("report.json") else None


def save_slots(slots):
    write("preparing.json", [{"jobs": s["jobs"], "ccns": s["ccns"]} for s in slots])


def new_slot(ccns, planned):
    os.makedirs(os.path.join(D, "batches"), exist_ok=True)
    n = int(time.time())
    while os.path.exists(os.path.join(D, "batches", f"{n}.json")): n += 1
    jobs = os.path.join(D, "batches", f"{n}.json")
    with open(jobs, "w") as f:
        json.dump([{"ccn": c, "url": planned[c]["url"], "total": planned[c].get("total") or 0} for c in ccns], f)
    return {"jobs": jobs, "ccns": ccns, "proc": None}


def consumer(jobs, limit, lane, *mode):
    return subprocess.Popen([sys.executable, os.path.join(HERE, "cloud_consume.py"), "--reparse", jobs,
                             "--limit", str(limit), "--lane", lane, *mode])


def room_for(ccns, planned, slots):
    """A preparation starts only when its sources and what is built from them fit in both limits of hl_disk.py, beside what
    the preparations under way have claimed there and not written yet."""
    need = hl_disk.need_of([planned.get(c, {}) for c in ccns])
    return need <= hl_disk.make_room(RUNS, need)


def read_left(jobs):
    try:
        with open(jobs + ".left") as f: return json.load(f)
    except FileNotFoundError:
        return {}


def reconcile():
    """A publish the consumer finished later (recover()) is recorded as published."""
    for c, r in checkpoint().items():
        if r["state"] in ("retry", "failed") and r.get("run") and c in (read_report(r["run"]).get("published") or []):
            mark(c, "published", run=r["run"])


def run(limit, lane):
    bad, slots, built, misses, short, naps = 0, [], 0, {}, [], [0]
    waits = lambda pages: hl_disk.waiting(consume.S, "-reparse", pages, mark=True)       # for hl-monitor

    def pause():
        """The disk put a batch off. Wait longer each time: every new try downloads and builds again."""
        waits([1]); naps[0] += 1; time.sleep(min(3600, 60 * 2 ** (naps[0] - 1)))
    for old in read("preparing.json", []):       # built before a restart: still good; half built: done again
        if ready(old): slots.append({**old, "proc": None})
        else: discard(old)
    save_slots(slots)

    def start_more():
        """Begin one preparation if there is a free place and room for it. True when one began."""
        working = [s for s in slots if s["proc"] and s["proc"].poll() is None]
        if len(working) >= PREPARING or len(slots) >= PREPARING + READY or os.path.exists(os.path.join(D, "STOP")): return False
        planned, busy = read("plan.json", {}), {c for s in slots for c in s["ccns"]}
        # A publish that a kill cut off is finished by the next publish step (the consumer's recover()). Its pages are
        # not built again meanwhile. With no batch left to publish they are, as then nothing would finish it.
        reconcile()
        if slots: busy |= {j["ccn"] for j in (consume.load("cloud_inflight.json", None) or {}).get("batch", ())}
        ccns = next_batch(planned, checkpoint(), limit, consume.MAX_BATCH_BYTES, busy)
        short.clear()
        while ccns and not room_for(ccns, planned, slots):
            size = planned[ccns[0]].get("total") or 0
            if not slots and len(ccns) == 1 and size > hl_disk.most():             # no wait would ever make room for it
                mark(ccns[0], "held", f"source of {size} bytes is over the {hl_disk.most()} this host may hold (hl_disk.py)")
                return True
            if slots or len(ccns) == 1: short.append(len(ccns)); return False      # wait; the loop below comes back here
            ccns = ccns[:len(ccns) // 2]                                           # nothing else runs: a smaller batch may fit
        if not ccns: return False
        slots.append(new_slot(ccns, planned))
        try:
            save_slots(slots)                                                     # on disk before the build begins
            slots[-1]["proc"] = consumer(slots[-1]["jobs"], limit, lane, "--prepare")
        except BaseException:
            slots.pop(); raise                                                    # nothing began: no try is counted
        return True

    try:
        while not os.path.exists(os.path.join(D, "STOP")):
            reconcile()
            done = checkpoint()
            inflight = read("inflight.json", None)
            if inflight:       # a killed driver: the consumer may have finished (or recovered) the batch
                if os.path.exists(inflight["jobs"] + ".run"):          # without it nothing began: the built batch is still good
                    settle_batch(inflight["jobs"], inflight["ccns"], done)
                    slots = [s for s in slots if s["jobs"] != inflight["jobs"]]; save_slots(slots)
                os.remove(os.path.join(D, "inflight.json")); continue
            if start_more(): continue
            if not slots:
                if os.path.exists(os.path.join(D, "STOP")): continue
                if short:                        # pages are left, the disk limit holds them
                    print(f"reparse: no room on this disk for the next page; waiting. {hl_disk.CAP} bytes is the limit for Hospital "
                          f"Ledger files, {hl_disk.FLOOR} must stay free", flush=True)
                    waits(short); time.sleep(300); continue
                print("reparse: every planned page has a result", flush=True); return 0
            slot = next((s for s in slots if not s["proc"] or s["proc"].poll() is not None), None)
            if not slot: time.sleep(5); continue
            if slot["proc"] and slot["proc"].returncode == NO_ROOM:      # another job took the room first: no page is to blame
                slots.remove(slot); save_slots(slots); pause(); continue
            if ready(slot):
                if not slot.get("counted"): built += 1; slot["counted"] = True
                outcome = publish_slot(slot, limit, lane, done, start_more)
            else:
                # no sandbox answered: not held against the pages while nothing else builds either
                key = tuple(slot["ccns"])
                first, n = misses.get(key, (built, 0)); misses[key] = (first, n + 1)
                outcome = unbuilt_slot(slot, done, n >= 2 and built > first)
            if outcome == "no room": pause(); continue
            if outcome == "waiting": continue
            if outcome != "again": slots.remove(slot); save_slots(slots)
            if os.path.exists(os.path.join(D, "inflight.json")): os.remove(os.path.join(D, "inflight.json"))
            if outcome == "ok":
                bad, done = 0, checkpoint()
                if all(hl_disk.about_room(done.get(c, {}).get("why")) for c in slot["ccns"]): pause()
                else: naps[0] = 0; waits([])
                continue
            bad += 1
            if bad >= 8:
                print("reparse: 8 batches in a row failed; stopping", file=sys.stderr); return 1
            if outcome != "stale": time.sleep(min(1800, 120 * bad))
        print("reparse: STOP file present", flush=True)
        return 0
    finally:                                     # builds under way end by themselves, so no sandbox is left behind
        waits([])
        for s in slots:                          # and stay for the next start
            if s["proc"]: s["proc"].wait()


def finish_slot(slot, done, left, t, rc):
    run = path_in(slot["jobs"] + ".run")         # named, so that a restart does not record these pages twice
    for c, why in left.items(): record(c, *classify({"hold": why}, (), c), done, **({"run": run} if run else {}))
    follow_moves(left)
    states = collections.Counter(r["state"] for c, r in checkpoint().items() if c in slot["ccns"])
    print(f"reparse: batch of {len(slot['ccns'])} rc={rc} {round(time.time() - t)}s {dict(states)}; "
          f"{len(checkpoint())}/{len(read('plan.json', {}))} recorded", flush=True)


def unbuilt_slot(slot, done, count=False):
    """Settle a batch whose preparation gave no build. Each page loses a try, so one that breaks its batch is
    tried alone next; not when no sandbox answered, unless `count`. rc 0 without a build: the consumer took none."""
    jobs, rc = slot["jobs"], slot["proc"].returncode if slot["proc"] else 0
    left = {c: w for c, w in read_left(jobs).items() if c in slot["ccns"]}
    rest = [c for c in slot["ccns"] if c not in left]
    if count or rc == 0 or (os.path.exists(jobs + ".preparing") and not os.path.exists(jobs + ".nobuild")):
        for c in rest: record(c, "retry", f"batch did not finish: nothing built (rc {rc})", done)
    finish_slot(slot, done, left, time.time(), rc)
    discard(slot)
    return "bad" if rest or any(w.startswith("deny list") for w in left.values()) else "ok"


def publish_slot(slot, limit, lane, done, meanwhile=lambda: False):
    """Publish a built batch. "ok"; "bad"; "stale": it must be built again; "waiting": it could not start yet;
    "again": the publish step failed before it took the build, which is kept and held against no page; "no room": the same
    because of this disk.
    `meanwhile` begins the next preparation, if one may begin: the checks run in a sandbox for minutes, and this host
    did nothing in that time (2027-01-01: two batches took about 950 s, of which 600 s were such waits)."""
    jobs, ccns, build = slot["jobs"], slot["ccns"], ready(slot)
    wait = quiet_seconds(datetime.datetime.now(datetime.timezone.utc))
    if wait:
        print(f"reparse: leaving room for hl-consume, waiting {wait}s", flush=True); time.sleep(wait); return "waiting"
    slot.setdefault("left", read_left(jobs))     # left out when it was prepared; the publish step writes its own list
    if os.path.exists(jobs + ".left"): os.remove(jobs + ".left")
    write("inflight.json", {"jobs": jobs, "ccns": ccns})
    t = time.time()
    proc = consumer(jobs, limit, lane, "--prepared", build, "--live")
    while proc.poll() is None:
        try: began = meanwhile()
        except Exception as e:                   # never leave a publish step behind; run() meets the same fault after it
            print(f"reparse: no new batch during this publish step: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            began, meanwhile = False, lambda: False
        if not began: time.sleep(POLL_S)
    rc = proc.returncode
    ran, inflight = os.path.exists(jobs + ".run"), os.path.join(D, "inflight.json")
    if not ran and (rc or not os.path.exists(jobs + ".left")):
        os.remove(inflight)
        if rc == NO_ROOM: return "no room"
        if rc == STALE:
            shutil.rmtree(build, ignore_errors=True); return "stale"
        if rc: print(f"reparse: the publish step failed before it began (rc {rc}); the build is kept", flush=True); return "again"
        print("reparse: the consumer did not start a run (lock held); waiting", flush=True); time.sleep(60); return "waiting"
    left = {c: w for c, w in {**slot["left"], **read_left(jobs)}.items() if c in ccns}
    rest = [c for c in ccns if c not in left]
    if ran: ok = settle_batch(jobs, rest, done)
    else:                                        # the consumer took none of them (it could not date the live file)
        for c in rest: record(c, "retry", "left out by the consumer for the next run", done)
        ok = True; shutil.rmtree(build, ignore_errors=True)
    finish_slot(slot, done, left, t, rc)         # run() forgets the slot first, then inflight.json
    return "bad" if not ok or any(w.startswith("deny list") for w in left.values()) else "ok"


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


def requeue(path, why):
    """Queue the CCNs listed in `path` again, with all their tries. (queued, left out)"""
    with open(path) as f: want = list(dict.fromkeys(f.read().split()))
    planned, busy = read("plan.json", {}), {c for s in read("preparing.json", []) for c in s["ccns"]}
    busy |= set((read("inflight.json", None) or {}).get("ccns", ()))
    out = {c: "never published" if c in NEVER else "not in the plan" if c not in planned else "in a batch now"
           for c in want if c in NEVER or c not in planned or c in busy}
    queued = [c for c in want if c not in out]
    for c in queued: mark(c, "retry", "queued again: " + why, tries=0)
    return queued, out


def main(argv):
    os.makedirs(D, exist_ok=True)
    cmd = argv[0] if argv else ""
    if cmd == "plan": return 1 if plan() else 0
    if cmd == "report": report(); return 0
    if cmd == "requeue" and len(argv) == 3:
        queued, out = requeue(*argv[1:])
        print(f"queued again: {len(queued)}; left out: {len(out)}")
        for c, reason in out.items(): print(c, reason)
        return 0
    if cmd == "run":
        limit = int(argv[argv.index("--limit") + 1]) if "--limit" in argv else 40
        lane = argv[argv.index("--lane") + 1] if "--lane" in argv else "auto"
        if not read("plan.json", {}): plan()
        return run(limit, lane)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
