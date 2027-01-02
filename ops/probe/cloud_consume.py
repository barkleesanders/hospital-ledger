#!/usr/bin/env python3
"""cloud_consume — detector lists to a published, verified batch without the Mini.

  cloud_consume.py [--limit N] [--ccns A,B] [--live] [--lane auto|oracle|daytona]

The consumer. Without --live nothing live is written.

Sources are fetched here (Daytona cannot reach hospital hosts), built with the native parser in
Daytona sandboxes (on this host only with --lane oracle), staged in R2, then validated and turned into pages by
publish_stage.py (the Mini consumer and publisher code) in another sandbox, and uploaded from here through the
hl-publish Worker (daytona_publish.py). --lane oracle and --restore still run publish_stage.py in a container here.
Selection, skips and ack are consume.py's. An interrupted live publish is finished first.
"""
import argparse, datetime, fcntl, hashlib, json, math, os, re, resource, shutil, subprocess, sys, tarfile, tempfile, time, urllib.request

from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import consume, daytona_publish, daytona_reparse, hl_disk, mini_consume, r2_cloud, sync_state

S = consume.S
RUNS = os.path.expanduser("~/.local/share/hl-cloud/runs")
IMAGE = "hlcloud:1"
LIB = os.path.expanduser("~/.local/lib/hl-cloud")       # hl-ingest, hl-ingest.x86_64 (build_ingest.sh)
SHARD_BYTES, MAX_SANDBOXES = 250 * 10**6, 8    # one Daytona sandbox per this many source bytes, at most 8
# This host has 2 cores and is shared: no container may take more than one of them, and it yields to other services.
CPU_LIMIT = ("--cpus", "1", "--cpu-shares", "256")
TMPFS_BYTES = 7 * 1024**3         # the build container's /Volumes/Share (RAM-backed): sources and parser work
WORK_FACTOR, WORK_FLOOR, build_need = daytona_reparse.WORK_FACTOR, daytona_reparse.WORK_FLOOR, daytona_reparse.build_need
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
        cmd = DOCKER + ["run", "-d", "--rm", "--init", *CPU_LIMIT, "--name", name, "--tmpfs", f"/Volumes/Share:rw,exec,size={tmpfs},mode=1777", *extra]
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


def host_capacity(path=None):
    """The largest single source this host can fetch and build now, with what is built from it. Sources that a dead
    run left do not count against it: they are removed before the batch starts."""
    free = mini_consume.disk_budget(os.path.join(path or RUNS, "x")) + sum(n for _, n in hl_disk.dead_sources())
    return max(0, min(hl_disk.sources_for(free), build_max()))


def build_max():
    """The largest source the build container takes. Over it, room on this disk would not help."""
    return int((TMPFS_BYTES - WORK_FLOOR) / WORK_FACTOR)


def room(batch):
    """(jobs whose sources and builds fit on this disk now, the rest). Evicts and waits before it gives up on all of them:
    an empty first list means that not even the smallest page fits."""
    small = min(batch, key=lambda j: j.get("total") or hl_disk.UNKNOWN_BYTES)
    try: hl_disk.require(RUNS, hl_disk.need_of([small]), f"the smallest of {len(batch)} pages")
    except hl_disk.NoRoom as e:
        print(f"DISK: {e}", file=sys.stderr, flush=True)
        return [], batch
    return hl_disk.fit(batch, hl_disk.make_room(RUNS, hl_disk.need_of(batch)))


def pick(a, only, holds, names):
    """(the detector's and the discovery bridge's pages for this run, the pages left out because this disk has no room)."""
    capacity, short = host_capacity(), []
    batch = consume.select(a.limit, only, holds, names, time.time(), capacity, short)
    try:
        batch += discovery_jobs(batch, a.limit, only, holds, names, capacity, short)
    except Exception as e:       # the detector's batch still runs; no candidate is taken
        print(f"DISCOVERY CANDIDATES SKIPPED: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return batch, [j for j in short if capacity < j["total"] <= build_max()]


def pick_with_room(a, only, holds, names):
    """pick(); when only pages without room are left, clear and wait for the smallest of them first."""
    batch, short = pick(a, only, holds, names)
    if batch or not short: return batch, short
    try: hl_disk.require(RUNS, hl_disk.need_of([min(short, key=lambda j: j["total"])]), f"the smallest of {len(short)} pages")
    except hl_disk.NoRoom as e:
        print(f"DISK: {e}", file=sys.stderr, flush=True)
        return batch, short
    return pick(a, only, holds, names)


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


def pick_lane(asked, sizes):
    """(lane, sandboxes) for {ccn: source bytes}. Every batch builds on Daytona unless --lane oracle asked
    otherwise: fit_build() already left out any source too big to build, and daytona_reparse gives a large
    one a larger disk. Small batches open one sandbox."""
    if asked == "oracle": return "oracle", 0
    return "daytona", max(1, min(MAX_SANDBOXES, len(sizes), math.ceil(sum(sizes.values()) / SHARD_BYTES)))


def out_of_room(line):
    """The sandbox was too small for this build (killed, aborted, or refused for memory or disk): not the file's fault."""
    return str(line.get("defer", "")).startswith("host resources") or bool(re.match(r"build rc=(-\d+|134|137|143)\b", str(line.get("skip", ""))))


class NoBuild(SystemExit):
    """No sandbox gave any result: about Daytona, not about these files."""


def build_on_daytona(run, out, aliases):
    """Build run/src in sandboxes; what has no result is tried once more, in new sandboxes (with more memory
    when the first ran out). -> [reparse line]. A source that fails twice is deferred, and a batch with no
    result at all stops the run before anything is staged. Never builds here."""
    with open(os.path.join(run, "jobs.fetched.json")) as f: todo = json.load(f)
    src, lines, answered, unfetched = os.path.join(run, "src"), {}, False, {}
    for attempt in (1, 2):
        work = os.path.join(run, "daytona", str(attempt)); os.makedirs(work)
        with open(os.path.join(work, "jobs.json"), "w") as f: json.dump(todo, f)
        n = pick_lane("daytona", {j["ccn"]: os.path.getsize(os.path.join(src, j["ccn"])) for j in todo})[1]
        starved = any(out_of_room(r) for r in lines.values())
        rc = subprocess.run(["nice", "-n", "10", sys.executable, os.path.join(HERE, "daytona_reparse.py"), work, "--sandboxes", str(n),
                             "--src-dir", src, "--aliases", aliases, "--no-validate", *(["--mem", "8"] if starved else [])]).returncode
        for d in sorted(os.listdir(work)):
            path = os.path.join(work, d, "reparse.jsonl")
            if os.path.exists(os.path.join(work, d, "no-room")):       # built, but this disk could not take the result
                with open(os.path.join(work, d, "no-room")) as f: why = f.read()
                with open(os.path.join(work, d, "jobs.json")) as f: unfetched.update((j["ccn"], why) for j in json.load(f))
            if not os.path.exists(path): continue
            answered = True
            with open(path) as f: lines.update((r["ccn"], r) for r in map(json.loads, f))
            sh(["cp", "-alf", os.path.join(work, d, "out") + "/.", out])       # links: a second copy would take the disk twice. -f: a retry replaces
            if os.path.isdir(os.path.join(work, d, "pages")): sh(["cp", "-alf", os.path.join(work, d, "pages"), run])
        todo = [j for j in todo if j["ccn"] not in unfetched and (j["ccn"] not in lines or out_of_room(lines[j["ccn"]]))]
        if not todo: break
        print(f"Daytona attempt {attempt} (rc {rc}): no result for {len(todo)} source(s): {[j['ccn'] for j in todo]}", file=sys.stderr, flush=True)
    for c, why in unfetched.items(): lines[c] = {"ccn": c, "defer": why}        # a second build would find no more room
    if not answered and unfetched: raise hl_disk.NoRoom(next(iter(unfetched.values())))
    if not answered:
        sh(["rm", "-rf", src])
        raise NoBuild(f"Daytona failed twice; nothing built, staged or published, and nothing was built here. The next batch tries again. Logs: {run}/daytona")
    for j in todo: lines[j["ccn"]] = {"ccn": j["ccn"], "defer": "no Daytona build after two attempts"}
    return list(lines.values())


def reparse(run, lane, aliases):
    """Fetched sources in run/src -> run/prebuilt + run/reparse.jsonl."""
    out = os.path.join(run, "prebuilt")
    os.makedirs(out, exist_ok=True)
    if lane == "daytona":
        lines = build_on_daytona(run, out, aliases)
        with open(os.path.join(run, "reparse.jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in lines)
        return
    box = Box("hl-build-" + os.path.basename(run))
    try:
        box.put(HERE, "/Volumes/Share/app", ["reparse.py", "mini_consume.py", "normhash.py", "source_check.py", "reviewed_dates.json"])
        box.put(LIB, "/Volumes/Share/app", ["hl-ingest"])
        box.put(os.path.dirname(aliases), "/Volumes/Share/app", [os.path.basename(aliases)])
        box.put(run, "/Volumes/Share/run", ["src"])
        sh(["cp", os.path.join(run, "jobs.fetched.json"), os.path.join(run, "jobs.build.json")])
        with open(os.path.join(run, "jobs.build.json"), "rb") as f:
            sh(DOCKER + ["exec", "-i", box.name, "sh", "-c", "cat > /Volumes/Share/run/jobs.json"], stdin=f)
        box.exec(["python3", "/Volumes/Share/app/reparse.py", "/Volumes/Share/run", "--jobs", "2", "--no-validate"])
        box.get("/Volumes/Share/run", run, ["reparse.jsonl"])
        said = box.exec(["sh", "-c", "echo out-bytes=$(du -sb /Volumes/Share/run/out | cut -f1)"], capture_output=True, text=True).stdout
        hl_disk.require(out, hl_disk.told(said, "out-bytes"), "the built pages")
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


def publisher(lane, batch):
    """Where a batch is validated and its pages built. A restore needs guard exemptions set beside the upload: container."""
    return publish if lane == "oracle" or any(j.get("why") == "restore" for j in batch) else daytona_publish.publish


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


def recover(bundle, lane="daytona"):
    """Finish the last live run if it was interrupted after its upload began."""
    last = consume.load("cloud_inflight.json", None)
    if not last: return
    run = last["run"]
    if not finished(run) and pending_in_r2(run):
        print(f"resuming interrupted publish: {run}", flush=True)
        for name in ("report.json",):
            if os.path.exists(os.path.join(run, name)): os.remove(os.path.join(run, name))
        publisher(lane, last["batch"])(run, bundle, "--resume")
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


def discovery_jobs(batch, limit, only, holds, names, capacity=0, short=None):
    """The discovery bridge's candidates, in the capacity the detector's lists left."""
    have = {j["ccn"] for j in batch}
    candidates = [e for e in consume.load("candidates.json", []) if e["ccn"] not in have]
    if not candidates or len(batch) >= limit: return []
    jobs, left = consume.discovery_batch(candidates, only, holds, names, site_registry(), denied_pairs(), consume.load("skips.json", {}),
                                         S, limit - len(batch), consume.MAX_BATCH_BYTES - sum(j.get("total") or 0 for j in batch), time.time(),
                                         0 if batch else capacity, short, capacity)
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


def live_urls(batch):
    """{ccn: source_url} the live pages show now, for the pages that could be read."""
    def one(j):
        req = urllib.request.Request(f"https://hospitalledger.com/api/prices/{j['ccn']}?cb={time.time_ns()}", headers={"User-Agent": "hl-consume/1"})
        for i in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as r: head = r.read(4096)     # the header fields precede `items`
                m = re.search(rb'"source_url"\s*:\s*("(?:[^"\\]|\\.)*")', head)
                return j["ccn"], json.loads(m.group(1)) if m else None
            except (OSError, ValueError):
                time.sleep(2 * (i + 1))
        return j["ccn"], None
    with ThreadPoolExecutor(8) as ex: return {c: u for c, u in ex.map(one, batch) if u}


def not_moved(batch, shown):
    """(jobs, {ccn: why left out}): a page another run has since moved to a different file is not put back.
    A page whose link could not be read is left out as well."""
    keep, left = [], {}
    for j in batch:
        url = shown.get(j["ccn"])
        if url is None: left[j["ccn"]] = "live link unreadable"
        elif url != j["url"]: left[j["ccn"]] = "moved: " + url
        else: keep.append(j)
    return keep, left


def build_batch(run, batch, asked, aliases, build_id, source, on_nobuild=lambda ok: None):
    """Fetch and build `batch` into run/{jobs.json,reparse.jsonl,prebuilt} and copy that to R2 staging. Reads and
    writes nothing live. -> timing"""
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
    lane, n = pick_lane(asked, {c: sizes[c] for c in keep})
    timing = {"fetch_s": fetched["fetch_s"], "bytes": fetched["bytes"], "lane": lane, "sandboxes": n, "state_from": source}
    t, cpu = time.time(), child_cpu()
    if ok:
        try:
            reparse(run, lane, aliases)
        except NoBuild:
            on_nobuild(ok)
            raise
    else:
        os.makedirs(os.path.join(run, "prebuilt"), exist_ok=True); open(os.path.join(run, "reparse.jsonl"), "w").close()
    timing["build_s"] = round(time.time() - t, 1)
    if lane == "daytona": timing["host_cpu_s"] = round(child_cpu() - cpu, 1)      # what the build still cost this host
    lines = {}
    with open(os.path.join(run, "reparse.jsonl")) as f:
        for r in map(json.loads, f): lines[r["ccn"]] = r
    for c, why in fetched["failed"].items(): lines[c] = {"ccn": c, "skip": why}
    for c, why in deferred.items(): lines[c] = {"ccn": c, "defer": why}
    other = sorted({r["build_id"] for r in lines.values() if r.get("build_id") not in (None, build_id)})
    if other: raise SystemExit(f"a lane built with parser {other}, not {build_id}; nothing staged or published")
    with open(os.path.join(run, "reparse.jsonl"), "w") as f: f.writelines(json.dumps(r) + "\n" for r in lines.values())
    sh(["rm", "-rf", os.path.join(run, "src"), os.path.join(run, "daytona"),
        *([os.path.join(run, "pages")] if publisher(lane, batch) is publish else [])])          # the container builds its own
    t = time.time(); stage(run, f"_pipeline/staging/{os.path.basename(run)}"); timing["stage_s"] = round(time.time() - t, 1)
    return timing


def new_run():
    while True:                                          # two preparations may start in the same second
        run = os.path.join(RUNS, f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}")
        try: os.makedirs(run)
        except FileExistsError: time.sleep(1); continue
        hl_disk.own(run)                                 # while this process lives, nobody clears the folder
        os.makedirs(os.path.join(run, "src"))
        return run


STALE, MAX_AGE_S = 3, 48 * 3600         # exit code of a refused build; a source may have changed after two days
NO_ROOM = 4                             # exit code of a --reparse batch that the disk limit put off (hl_disk.py): no page is to blame


def note(path, text):
    """Written whole or not at all: reparse_all.py reads it after a kill."""
    with open(path + ".tmp", "w") as f: f.write(text)
    os.replace(path + ".tmp", path)


class StaleBuild(Exception):
    """This build may not be published: build it again."""


def build_code():
    """One hash over the code that builds pages, and the reviewed dates: a build made before a fix is not published after it."""
    h = hashlib.sha256()
    for path in [daytona_reparse.script(n) for n in daytona_reparse.SLIM] + \
                [os.path.join(HERE, n) for n in ("reparse.py", "normhash.py", "preslim.py", "mini_consume.py", "daytona_reparse.py", "source_check.py", "reviewed_dates.json")]:
        with open(path, "rb") as f: h.update(hashlib.sha256(f.read()).digest())
    return h.hexdigest()


def made_with(build_id, alias_bytes):
    return {"build_id": build_id, "aliases_sha256": hashlib.sha256(alias_bytes).hexdigest(), "code": build_code()}


def take_prepared(run, wanted, alias_bytes, build_id):
    """(batch, timing) of a run made by --prepare, cut down to the pages in `wanted` (chosen again just now, so
    a hold, a denied pair or a takedown since the build counts). StaleBuild for a run that was published
    before, is old, or was built with other inputs or code."""
    if os.path.exists(os.path.join(run, "report.json")): raise StaleBuild("this run has a result already")
    try:
        with open(os.path.join(run, "prepared.json")) as f: p = json.load(f)
        p["batch"], p["timing"]["lane"], p["at"] + 0, p["made_with"]
    except (OSError, ValueError, KeyError, TypeError) as e: raise StaleBuild(f"prepared.json cannot be used ({type(e).__name__})")
    if p["made_with"] != made_with(build_id, alias_bytes): raise StaleBuild("built with another parser, alias file or page code")
    if time.time() - p["at"] > MAX_AGE_S: raise StaleBuild("built more than two days ago")
    now = {j["ccn"]: j for j in wanted}
    batch = [{**now[j["ccn"]], "name": j["name"]} for j in p["batch"] if j["ccn"] in now and now[j["ccn"]]["url"] == j["url"]]
    with open(os.path.join(run, "jobs.json"), "w") as f: json.dump(batch, f)
    return batch, p["timing"]


def child_cpu():
    u = resource.getrusage(resource.RUSAGE_CHILDREN)
    return u.ru_utime + u.ru_stime


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--ccns")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--lane", default="auto", choices=["auto", "oracle", "daytona"])
    ap.add_argument("--restore", metavar="SOURCED_JSON",
                    help="republish unpublished CCNs from verified replacement URLs (consume.restore_batch); at most 10 a run")
    ap.add_argument("--reparse", metavar="JOBS_JSON", help="re-run these live pages from their own source files (reparse_all.py)")
    ap.add_argument("--prepare", action="store_true", help="with --reparse: fetch and build only, and leave the run for --prepared. "
                    "Takes no lock and touches nothing live, so it can go on while another batch publishes")
    ap.add_argument("--prepared", metavar="RUN_DIR", help="with --reparse: publish a run made by --prepare")
    a = ap.parse_args()
    if (a.prepare or a.prepared) and not a.reparse: raise SystemExit("--prepare and --prepared go with --reparse")
    if a.prepare and (a.live or a.prepared): raise SystemExit("--prepare only builds: not with --live or --prepared")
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
    ours = subprocess.run([os.path.join(LIB, "hl-ingest"), "--version"], capture_output=True, text=True, check=True).stdout.split()[-1]
    if ours != build_id:
        raise SystemExit(f"parser build {ours} differs from the state bundle's {build_id}; run build_ingest.sh (failing closed)")
    if a.live: recover(bundle, a.lane)
    holds = {l.split()[0] for l in text.splitlines() if l.strip() and not l.startswith("#")}
    if not holds: raise SystemExit("empty holds file; failing closed")
    req = urllib.request.Request("https://hospitalledger.com/data/prices/index.json", headers={"User-Agent": "hl-consume/1"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        names = {h["ccn"]: h.get("name") or h["ccn"] for h in json.load(resp)["hospitals"]}
    only = set(a.ccns.split(",")) if a.ccns else None
    short = []                                               # pages left out because this disk has no room

    def waits_for_room(pages):
        """For hl-monitor. Only a run that looked at every page may say that none waits; reparse_all.py keeps its own note."""
        if a.live and not a.reparse and (pages or not (only or a.restore)): hl_disk.waiting(S, "", pages)
    if a.reparse:
        batch, left = reparse_jobs(a.reparse, holds, names, denied_pairs())
        batch, moved = not_moved(batch, live_urls(batch))
        left.update(moved)
        for c, why in sorted(left.items()): print(f"reparse: {c} left out: {why}", flush=True)
        with open(a.reparse + ".left", "w") as f: json.dump(left, f)
    elif a.restore:
        batch, left = consume.restore_batch(a.restore, only, holds, names, site_registry(), denied_pairs(), a.limit, host_capacity())
        for c, why in sorted(left.items()): print(f"restore: {c} left out: {why}", flush=True)
    else:
        batch, short = pick_with_room(a, only, holds, names)
    batch = consume.floor_replaced(batch, consume.load("state.json", {"urls": {}})["urls"])
    if not batch:
        waits_for_room(short)
        print("nothing to consume" + (f"; {len(short)} page(s) wait for room on this disk" if short else "")); return 0
    if raised:
        if [j["ccn"] for j in batch] != [a.ccns]: raise SystemExit(f"size hold not lifted: the batch is not just {a.ccns}")
        os.environ["HL_MAX_RAW_CANONICAL"] = raised
    t0 = time.time()
    if a.prepared:
        run = os.path.abspath(a.prepared)
        try: batch, timing = take_prepared(run, batch, alias_bytes, build_id)
        except StaleBuild as e:
            print(f"{run}: {e}; prepare it again", file=sys.stderr, flush=True); return STALE
        if not batch:
            print("nothing to consume"); return 0
        lane = timing["lane"]
        note(a.reparse + ".run", run)
    else:
        asked = len(batch)
        batch, wait = room(batch)
        if a.reparse and len(batch) < asked: batch = []          # its driver sizes the batch: all of it or none
        short += wait
        if wait:
            print(f"DISK: {len(wait)} page(s) wait for room on this disk: {[j['ccn'] for j in wait]}", file=sys.stderr, flush=True)
        if not batch:
            waits_for_room(short)
            return NO_ROOM if a.reparse else 0
        run = new_run()
        try: hl_disk.claim(run, hl_disk.need_of(batch), f"a batch of {len(batch)} page(s)")
        except hl_disk.NoRoom as e:                              # another run took the room in this moment
            print(f"DISK: {e}", file=sys.stderr, flush=True)
            waits_for_room(batch)
            shutil.rmtree(run, ignore_errors=True); return NO_ROOM if a.reparse else 0
        with open(os.path.join(run, "jobs.json"), "w") as f: json.dump(batch, f)
        started = a.reparse and a.reparse + (".preparing" if a.prepare else ".run")
        if started: note(started, run)
        made = made_with(build_id, alias_bytes)                  # read before the build: a deploy during it counts
        aliases = os.path.join(run, "header_aliases.json")       # this run's own copy: another run may be building
        with open(aliases, "wb") as f: f.write(alias_bytes)

        def nobuild(ok):
            # Without the .run file reparse_all.py backs off and counts no try against these pages. A page
            # that failed alone does count: it may be the cause, and must not be picked first for ever.
            if a.prepare and len(ok) > 1: open(a.reparse + ".nobuild", "w").close()     # .preparing still names the folder to remove
            elif started and len(ok) > 1: os.remove(started)
        try: timing = build_batch(run, batch, a.lane, aliases, build_id, source, nobuild)
        except hl_disk.NoRoom as e:                              # nothing built could be stored here: no page is to blame
            print(f"DISK: {e}", file=sys.stderr, flush=True)
            waits_for_room(batch)
            if started and os.path.exists(started): os.remove(started)
            shutil.rmtree(run, ignore_errors=True); return NO_ROOM if a.reparse else 0
        finally: hl_disk.release(run)
        with open(os.path.join(run, "reparse.jsonl")) as f:
            short += [{"ccn": r["ccn"]} for r in map(json.loads, f) if hl_disk.about_room(r.get("defer"))]
        waits_for_room(short)
        lane = timing["lane"]
        timing["prepare_s"] = round(time.time() - t0, 1)
        if a.prepare:
            note(os.path.join(run, "prepared.json"), json.dumps({"batch": batch, "timing": timing, "at": time.time(), "made_with": made}))
            print(f"prepared {run}: {len(batch)} page(s), {timing['prepare_s']}s", flush=True)
            return 0
    if a.live: consume.save("cloud_inflight.json", {"run": run, "batch": batch})
    t = time.time()
    try: rc = publisher(lane, batch)(run, bundle, "--live" if a.live else "")
    except hl_disk.NoRoom as e:      # before the first upload (daytona_publish): the re-run keeps its build, any other goes
        print(f"DISK: {e}", file=sys.stderr, flush=True)
        waits_for_room(batch)
        if a.reparse: os.remove(a.reparse + ".run"); return NO_ROOM
        shutil.rmtree(run, ignore_errors=True)               # hl-runs-prune.py skips a run without a report: it would stay for good
        if a.live: os.remove(os.path.join(S, "cloud_inflight.json"))
        return 0
    timing["publish_s"] = round(time.time() - t, 1)
    timing["total_s"] = round(time.time() - t0, 1)
    if not os.path.exists(os.path.join(run, "report.json")):
        raise SystemExit(f"no report (rc={rc}); see {run}/publish.log")
    unfinished = a.live and not finished(run)
    rep = settle(run, batch, a.live)
    rep.update(rc=rc, run_dir=run, cloud=timing, at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    if a.live and not unfinished: os.remove(os.path.join(S, "cloud_inflight.json"))
    r2_cloud.put(os.path.join(run, "report.json"), f"_pipeline/staging/{os.path.basename(run)}/report.json")
    with open(os.path.join(S, "consume.jsonl"), "a") as f: f.write(json.dumps(rep) + "\n")
    print(json.dumps(rep, indent=1))
    return rc


if __name__ == "__main__":
    sys.exit(main())
