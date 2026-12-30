#!/usr/bin/env python3
"""cloud_consume — detector lists to a published, verified batch without the Mini.

  cloud_consume.py [--limit N] [--ccns A,B] [--live] [--lane auto|oracle|daytona]

The consumer. Without --live nothing live is written.

Sources are fetched here (Daytona cannot reach hospital hosts), built with the native parser on
this host or fanned out to Daytona, staged in R2, then validated and published by
publish_stage.py (the Mini consumer and publisher code, R2 through the hl-publish Worker).
Selection, skips and ack are consume.py's. An interrupted live publish is finished first.
"""
import argparse, datetime, fcntl, json, os, re, subprocess, sys, tarfile, tempfile, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import consume, daytona_reparse, mini_consume, r2_cloud, sync_state

S = consume.S
RUNS = os.path.expanduser("~/.local/share/hl-cloud/runs")
IMAGE = "hlcloud:1"
LIB = os.path.expanduser("~/.local/lib/hl-cloud")       # hl-ingest, hl-ingest.x86_64 (build_ingest.sh)
FAN_OUT_BYTES = 15 * 10**8        # above this, Daytona's faster build repays shipping the sources
TMPFS_BYTES = 7 * 1024**3         # the build container's /Volumes/Share (RAM-backed): sources and parser work
# measured 2026-12-29, parser c2ac70dd9fe338fb: 4,405,297,152 bytes of tmpfs at the peak for a 3,442,779,351-byte
# CSV (1.28 x). The parser stops a build when its work disk has under 1 GiB free.
WORK_FACTOR, WORK_FLOOR = 1.3, 1024**3
DAYTONA_FREE = 4 * 1024**3        # free in the default 5 GiB sandbox once the image and tools are in
DOCKER = ["sudo", "-n", "docker"]
os.environ.setdefault("HL_PUBLISH_URL", "https://hl-publish.barkleesanders.workers.dev")


def sh(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def env_file(names, environ=None):
    """A 0600 file of NAME=value lines for `docker run --env-file`. Every name must be set and
    single-line (docker reads the file line by line); the caller removes the file."""
    environ = os.environ if environ is None else environ
    lines = []
    for k in names:
        v = environ.get(k)
        if v is None or "\n" in v or "\r" in v or not k.replace("_", "").isalnum():
            raise SystemExit(f"cannot pass {k} to the container: unset or not a single line")
        lines.append(f"{k}={v}\n")
    fd, path = tempfile.mkstemp(prefix="hl-env-")           # mkstemp creates it 0600
    with os.fdopen(fd, "w") as f: f.writelines(lines)
    return path


class Box:
    """A throwaway container whose /Volumes/Share is its own tmpfs (the parser requires a separate mount)."""

    def __init__(self, name, env=(), tmpfs=TMPFS_BYTES, extra=()):
        self.name = name
        cmd = DOCKER + ["run", "-d", "--rm", "--init", "--name", name, "--tmpfs", f"/Volumes/Share:rw,exec,size={tmpfs},mode=1777", *extra]
        path = env_file(env) if env else None
        try:
            # Values travel in a 0600 file read by docker. Never `sudo --preserve-env=NAME`: sudo writes
            # the preserved VALUES to the journal and /var/log/auth.log (the publish token, 2026-12-28).
            if path: cmd += ["--env-file", path]
            sh(cmd + [IMAGE, "sleep", "21600"], stdout=subprocess.DEVNULL)
        finally:
            if path: os.remove(path)

    def put(self, src_dir, dest, names=None):
        self.exec(["mkdir", "-p", dest])
        tar = subprocess.Popen(["tar", "-C", src_dir, "-chf", "-", *(names or ["."])], stdout=subprocess.PIPE)
        sh(DOCKER + ["exec", "-i", self.name, "tar", "-C", dest, "-xf", "-"], stdin=tar.stdout)
        if tar.wait(): raise RuntimeError("tar failed")

    def get(self, src_dir, dest, names):
        os.makedirs(dest, exist_ok=True)
        tar = subprocess.Popen(DOCKER + ["exec", self.name, "tar", "-C", src_dir, "-cf", "-", *names], stdout=subprocess.PIPE)
        sh(["tar", "-C", dest, "-xf", "-"], stdin=tar.stdout)
        if tar.wait(): raise RuntimeError("tar from container failed")

    def exec(self, cmd, **kw):
        return subprocess.run(DOCKER + ["exec", self.name, *cmd], check=kw.pop("check", True), **kw)

    def close(self):
        subprocess.run(DOCKER + ["rm", "-f", self.name], stdout=subprocess.DEVNULL)


def build_need(size):
    """Work-disk bytes a build of `size` source bytes needs."""
    return int(size * WORK_FACTOR) + WORK_FLOOR


def host_capacity(path=None):
    """The largest single source this host can fetch and build now."""
    free = mini_consume.disk_budget(os.path.join(path or os.path.expanduser("~"), "x"))
    return max(0, min(free, int((TMPFS_BYTES - WORK_FLOOR) / WORK_FACTOR)))


def fit_build(sizes):
    """{ccn: source bytes} -> (CCNs whose sources fit the build container together, {ccn: why not}).
    Anything left out is deferred whole, never cut."""
    keep, left, total = [], {}, 0
    for c, n in sizes.items():
        if build_need(total + n) > TMPFS_BYTES:
            left[c] = f"build needs {build_need(total + n)} bytes of work disk, the container has {TMPFS_BYTES}"
        else:
            keep.append(c); total += n
    return keep, left


def pick_lane(jobs, sizes):
    """Daytona for a large batch, unless one of its sandboxes could not hold its share."""
    if sum(sizes.values()) <= FAN_OUT_BYTES: return "oracle"
    shards = daytona_reparse.shard([{**j, "total": sizes[j["ccn"]]} for j in jobs], 8)
    return "daytona" if all(build_need(sum(j["total"] for j in s)) <= DAYTONA_FREE for s in shards) else "oracle"


def reparse(run, lane, aliases):
    """Fetched sources in run/src -> run/prebuilt + run/reparse.jsonl."""
    out = os.path.join(run, "prebuilt")
    os.makedirs(out, exist_ok=True)
    if lane == "daytona":
        work = os.path.join(run, "daytona"); os.makedirs(work, exist_ok=True)
        sh(["cp", os.path.join(run, "jobs.fetched.json"), os.path.join(work, "jobs.json")])
        sh([sys.executable, os.path.join(HERE, "daytona_reparse.py"), work, "--sandboxes", "8",
            "--src-dir", os.path.join(run, "src"), "--aliases", aliases, "--no-validate"])
        lines = []
        for d in sorted(os.listdir(work)):
            path = os.path.join(work, d, "reparse.jsonl")
            if os.path.exists(path):
                with open(path) as f: lines += f.readlines()
                sh(["cp", "-a", os.path.join(work, d, "out") + "/.", out])
        with open(os.path.join(run, "reparse.jsonl"), "w") as f: f.writelines(lines)
        return
    box = Box("hl-build-" + os.path.basename(run))
    try:
        box.put(HERE, "/Volumes/Share/app", ["reparse.py", "mini_consume.py", "normhash.py"])
        box.put(LIB, "/Volumes/Share/app", ["hl-ingest"])
        box.put(os.path.dirname(aliases), "/Volumes/Share/app", [os.path.basename(aliases)])
        box.put(run, "/Volumes/Share/run", ["src"])
        sh(["cp", os.path.join(run, "jobs.fetched.json"), os.path.join(run, "jobs.build.json")])
        with open(os.path.join(run, "jobs.build.json"), "rb") as f:
            sh(DOCKER + ["exec", "-i", box.name, "sh", "-c", "cat > /Volumes/Share/run/jobs.json"], stdin=f)
        box.exec(["python3", "/Volumes/Share/app/reparse.py", "/Volumes/Share/run", "--jobs", "2", "--no-validate"])
        box.get("/Volumes/Share/run", run, ["reparse.jsonl"])
        box.get("/Volumes/Share/run/out", out, ["."])
    finally:
        box.close()


def publish(run, bundle, mode):
    """run/{jobs.json,reparse.jsonl,prebuilt} -> report.json, via the unmodified consumer and publisher."""
    os.environ["HL_RUN_ID"] = os.path.basename(run)
    box = Box("hl-publish-" + os.path.basename(run), env=("HL_PUBLISH_URL", "HL_PUBLISH_TOKEN", "HL_RUN_ID",
                                                                   *[n for n in ("HL_MAX_RAW_CANONICAL",) if os.environ.get(n)]))
    try:
        box.put(HERE, "/Volumes/Share/app", ["publish_stage.py", "mini_consume.py", "r2_cloud.py", "restore_preflight.py", "reparse_gate.py"])
        home = "/Volumes/Share/home"
        with open(bundle, "rb") as f:
            box.exec(["mkdir", "-p", home])
            sh(DOCKER + ["exec", "-i", box.name, "tar", "-C", home, "-xzf", "-", "--warning=no-unknown-keyword"], stdin=f)
        box.put(LIB, home + "/.local/bin", ["hl-ingest"])
        box.exec(["sh", "-c", f"cd {home} && mkdir -p hl-fleet/results tools/hl-r2 hl-publish-tree/data/parsed hl-publish-tree/public/data/prices "
                  f"&& : > hl-publish-tree/data/_payer_raw.jsonl && : > hl-publish-tree/data/_compliance_per_hospital.jsonl "
                  f"&& : > hospital-ledger.env && cp /Volumes/Share/app/r2_cloud.py tools/hl-r2/r2_put.py"])
        # the base the publisher's slim step merges into, read from R2 like every later sync
        box.exec(["sh", "-c", f"cd {home}/hl-publish-tree/public/data && export HL_CAS_FILE= && "
                  "python3 /Volumes/Share/app/r2_cloud.py --get-file prices/index.json prices/index.json && "
                  "python3 /Volumes/Share/app/r2_cloud.py --get-file meta/summary.json summary.json && "
                  "python3 /Volumes/Share/app/r2_cloud.py --get-file meta/hospitals.json hospitals.json"])
        box.put(run, "/Volumes/Share/run", ["prebuilt", "reparse.jsonl"])
        with open(os.path.join(run, "jobs.json"), "rb") as f:
            sh(DOCKER + ["exec", "-i", box.name, "sh", "-c", "mkdir -p /Volumes/Share/run/src /Volumes/Share/run/out && cat > /Volumes/Share/run/jobs.json"], stdin=f)
        if mode == "--resume":
            box.exec(["sh", "-c", "cp /Volumes/Share/run/prebuilt/* /Volumes/Share/run/out/"])
            with open(os.path.join(run, "pending.json"), "rb") as f:
                sh(DOCKER + ["exec", "-i", box.name, "sh", "-c", "cat > /Volumes/Share/run/pending.json"], stdin=f)
        with open(os.path.join(run, "publish.log"), "a") as log:
            rc = box.exec(["env", "HOME=" + home, "python3", "/Volumes/Share/app/publish_stage.py", "/Volumes/Share/run",
                           *([mode] if mode else [])], check=False, stdout=log, stderr=subprocess.STDOUT, timeout=4 * 3600).returncode
        names = box.exec(["sh", "-c", "cd /Volumes/Share/run && ls report.json publisher-*.log cas.json 2>/dev/null"], capture_output=True, text=True, check=False).stdout.split()
        if names: box.get("/Volumes/Share/run", run, names)
        return rc
    finally:
        box.close()


def stage(run, prefix):
    out = os.path.join(run, "prebuilt")
    for name in sorted(os.listdir(out)):
        if not r2_cloud.put(os.path.join(out, name), f"{prefix}/{name}"): raise SystemExit("R2 staging failed; nothing published")
    r2_cloud.put(os.path.join(run, "reparse.jsonl"), f"{prefix}/reparse.jsonl")


def store(run, ccns):
    """Published canonicals into the R2 store: immutable by content hash, plus a current pointer."""
    bad = []
    for c in ccns:
        with open(os.path.join(run, "prebuilt", c + ".rust-receipt.json")) as f: r = json.load(f)
        base = f"_pipeline/store/{c}/{r['output_sha256']}"
        pointer = os.path.join(run, c + ".current.json")
        with open(pointer, "w") as f: json.dump({"key": base + ".json.gz", "sha256": r["output_sha256"], "source_sha256": r["input_sha256"], "run": os.path.basename(run)}, f)
        ok = (r2_cloud.put(os.path.join(run, "prebuilt", c + ".json.gz"), base + ".json.gz")
              and r2_cloud.put(os.path.join(run, "prebuilt", c + ".rust-receipt.json"), base + ".rust-receipt.json")
              and r2_cloud.put(pointer, f"_pipeline/store/{c}/current.json"))
        if not ok: bad.append(c)
    return bad


def settle(run, batch, live):
    """Apply a finished run's report: skip ledger, R2 canonical store, ack, stale list."""
    with open(os.path.join(run, "report.json")) as f: rep = json.load(f)
    published = set(rep.get("published") or [])
    if live:
        skips = consume.load("skips.json", {})
        for j in batch:
            if j.get("why") == "reparse": continue       # a re-run keeps its own checkpoint (reparse_all.py)
            v = rep["ccns"].get(j["ccn"], {})
            why = v.get("skip") or v.get("hold")
            key = j["ccn"] + (":discovery" if j.get("source") == "discovery" else "")
            if why: skips[key] = {"url": j["url"], "head_sha": j["head_sha"], "why": why[:300], "at": time.time()}
            elif j["ccn"] in published: skips.pop(key, None)
        consume.save("skips.json", skips)
        done = {(j["ccn"], j["url"]) for j in batch if j.get("source") == "discovery" and j["ccn"] in published}
        if done:
            consume.save("candidates.json", [e for e in consume.load("candidates.json", []) if (e["ccn"], e["url"]) not in done])
    if published:
        rep["store_failed"] = store(run, sorted(published))
        rep["acked_urls"] = consume.ack(batch, published)
        consume.save("stale.json", [e for e in consume.load("stale.json", []) if e["ccn"] not in published])
    return rep


def pending_in_r2(run):
    """Fetch the pending-publish record; False when R2 has none. Any other failure stops the run."""
    key = f"_pipeline/staging/{os.path.basename(run)}/pending.json"
    if r2_cloud.etag(key) is None: return False
    if not r2_cloud.get_file(key, os.path.join(run, "pending.json")): raise SystemExit("cannot read the pending record")
    return True


def finished(run):
    try:
        with open(os.path.join(run, "report.json")) as f: rep = json.load(f)
    except (FileNotFoundError, ValueError):
        return False
    return bool(rep.get("published")) or not str(rep.get("status", "")).startswith(("LIVE PUBLISH", "uploaded", "resume"))


def recover(bundle):
    """Finish the last live run if it was interrupted after its upload began."""
    last = consume.load("cloud_inflight.json", None)
    if not last: return
    run = last["run"]
    if not finished(run) and pending_in_r2(run):
        print(f"resuming interrupted publish: {run}", flush=True)
        for name in ("report.json",):
            if os.path.exists(os.path.join(run, name)): os.remove(os.path.join(run, name))
        publish(run, bundle, "--resume")
        if not finished(run): raise SystemExit(f"publish still unfinished, no new batch until it is: {run}")
    if os.path.exists(os.path.join(run, "report.json")):
        print(json.dumps(settle(run, last["batch"], True)))
    os.remove(os.path.join(S, "cloud_inflight.json"))


def denied_pairs():
    """(ccn, source_url) pairs of the identity deny list, read with the guard's own strict loader from the
    list beside the guard (one rule, no second parser). None when it is missing, invalid or empty."""
    for d in (HERE, os.path.join(HERE, "..", "..", "scripts")):
        if os.path.exists(os.path.join(d, "hl_r2_guard.py")):
            if d not in sys.path: sys.path.insert(0, d)
            try:
                import hl_r2_guard
                return {(c, e["source_url"]) for c, es in hl_r2_guard.load_denylist().items() for e in es}
            except Exception:
                return None
    return None


def site_registry():
    req = urllib.request.Request("https://hospitalledger.com/data/hospitals.json", headers={"User-Agent": "hl-consume/1"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return {h["ccn"]: h for h in json.load(resp)}


def discovery_jobs(batch, limit, only, holds, names, capacity=0):
    """The discovery bridge's candidates, in the capacity the detector's lists left."""
    have = {j["ccn"] for j in batch}
    candidates = [e for e in consume.load("candidates.json", []) if e["ccn"] not in have]
    if not candidates or len(batch) >= limit: return []
    jobs, left = consume.discovery_batch(candidates, only, holds, names, site_registry(), denied_pairs(), consume.load("skips.json", {}),
                                         S, limit - len(batch), consume.MAX_BATCH_BYTES - sum(j.get("total") or 0 for j in batch), time.time(),
                                         0 if batch else capacity)
    for c, why in sorted(left.items()): print(f"discovery: {c} left out: {why}", flush=True)
    print(f"discovery: {len(jobs)} of {len(candidates)} candidates in this batch", flush=True)
    return jobs


def reparse_jobs(path, holds, names, denied):
    """(jobs, {ccn: why left out}) for a re-run of live pages from their own source files. `path` holds
    [{ccn, url, total}], url being the live record's source_url. Holds, the quarantine, 050616, a denied
    pair and an unreadable deny list take nothing."""
    with open(path) as f: want = json.load(f)
    if not denied: return [], {e["ccn"]: "deny list unreadable or empty; failing closed" for e in want}
    bad = {(c, consume._norm(u)) for c, u in denied}
    jobs, left = [], {}
    for e in want:
        c, url = e["ccn"], str(e.get("url") or "")
        if c in ("150042", "050616") or c in holds: left[c] = "quarantined or adjudicated hold"
        elif c not in names: left[c] = "no longer in the live index"
        elif not url.startswith(("http://", "https://")): left[c] = "live record has no http source url"
        elif (c, consume._norm(url)) in bad: left[c] = "denied (CCN, file) pair"
        else: jobs.append({"ccn": c, "name": names[c], "url": url, "why": "reparse", "total": e.get("total") or 0, "head_sha": "reparse"})
    return jobs, left


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--ccns")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--lane", default="auto", choices=["auto", "oracle", "daytona"])
    ap.add_argument("--restore", metavar="SOURCED_JSON",
                    help="republish unpublished CCNs from verified replacement URLs (consume.restore_batch); at most 10 a run")
    ap.add_argument("--reparse", metavar="JOBS_JSON", help="re-run these live pages from their own source files (reparse_all.py)")
    a = ap.parse_args()
    raised = os.environ.pop("HL_MAX_RAW_CANONICAL", None)     # put back below, once the batch is that one hospital
    if raised and (a.reparse or not re.fullmatch(r"\w{6}", a.ccns or "")):
        raise SystemExit("HL_MAX_RAW_CANONICAL lifts the size hold for one hospital: name it with --ccns (not with --reparse)")
    lock = open(os.path.join(S, "consume.lock"), "w")        # shared with consume.py: one consumer at a time
    try:
        if a.live: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a dry run changes no consumer state
    except BlockingIOError:
        print("another consumer holds the lock"); return 0
    os.environ["HL_PUBLISH_TOKEN"] = open(os.path.expanduser("~/.config/hl-cloud/token")).read().strip()
    bundle, source, build_id = sync_state.sync()
    with tarfile.open(bundle) as tf:
        text = tf.extractfile("hl-fleet/adjudicated_holds.txt").read().decode()
        alias_bytes = tf.extractfile("hl-fleet/data/header_aliases.json").read()
    aliases = os.path.join(os.path.dirname(bundle), "header_aliases.json")
    with open(aliases, "wb") as f: f.write(alias_bytes)
    ours = subprocess.run([os.path.join(LIB, "hl-ingest"), "--version"], capture_output=True, text=True, check=True).stdout.split()[-1]
    if ours != build_id:
        raise SystemExit(f"parser build {ours} differs from the state bundle's {build_id}; run build_ingest.sh (failing closed)")
    if a.live: recover(bundle)
    holds = {l.split()[0] for l in text.splitlines() if l.strip() and not l.startswith("#")}
    if not holds: raise SystemExit("empty holds file; failing closed")
    req = urllib.request.Request("https://hospitalledger.com/data/prices/index.json", headers={"User-Agent": "hl-consume/1"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        names = {h["ccn"]: h.get("name") or h["ccn"] for h in json.load(resp)["hospitals"]}
    only = set(a.ccns.split(",")) if a.ccns else None
    capacity = host_capacity()
    if a.reparse:
        batch, left = reparse_jobs(a.reparse, holds, names, denied_pairs())
        for c, why in sorted(left.items()): print(f"reparse: {c} left out: {why}", flush=True)
        with open(a.reparse + ".left", "w") as f: json.dump(left, f)
    elif a.restore:
        batch, left = consume.restore_batch(a.restore, only, holds, names, site_registry(), denied_pairs(), a.limit, capacity)
        for c, why in sorted(left.items()): print(f"restore: {c} left out: {why}", flush=True)
    else:
        batch = consume.select(a.limit, only, holds, names, time.time(), capacity)
        try:
            batch += discovery_jobs(batch, a.limit, only, holds, names, capacity)
        except Exception as e:       # the detector's batch still runs; no candidate is taken
            print(f"DISCOVERY CANDIDATES SKIPPED: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    batch = consume.floor_replaced(batch, consume.load("state.json", {"urls": {}})["urls"])
    if not batch:
        print("nothing to consume"); return 0
    if raised:
        if [j["ccn"] for j in batch] != [a.ccns]: raise SystemExit(f"size hold not lifted: the batch is not just {a.ccns}")
        os.environ["HL_MAX_RAW_CANONICAL"] = raised
    stamp = f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
    run = os.path.join(RUNS, stamp); os.makedirs(os.path.join(run, "src"))
    with open(os.path.join(run, "jobs.json"), "w") as f: json.dump(batch, f)
    if a.reparse:
        with open(a.reparse + ".run", "w") as f: f.write(run)
    t0 = time.time()
    r = sh([sys.executable, os.path.join(HERE, "fetch.py"), run], capture_output=True, text=True)
    fetched = json.loads(r.stdout.strip().splitlines()[-1])
    deferred = dict(fetched.get("deferred") or {})
    sizes = {j["ccn"]: os.path.getsize(os.path.join(run, "src", j["ccn"])) for j in batch
             if j["ccn"] not in fetched["failed"] and j["ccn"] not in deferred}
    keep, too_big = fit_build(sizes)
    deferred.update(too_big)
    for c in too_big: os.remove(os.path.join(run, "src", c))
    for c, why in deferred.items(): print(f"DEFERRED {c}: {why}", file=sys.stderr, flush=True)
    ok = [j for j in batch if j["ccn"] in keep]
    with open(os.path.join(run, "jobs.fetched.json"), "w") as f: json.dump(ok, f)
    lane = a.lane if a.lane != "auto" else pick_lane(ok, {c: sizes[c] for c in keep})
    timing = {"fetch_s": fetched["fetch_s"], "bytes": fetched["bytes"], "lane": lane, "state_from": source}
    t = time.time()
    if ok:
        try:
            reparse(run, lane, aliases)
        except (subprocess.CalledProcessError, RuntimeError) as e:
            if lane != "daytona": raise
            print(f"Daytona lane failed ({e}); building here", flush=True)
            timing["lane"] = "oracle (daytona failed)"; reparse(run, "oracle", aliases)
    else:
        os.makedirs(os.path.join(run, "prebuilt"), exist_ok=True); open(os.path.join(run, "reparse.jsonl"), "w").close()
    timing["build_s"] = round(time.time() - t, 1)
    lines = {}
    with open(os.path.join(run, "reparse.jsonl")) as f:
        for r in map(json.loads, f): lines[r["ccn"]] = r
    for c, why in fetched["failed"].items(): lines[c] = {"ccn": c, "skip": why}
    for c, why in deferred.items(): lines[c] = {"ccn": c, "defer": why}
    other = sorted({r["build_id"] for r in lines.values() if r.get("build_id") not in (None, build_id)})
    if other: raise SystemExit(f"a lane built with parser {other}, not {build_id}; nothing staged or published")
    with open(os.path.join(run, "reparse.jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in lines.values())
    sh(["rm", "-rf", os.path.join(run, "src"), os.path.join(run, "daytona")])
    t = time.time(); stage(run, f"_pipeline/staging/{stamp}"); timing["stage_s"] = round(time.time() - t, 1)
    if a.live: consume.save("cloud_inflight.json", {"run": run, "batch": batch})
    t = time.time(); rc = publish(run, bundle, "--live" if a.live else ""); timing["publish_s"] = round(time.time() - t, 1)
    timing["total_s"] = round(time.time() - t0, 1)
    if not os.path.exists(os.path.join(run, "report.json")):
        raise SystemExit(f"no report (rc={rc}); see {run}/publish.log")
    unfinished = a.live and not finished(run)
    rep = settle(run, batch, a.live)
    rep.update(rc=rc, run_dir=run, cloud=timing, at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    if a.live and not unfinished: os.remove(os.path.join(S, "cloud_inflight.json"))
    r2_cloud.put(os.path.join(run, "report.json"), f"_pipeline/staging/{stamp}/report.json")
    with open(os.path.join(S, "consume.jsonl"), "a") as f: f.write(json.dumps(rep) + "\n")
    print(json.dumps(rep, indent=1))
    return rc


if __name__ == "__main__":
    sys.exit(main())
