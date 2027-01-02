#!/usr/bin/env python3
"""daytona_publish — validate and build a batch's pages in a Daytona sandbox; upload them from here, guarded.

  snapshot()  this host reads the live files the checks need (no parsing)
  check()     a sandbox runs publish_stage.py, unchanged, against that snapshot (snapshot_site.py). It never gets the
              publish token and reaches no live system: what it would upload comes back as files
  apply()     this host takes the publish lock and uploads those files through r2_cloud.py: the same live-data guard,
              compare-and-swap on index and manifest, price files first, manifest last. Then every key is read back

Nothing is uploaded unless the sandbox finished every step for every page it lists. A failed check uploads nothing.
"""
import hashlib, http.client, json, os, re, shutil, subprocess, sys, tarfile, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import daytona_reparse, hl_disk, mini_consume as mc, r2_cloud

LIB = os.path.expanduser("~/.local/lib/hl-cloud")
META = ("prices/index.json", "meta/summary.json", "meta/hospitals.json", "meta/manifest.json")
PRICE = re.compile(r"prices/([0-9]{6}|[0-9]{5}[A-Z])\.json")
SIDE = re.compile(r"_pipeline/(staging|cloud)/[A-Za-z0-9._/-]+")
APP = ("publish_stage.py", "mini_consume.py", "r2_cloud.py", "restore_preflight.py", "reparse_gate.py", "snapshot_site.py")
CHECK_S = 3 * 3600
# 2027-01-01: three batches ran out of 4 GiB in the loss check, one of them at a canonical of 766 MB. Such a batch starts with more.
MORE_MEM, LARGE_RAW = 8, mc.STREAM_ABOVE
STAGE = r"""set -e
H=/data/home; mkdir -p $H /data/run /data/app /dev/shm/vol; ln -sfn /data /dev/shm/vol/Share; ln -sfn /dev/shm/vol /Volumes
tar xf /tmp/in.tar -C /data && rm /tmp/in.tar; tar xzf /data/bundle.tgz -C $H
mkdir -p $H/.local/bin $H/hl-fleet/results $H/tools/hl-r2 $H/hl-publish-tree/data/parsed $H/hl-publish-tree/public/data/prices /data/run/src /data/run/out
cp /data/app/hl-ingest $H/.local/bin/hl-ingest; cp /data/app/r2_cloud.py $H/tools/hl-r2/r2_put.py
: > $H/hl-publish-tree/data/_payer_raw.jsonl; : > $H/hl-publish-tree/data/_compliance_per_hospital.jsonl; : > $H/hospital-ledger.env
# pages built beside the parser (preslim.py); publish_mini.py takes one only when its sidecar names the canonical's sha256
if [ -d /data/pages ]; then
  python3 - <<'PY'
import glob, hashlib, json, os
for side in glob.glob("/data/pages/*.slimsrc.json"):
    ccn = os.path.basename(side)[:-len(".slimsrc.json")]
    try: same = json.load(open(side))["canonical_sha256"] == hashlib.sha256(open(f"/data/run/prebuilt/{ccn}.json.gz", "rb").read()).hexdigest()
    except (OSError, ValueError, KeyError): same = False
    if not same:
        for p in (side, f"/data/pages/{ccn}.json.gz"):
            if os.path.exists(p): os.remove(p)
for p in glob.glob("/data/pages/*.json.gz"):
    if not os.path.exists(p[:-len(".json.gz")] + ".slimsrc.json"): os.remove(p)
PY
  mv /data/pages/*.slimsrc.json $H/hl-publish-tree/data/parsed/ 2>/dev/null || true
  gunzip -f /data/pages/*.json.gz 2>/dev/null || true; mv /data/pages/*.json $H/hl-publish-tree/public/data/prices/ 2>/dev/null || true
fi
cp /data/snap/idx $H/hl-publish-tree/public/data/prices/index.json; cp /data/snap/summary $H/hl-publish-tree/public/data/summary.json; cp /data/snap/hospitals $H/hl-publish-tree/public/data/hospitals.json
[ "$MODE" != --resume ] || cp /data/run/prebuilt/* /data/run/out/
python3 /data/app/snapshot_site.py /data/snap /data/overlay 8099 & S=$!
trap 'kill $S' EXIT
for i in 1 2 3 4 5 6 7 8 9 10; do python3 -c 'import socket; socket.create_connection(("127.0.0.1", 8099), 1)' 2>/dev/null && break; sleep 0.5; done
set +e
HOME=$H HL_PUBLISH_URL=http://127.0.0.1:8099 HL_SITE_URL=http://127.0.0.1:8099 HL_PUBLISH_TOKEN=none python3 /Volumes/Share/app/publish_stage.py /Volumes/Share/run $MODE > /data/publish.log 2>&1
echo $? > /data/rc
awk '$1 == "oom_kill" {print $2}' /sys/fs/cgroup/memory.events > /data/oom 2>/dev/null || true
cd /data && mkdir -p overlay && ls run | grep -E '^(report.json|publisher-.*\.log)$' | sed 's,^,run/,' > /tmp/names
tar cf - rc oom publish.log overlay -T /tmp/names | gzip -1 > /tmp/out.tgz
"""


def sha(path):
    return mc.sha(path)


def snapshot(dest, ccns):
    """Copies of the live objects the checks read, with their etags. -> {key: null | entry}"""
    os.makedirs(dest)
    sys.path[:0] = [d for d in (HERE, os.path.join(HERE, "..", "..", "scripts")) if os.path.exists(os.path.join(d, "hl_r2_guard.py"))]
    import hl_r2_guard
    names = {"prices/index.json": "idx", "meta/summary.json": "summary", "meta/hospitals.json": "hospitals", "meta/manifest.json": "manifest"}

    end = time.monotonic() + hl_disk.WAIT_S                 # one wait for all files, not one for each

    def read(key, head=False):
        body, etag = (r2_cloud.guard_head if head else r2_cloud.guard_fetch)(key)
        if body is None: return key, None
        name = names.get(key) or key.replace("/", "_")
        path = os.path.join(dest, name)
        # eight at a time: each claims its bytes. The header fields of the denied pages (4 KB each) only look
        (hl_disk.require if head else hl_disk.claim)(path, len(body), f"the live copy of {key}", max(0, end - time.monotonic()))
        try:
            with open(path, "wb") as f: f.write(body)
        finally:
            if not head: hl_disk.release(path)
        return key, {"etag": etag, "size": len(body), "file": name, "head": head, "sha256": hashlib.sha256(body).hexdigest()}

    with ThreadPoolExecutor(8) as ex:
        known = dict(ex.map(read, META))
        if None in known.values(): raise RuntimeError("a live index or meta file is missing; nothing checked")
        with open(os.path.join(dest, "idx")) as f: listed = {h["ccn"] for h in json.load(f)["hospitals"] if (h.get("n") or 0) > 0}
        known.update(ex.map(read, [f"prices/{c}.json" for c in ccns]))
        # the guard also judges every listed page of a hospital on the deny list, from its header fields
        denied = sorted(c for c in hl_r2_guard.load_denylist() if c in listed and c not in set(ccns))
        known.update(ex.map(lambda c: read(f"prices/{c}.json", True), denied))
    with open(os.path.join(dest, "index.json"), "w") as f: json.dump(known, f)
    return known


def largest_raw(run):
    """Unpacked bytes of the largest canonical, from the gzip trailers (a size over 4 GiB reads too small: then the
    second attempt helps, as before)."""
    top, out = 0, os.path.join(run, "prebuilt")
    for n in os.listdir(out) if os.path.isdir(out) else ():
        if n.endswith(".json.gz") and os.path.getsize(os.path.join(out, n)) >= 18:
            with open(os.path.join(out, n), "rb") as f: f.seek(-4, 2); top = max(top, int.from_bytes(f.read(4), "little"))
    return top


def check(run, bundle, mode, work, mem=daytona_reparse.MEM):
    """Run publish_stage.py on a sandbox. Leaves work/{rc,publish.log,overlay/,run/report.json}. Raises when it did not finish."""
    env = dict(os.environ, DT_STATE_DIR=os.path.join(work, "dt"))
    env.pop("HL_PUBLISH_TOKEN", None)                    # nothing started here for the sandbox can pass it on
    t, tar = {"mem": mem}, os.path.join(work, "in.tar")

    def dt(*a):
        r = subprocess.run([daytona_reparse.DT, *a], env=env, capture_output=True, text=True, timeout=CHECK_S + 100)
        with open(os.path.join(work, "dt.log"), "a") as log: log.write(f"$ {a[:2]}\n{r.stdout[-8000:]}{r.stderr[-4000:]}\n")
        if r.returncode: raise RuntimeError(f"dt {a[0]} rc={r.returncode}: {(r.stderr or r.stdout)[-300:]}")
        return r.stdout

    prebuilt = os.path.join(run, "prebuilt")
    size = sum(os.path.getsize(os.path.join(d, n)) for top in (prebuilt, os.path.join(run, "pages"), os.path.join(work, "snap")) for d, _, ns in os.walk(top) for n in ns)
    hl_disk.claim(work, size, "the packed copy for the check sandbox")
    with tarfile.open(tar, "w") as tf:      # pages and canonicals are gzipped already: packing them again took minutes here
        for n in APP: tf.add(os.path.join(HERE, n), "app/" + n)
        tf.add(os.path.join(LIB, "hl-ingest.x86_64"), "app/hl-ingest")
        tf.add(bundle, "bundle.tgz"); tf.add(os.path.join(work, "snap"), "snap")
        for n in ("prebuilt", "reparse.jsonl", "jobs.json", *(["pending.json"] if mode == "--resume" else [])):
            tf.add(os.path.join(run, n), "run/" + n)
        if os.path.isdir(os.path.join(run, "pages")): tf.add(os.path.join(run, "pages"), "pages")
    t0 = time.time()
    shape = daytona_reparse.shape(4 * size, mem)         # canonical copies, pages, out dirs and the reply
    if mem > daytona_reparse.MEM and largest_raw(run) > LARGE_RAW:       # not a retry: say what needs it
        shape[shape.index("--reason") + 1] = f"build: pages and loss check of a canonical of {largest_raw(run)} bytes"
    try:
        dt("create", "--lane", "hl-publish-check", "--image", "python:3.13-slim-bookworm", "--wait", str(daytona_reparse.QUOTA_WAIT),
           *shape)
        stage = os.path.join(work, "stage.sh")
        with open(stage, "w") as f: f.write(STAGE)
        dt("put", tar, "/tmp/in.tar"); os.remove(tar); hl_disk.release(work)    # half a gigabyte, for the minutes the checks take
        dt("put", stage, "/tmp/stage.sh")
        t["setup_s"] = round(time.time() - t0, 1); t1 = time.time()
        dt("exec", f"MODE='{mode}' HL_RUN_ID='{os.path.basename(run)}' HL_MAX_RAW_CANONICAL='{os.environ.get('HL_MAX_RAW_CANONICAL', '')}' bash /tmp/stage.sh",
           "--timeout", str(CHECK_S))
        t["check_s"] = round(time.time() - t1, 1)
        said = dt("exec", "echo back-bytes=$(( $(stat -c %s /tmp/out.tgz) + $(du -sb /data/overlay | cut -f1) ))")
        hl_disk.claim(work, hl_disk.told(said, "back-bytes"), "the checked pages")
        dt("get", "/tmp/out.tgz", os.path.join(work, "out.tgz"))
        with tarfile.open(os.path.join(work, "out.tgz")) as tf: tf.extractall(work, filter="data")
    finally:
        for n in ("in.tar", "out.tgz"):
            if os.path.exists(os.path.join(work, n)): os.remove(os.path.join(work, n))
        try: dt("delete")
        except Exception as e: t["delete_error"] = str(e)[:200]
    t["wall_s"] = round(time.time() - t0, 1)
    return t


def plan(work, known, published):
    """(side keys, live keys) the sandbox wrote. Raises unless the live keys are exactly the published pages and the four meta files."""
    root = os.path.join(work, "overlay")
    keys = sorted(os.path.relpath(os.path.join(d, n), root) for d, _, ns in os.walk(root) for n in ns)
    side = [k for k in keys if SIDE.fullmatch(k) and ".." not in k]
    live = [k for k in keys if k not in side]
    want = {f"prices/{c}.json" for c in published} | set(META)
    if set(live) != want or any(not (k in META or PRICE.fullmatch(k)) for k in live):
        raise RuntimeError(f"the sandbox's files do not match its report: {sorted(set(live) ^ want)[:5]}")
    # a rollback copy is the live page as it was read here
    for k in side:
        m = re.fullmatch(r"_pipeline/cloud/reparse/rollback/.*/(\w{6})\.json", k)
        if m and (known.get(f"prices/{m.group(1)}.json") or {}).get("sha256") != sha(os.path.join(root, k)):
            raise RuntimeError(f"rollback copy differs from the live page: {k}")
    return side, live


def apply(run, work, known, rep, log, mode="--live"):
    """Upload the checked files. Returns the final report."""
    root, owner = os.path.join(work, "overlay"), "hl-cloud-" + os.path.basename(run)
    side, live = plan(work, known, rep["published"])
    path = lambda k: os.path.join(root, k)
    failed = lambda why: {**rep, "published": [], "status": "LIVE PUBLISH FAILED " + why}
    timing = rep.setdefault("timing", {})
    if not r2_cloud.lock("acquire", owner, 7200): return failed("publish lock held elsewhere; nothing uploaded")
    try:
        # a takedown or another publisher may have run since the snapshot. Nothing is recorded or uploaded then: a new
        # run starts over, and an interrupted one stays interrupted (its next resume takes a new snapshot)
        if any(r2_cloud.etag(k) != known[k]["etag"] for k in ("prices/index.json", "meta/manifest.json")):
            return {**rep, "published": [], "status": ("resume blocked: " if mode == "--resume" else "") + "live changed under us; rerun"}
        # rollback copies and the pending record are in R2 before the first live key
        for k in side:
            if not r2_cloud.put(path(k), k): return failed(f"could not save {k}; nothing uploaded")
        cas = os.path.join(work, "cas.json")
        with open(cas, "w") as f: json.dump({k: known[k]["etag"] for k in ("prices/index.json", "meta/manifest.json")}, f)
        env = dict(os.environ, HL_LOCK_OWNER=owner, HL_CAS_FILE=cas,
                   HL_R2_BASE=",".join(f"{k}={known[k]['sha256']}" for k in META if k != "meta/manifest.json"))
        for k in [k for k in env if k.startswith("HL_R2_ALLOW_")]: del env[k]
        t = time.time()
        r = subprocess.run([sys.executable, os.path.join(HERE, "r2_cloud.py"), *[a for k in live for a in (path(k), k)]],
                           env=env, stdout=log, stderr=subprocess.STDOUT, timeout=3600)
        timing["publish_s"] = round(time.time() - t, 1)
        if r.returncode: return failed(f"rc={r.returncode}; see publish.log")
        t, want = time.time(), {k: sha(path(k)) for k in live}
        with ThreadPoolExecutor(8) as ex: got = dict(zip(live, ex.map(r2_cloud.get_sha256, live)))
        bad = [k for k in live if got[k] != want[k]]
        if bad: return failed(f"byte-verify mismatch: {bad[:5]}")

        def served(k):                                   # what a visitor gets is the file just uploaded
            page = {"prices/index.json": "/data/prices/index.json", "meta/manifest.json": "/api/manifest"}
            try: return hashlib.sha256(mc.get(page.get(k) or f"/api/prices/{PRICE.fullmatch(k).group(1)}")).hexdigest() == want[k]
            except (OSError, http.client.HTTPException): return False    # a cut connection too
        todo = [k for k in live if k not in ("meta/summary.json", "meta/hospitals.json")]
        for i in range(30):
            with ThreadPoolExecutor(8) as ex: todo = [k for k, ok in zip(todo, ex.map(served, todo)) if not ok]
            if not todo: break
            time.sleep(20)
        timing["live_verify_s"] = round(time.time() - t, 1)
        if todo: return {**rep, "published": [], "status": f"uploaded but live read-back mismatched: {todo[:10]}"}
        return rep
    finally:
        r2_cloud.lock("release", owner)                  # held until the read-back is done, as in the container


def starved(work, text):
    """The sandbox ran out of memory or disk: its kernel's own count, a killed step, or the error text."""
    def number(name):
        try:
            with open(os.path.join(work, name)) as f: return int(f.read() or 0)
        except (OSError, ValueError): return 0
    return number("oom") > 0 or number("rc") in (137, -9) or bool(re.search(r"rc=(-9|137)\b|MemoryError|No space left", text))


def publish(run, bundle, mode):
    """cloud_consume.publish() without the publish container. Writes run/report.json; returns its exit code."""
    try:
        return _publish(run, bundle, mode)
    finally:                                             # whatever happened, only the logs stay on this disk
        for n in (1, 2): hl_disk.release(os.path.join(run, "publish", str(n)))
        shutil.rmtree(os.path.join(run, "pages"), ignore_errors=True)
        for n in (1, 2):
            for d in ("snap", "overlay", "run"): shutil.rmtree(os.path.join(run, "publish", str(n), d), ignore_errors=True)


def _publish(run, bundle, mode):
    with open(os.path.join(run, "jobs.json")) as f: ccns = [j["ccn"] for j in json.load(f)]
    timing, mem, rep = {}, MORE_MEM if largest_raw(run) > LARGE_RAW else daytona_reparse.MEM, None
    with open(os.path.join(run, "publish.log"), "a") as log:
        for attempt in (1, 2):
            work = os.path.join(run, "publish", str(attempt)); shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
            t = time.time(); known = snapshot(os.path.join(work, "snap"), ccns); timing["snapshot_s"] = round(time.time() - t, 1)
            text, rep = "", None
            try:
                timing["sandbox"] = check(run, bundle, mode, work, mem)
                with open(os.path.join(work, "publish.log")) as f: text = f.read()
                log.write(text); log.flush()
                with open(os.path.join(work, "rc")) as f: rc = int(f.read())
                with open(os.path.join(work, "run", "report.json")) as f: rep = json.load(f)
                why = rep["status"]
            except hl_disk.NoRoom: raise                 # a second sandbox would find no more room here
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
                why = f"{type(e).__name__}: {e}"[:300]; hl_disk.release(work)     # or the second attempt waits for the claim of the first
            short = starved(work, text + why)
            # "LIVE PUBLISH FAILED" in a sandbox is a step that broke there: nothing left it, so trying again is safe
            if rep and not (rc and (short or why.startswith("LIVE PUBLISH FAILED"))): break
            print(f"Daytona check attempt {attempt}: {why}{' (out of memory or disk)' if short else ''}", file=sys.stderr, flush=True)
            if short: mem = MORE_MEM
        if rep is None:
            print("the check did not finish in two sandboxes; nothing uploaded", file=sys.stderr, flush=True)
            return 1                                     # no report.json: the caller stops and the next run tries again
        for n in os.listdir(os.path.join(work, "run")):
            if n.startswith("publisher-"): shutil.copy2(os.path.join(work, "run", n), run)
        if rep.get("published"):
            rep = apply(run, work, known, rep, log, mode)
            rc = 0 if rep["published"] else 1
    rep["check"] = timing
    with open(os.path.join(run, "report.json"), "w") as f: json.dump(rep, f, indent=1)
    return rc
