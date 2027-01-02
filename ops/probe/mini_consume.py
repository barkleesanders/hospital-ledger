#!/usr/bin/env python3
"""mini_consume — reparse detector-flagged CCNs and publish them, fail closed (runs on the Mini).

  mini_consume.py RUN_DIR            fetch, build, validate, publisher dry run
  mini_consume.py RUN_DIR --live     ... then publish, verify live, install into the store
  mini_consume.py RUN_DIR --resume   finish a publish that was interrupted (RUN_DIR/pending.json)

RUN_DIR (on /Volumes/Share) holds jobs.json [{ccn,name,url}] and gets report.json.
New canonicals are built into RUN_DIR/out and published with HL_PUBLISH_STORE=out,
so the canonical store changes only after the live read-back passes. Anything held,
failed or unpublished has its publish-tree state restored. Never deletes R2 objects.
"""
import fcntl, gzip, hashlib, json, os, shutil, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HOME = os.path.expanduser("~")
FLEET = os.path.join(HOME, "hl-fleet")
STORE = os.path.realpath(os.path.join(FLEET, "results"))
TREE = os.path.realpath(os.path.join(HOME, "hl-publish-tree"))
INGEST = os.path.join(HOME, ".local/bin/hl-ingest")
SITE = "https://hospitalledger.com"
UAS = ["Mozilla/5.0 (HL research)",
       "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"]
QUARANTINE = {"150042"}
# There is no per-file source size cap: the fetch and the native parser stream (measured 2026-12-29: a
# 3,442,779,351-byte CSV built at 16 MB parser RSS). What binds is computed where it binds: free disk here,
# the build's work space (cloud_consume.build_need) and the RAW canonical, which is loaded whole below.
# hl-ingest refuses to build with less than 8 GiB free on the internal disk (guard.rs); a fetch leaves more than that.
DISK_RESERVE_BYTES = int(os.environ.get("HL_DISK_RESERVE_BYTES") or 10 * 1024 ** 3)      # as hl_disk.FLOOR
# a stalled transfer is cut; a large one that keeps moving is not (a total time limit is a size limit)
FETCH_LIMITS = ["--speed-limit", "10000", "--speed-time", "300", "-m", "7200"]
FETCH_TIMEOUT = 7260
# json.load holds 5 to 7 bytes of RAM per raw byte (4.3 GB for the 637 MB of 340084). Above STREAM_ABOVE the
# canonical is read item by item instead (canonical_stream.py here, slim_large.py in publish_mini.py).
STREAM_ABOVE = 500_000_000
# Above this: hold. The hourly runs keep 1 GB, so nothing larger than was ever published goes out unasked; a person
# who names one CCN may raise it for that run. Never over 4 GB: publish_mini.py reads the size modulo 4 GiB.
MAX_RAW_CANONICAL = min(int(os.environ.get("HL_MAX_RAW_CANONICAL") or 1_000_000_000), 4_000_000_000)
MIN_ROW_RATIO = 0.7                 # new row count vs the live one; below = hold for review
MIN_PRICED_DROP = 0.2               # allowed drop in the share of rows carrying any price
SUMMARY_DERIVED = {"generated_at", "count_definitions", "standardized_price_index_hospitals",
    "standardized_price_hospitals", "standardized_price_rows", "cpt_indexed_hospitals",
    "cpt_indexed_rows", "zero_price_index_entries", "required_live_price_hospitals",
    "required_live_zero_price_hospitals", "required_live_unindexed_hospitals",
    "price_hospitals_outside_required_live"}


def log(msg): print(f"[consume {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def get(path, tries=3):
    for i in range(tries):
        try:
            q = ("&" if "?" in path else "?") + f"cb={time.time_ns()}"
            req = urllib.request.Request(SITE + path + q, headers={"User-Agent": "hl-consume/1", "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception:
            if i == tries - 1: raise
            time.sleep(5 * (i + 1))


def live_record(ccn):
    """The live price record, or {} when the site serves none (404: never published, or unpublished).
    Any other failure raises: an unreadable site is not an absent record."""
    try:
        return json.loads(get(f"/api/prices/{ccn}"))
    except urllib.error.HTTPError as e:
        if e.code == 404: return {}
        raise


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""): h.update(b)
    return h.hexdigest()


def is_html(path):
    with open(path, "rb") as f: h = f.read(8192).lower()
    return b"<html" in h or b"<!doctype html" in h or b"sgcaptcha" in h


_hosts, _hosts_lock = {}, threading.Lock()


# the three curl methods, in order; fetch.py's Mini leg uses the last two
METHODS = [["-A", UAS[0]], ["-A", UAS[1]],
           ["-A", UAS[1], "--http1.1", "--compressed", "-H", "Accept: text/csv,application/json,*/*",
            "-H", "Accept-Language: en-US,en;q=0.9"]]


def disk_budget(dest):
    """Bytes a download to `dest` may still write: what the floor and the Hospital Ledger limit leave (hl_disk.py)."""
    try: import hl_disk
    except ImportError: return shutil.disk_usage(os.path.dirname(dest)).free - DISK_RESERVE_BYTES    # a sandbox copy without it
    return hl_disk.budget(dest)


def no_room(dest, seen=0):
    """`seen`: bytes the source has at least, so that the next try asks for that much."""
    free = shutil.disk_usage(os.path.dirname(dest)).free
    return {"defer": f"source does not fit: it has over {seen} bytes; {free} bytes free, {DISK_RESERVE_BYTES} must stay free, and Hospital Ledger files have their own limit (hl_disk.py)"}


def drop(path):
    if os.path.exists(path): os.remove(path)


def bounded(cmd, dest, stdout=None):
    """Run a transfer that writes `dest`, stopping it before the disk goes under the reserve. Watching free
    space covers servers that send no length and downloads running side by side.
    -> (return code, or None when stopped for disk; stderr)"""
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdout=stdout or subprocess.DEVNULL, stderr=err)
        end = time.time() + FETCH_TIMEOUT
        try:
            while True:
                try:
                    p.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if disk_budget(dest) <= 0: return None, ""
                    if time.time() > end: raise
        finally:
            if p.poll() is None:
                p.kill(); p.wait()
        err.seek(0)
        return p.returncode, err.read().decode(errors="replace")


def fetch(job, run):
    """Three methods; a failure is a recorded skip, never a statement about the hospital."""
    ccn, url = job["ccn"], job["url"]
    dest = os.path.join(run, "src", ccn)
    with _hosts_lock:
        sem = _hosts.setdefault(urllib.parse.urlparse(url).hostname, threading.Semaphore(2))
    errors, t0 = [], time.time()
    with sem:
        for extra in METHODS:
            budget = disk_budget(dest)
            if budget <= 0: return no_room(dest)         # curl reads --max-filesize 0 as "no limit"
            drop(dest)
            rc, err = bounded(["curl", "-sS", "-L", "--fail", *FETCH_LIMITS, "--max-filesize", str(budget),
                               "-o", dest, *extra, url], dest)
            # 63 = the declared or received length passes the budget; 23 = the disk would not take the bytes
            if rc in (None, 23, 63):
                seen = budget if rc == 63 else os.path.getsize(dest) if os.path.exists(dest) else 0
                drop(dest); return no_room(dest, seen)
            if rc == 0 and os.path.exists(dest) and os.path.getsize(dest) > 0 and not is_html(dest):
                return {"bytes": os.path.getsize(dest), "fetch_s": round(time.time() - t0, 1)}
            drop(dest)                                   # a partial file is never left to be built
            errors.append(err.strip()[-120:] or "html or empty body")
            time.sleep(3)
    return {"skip": "unreadable after 3 methods: " + " | ".join(errors)}


def build(job, run):
    ccn = job["ccn"]
    out, t0 = os.path.join(run, "out"), time.time()
    for attempt in range(40):
        r = subprocess.run([INGEST, "build", ccn, job["name"], job["url"], os.path.join(run, "src", ccn), out],
                           capture_output=True, text=True, timeout=3600)
        # 73 = another import active; 75 = the host is short of disk or memory
        if r.returncode not in (73, 75) or (r.returncode == 75 and attempt >= 9): break
        time.sleep(30)
    path = os.path.join(out, ccn + ".json.gz")
    if r.returncode in (73, 75):                  # about this host, not the file: retry next run
        for f in (path, os.path.join(out, ccn + ".rust-failed.json")):
            if os.path.exists(f): os.remove(f)
        return {"defer": f"host resources (hl-ingest rc={r.returncode})"}
    if r.returncode or not os.path.exists(path):
        return {"skip": f"build rc={r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}"}
    v = subprocess.run([INGEST, "verify", path], capture_output=True, text=True, timeout=600)
    if v.returncode:
        return {"skip": "native verify failed: " + v.stderr.strip()[-200:]}
    return {"build_s": round(time.time() - t0, 1)}


def guarded(step, job, run):
    try:
        return step(job, run)
    except OSError as e:                          # disk or host trouble: not the file's fault
        return {"defer": f"{step.__name__} host error {e}"[:300]}
    except Exception as e:                        # timeouts included: record it, move on
        return {"skip": f"{step.__name__} error {type(e).__name__}: {e}"[:300]}


def streamed_stats(path):
    """canonical_stats for a file too large to load whole; same numbers."""
    for d in (os.path.join(TREE, "scripts"), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts")):
        if os.path.exists(os.path.join(d, "canonical_stream.py")) and d not in sys.path: sys.path.append(d)
    from canonical_stream import stream_items
    head, rows, priced = {}, 0, 0
    for i in stream_items(path, head):
        rows += 1
        priced += carries_price(i)
    return {"source_updated": head.get("source_updated"), "rows": rows, "priced_share": priced / rows if rows else 0}


def carries_price(i):
    return bool(i.get("gross_charge") is not None or i.get("cash_discount") is not None
                or i.get("payer_rates") or i.get("min_negotiated") is not None)


def canonical_stats(path):
    if raw_over(path, STREAM_ABOVE): return streamed_stats(path)
    with gzip.open(path, "rt") as f: d = json.load(f)
    items = d.get("items") or []
    priced = sum(map(carries_price, items))
    return {"source_updated": d.get("source_updated"), "rows": len(items),
            "priced_share": priced / len(items) if items else 0}


def raw_over(path, cap):
    """True when the gzip at `path` inflates to more than `cap` bytes. Counted by streaming, constant memory,
    stops at the cap. The gzip trailer is not used: it holds the size modulo 4 GiB, so a canonical over
    4 GiB could read as small and then be loaded whole by canonical_stats()."""
    n = 0
    with gzip.open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            n += len(b)
            if n > cap: return True
    return False


def validate(job, run):
    """Canonical vs the live record. Returns {skip|hold: reason} or the numbers."""
    ccn = job["ccn"]
    path = os.path.join(run, "out", ccn + ".json.gz")
    if raw_over(path, MAX_RAW_CANONICAL): return {"hold": f"canonical over {MAX_RAW_CANONICAL / 1e9:g} GB raw"}
    new = canonical_stats(path)
    if job.get("why") == "restore":
        # an unpublished CCN has no live record to compare with; one that HAS a record is not a restore
        live = live_record(ccn)
        if live: return {"hold": "restore asked for a CCN that has a live record; use the normal path"}
    else:
        live = json.loads(get(f"/api/prices/{ccn}"))
    old_items = live.get("items") or []
    old_priced = (sum(1 for i in old_items if any(v not in (None, [], "") for k, v in i.items()
                  if k in ("gross", "cash", "min", "payers"))) / len(old_items)) if old_items else 0
    old_date = str(live.get("source_updated") or "")[:10]
    info = {"rows": new["rows"], "priced_share": round(new["priced_share"], 3), "old_priced_share": round(old_priced, 3),
            "source_updated": new["source_updated"], "old_source_updated": old_date}
    if not new["rows"] or not new["priced_share"]: return {**info, "hold": "no priced rows"}
    if not new["source_updated"]: return {**info, "hold": "file declares no update date"}
    date, rerun = str(new["source_updated"])[:10], job.get("why") == "reparse"
    # a re-run of the page's own file may carry the same date; an older one is always held
    if old_date and rerun and date < old_date: return {**info, "hold": "older than live"}
    if old_date and not rerun and date <= old_date: return {**info, "hold": "not newer than live"}
    if job.get("floor") and str(new["source_updated"])[:10] < job["floor"]:
        return {**info, "hold": f"older than the publisher's own file ({job['floor']})"}
    if new["priced_share"] < old_priced - MIN_PRICED_DROP: return {**info, "hold": "priced share dropped"}
    return info


def tree_files(ccn):
    return [f"data/parsed/{ccn}.json.gz", f"data/parsed/{ccn}.slimsrc.json", f"public/data/prices/{ccn}.json"]


def backup_tree(ccns, run):
    for rel in [r for c in ccns for r in tree_files(c)]:
        src, dst = os.path.join(TREE, rel), os.path.join(run, "tree-backup", rel)
        if os.path.exists(src) and not os.path.exists(dst):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)


def restore_tree(ccns, run):
    for rel in [r for c in ccns for r in tree_files(c)]:
        dst, src = os.path.join(TREE, rel), os.path.join(run, "tree-backup", rel)
        if os.path.exists(dst): os.remove(dst)     # may be a hard link into out/
        if os.path.exists(src): shutil.copy2(src, dst)


def publisher(ccns, run, dry):
    env = dict(os.environ, HL_PUBLISH_STORE=os.path.join(run, "out"), HL_KEEP_BASE_REGISTRY="1")
    r = subprocess.run([sys.executable, os.path.join(FLEET, "publish_mini.py"), *(["--dry-run"] if dry else []), *ccns],
                       capture_output=True, text=True, timeout=7200, env=env, cwd=FLEET)
    text = r.stdout + r.stderr
    with open(os.path.join(run, "publisher-dry.log" if dry else "publisher-live.log"), "a") as f: f.write(text)
    outdir = None
    for line in text.splitlines():
        if "out dir built + manifest: " in line: outdir = line.split("manifest: ", 1)[1].rstrip("]").strip()
    return r.returncode, outdir, text


def gate_reason(text, ccn):
    line = next((l for l in text.splitlines() if f"REFUSED {ccn} " in l), "")
    return line.split(f"REFUSED {ccn} ", 1)[-1].rstrip("]")


def live_state():
    return {"manifest": json.loads(get("/api/manifest")),
            "index": {h["ccn"]: h for h in json.loads(get("/data/prices/index.json"))["hospitals"]},
            "summary": json.loads(get("/data/summary.json"))}


def diff_check(outdir, base, ccns, restore=()):
    """What the publisher would upload, against live. Returns (global problems, per-CCN holds).
    `restore` = CCNs of this batch that are expected to be absent from the live index (why="restore")."""
    problems, holds = [], {}
    with open(os.path.join(outdir, "prices/index.json")) as f: new = {h["ccn"]: h for h in json.load(f)["hospitals"]}
    other = sorted(c for c in set(new) | set(base["index"]) if c not in ccns and new.get(c) != base["index"].get(c))
    if other: problems.append(f"index changes outside the batch: {len(other)} e.g. {other[:5]}")
    want = base["manifest"]["artifacts"]["meta/hospitals.json"]["sha256"]
    if sha(os.path.join(outdir, "meta/hospitals.json")) != want: problems.append("hospitals.json would differ from live")
    with open(os.path.join(outdir, "meta/summary.json")) as f: summ = json.load(f)
    drift = sorted(k for k in set(summ) | set(base["summary"]) if k not in SUMMARY_DERIVED and summ.get(k) != base["summary"].get(k))
    if drift: problems.append(f"summary fields would change: {drift}")
    for c in ccns:
        o, n = base["index"].get(c, {}), new.get(c, {})
        if not o:
            if c not in restore: holds[c] = "not in the live index"
            elif not n.get("n", 0): holds[c] = "restore built no priced rows"
        elif n.get("n", 0) < MIN_ROW_RATIO * o.get("n", 0): holds[c] = f"rows {o.get('n')} -> {n.get('n')}"
        elif o.get("cpt_indexed", 0) and n.get("cpt_indexed", 0) < MIN_ROW_RATIO * o["cpt_indexed"]:
            holds[c] = f"coded rows {o['cpt_indexed']} -> {n.get('cpt_indexed')}"
    return problems, holds


def main():
    run, again = os.path.abspath(sys.argv[1]), "--resume" in sys.argv
    live = again or "--live" in sys.argv
    assert run.startswith("/Volumes/Share/") and os.path.ismount("/Volumes/Share"), "RUN_DIR must be on the mounted Share"
    lock = open(os.path.join(os.path.dirname(os.path.dirname(run)), "mini_consume.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for d in ("src", "out"): os.makedirs(os.path.join(run, d), exist_ok=True)
    with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)
    with open(os.path.join(FLEET, "adjudicated_holds.txt")) as f:
        holds = {l.split()[0] for l in f if l.strip() and not l.startswith("#")}
    if again:
        def report_to(res):
            def write(extra):
                out = {"run": os.path.basename(run), "live": True, "resumed": True, "ccns": res, **extra}
                with open(os.path.join(run, "report.json"), "w") as f: json.dump(out, f, indent=1)
                print("REPORT " + json.dumps(out), flush=True)
            return write
        return resume(run, holds, report_to)
    res = {j["ccn"]: {} for j in jobs}
    restore = {j["ccn"] for j in jobs if j.get("why") == "restore"}
    todo = []
    for j in jobs:
        if j["ccn"] in QUARANTINE or j["ccn"] in holds: res[j["ccn"]] = {"skip": "quarantined or adjudicated hold"}
        else: todo.append(j)
    timing, t0 = {}, time.time()

    def report(extra):
        out = {"run": os.path.basename(run), "live": live, "timing": timing, "ccns": res, **extra}
        with open(os.path.join(run, "report.json"), "w") as f: json.dump(out, f, indent=1)
        print("REPORT " + json.dumps(out), flush=True)

    with ThreadPoolExecutor(8) as ex:
        for j, r in zip(todo, ex.map(lambda j: guarded(fetch, j, run), todo)): res[j["ccn"]].update(r)
    timing["fetch_s"] = round(time.time() - t0, 1)
    log(f"fetched {sum('bytes' in v for v in res.values())}/{len(jobs)} in {timing['fetch_s']}s")
    t = time.time()
    for j in todo:                                  # one native import at a time, by design
        c = j["ccn"]
        if "skip" in res[c] or "defer" in res[c]: continue
        res[c].update(guarded(build, j, run))
        if "skip" not in res[c] and "defer" not in res[c]:
            try: res[c].update(validate(j, run))
            except Exception as e: res[c]["hold"] = f"validation error {type(e).__name__}: {e}"
        if os.path.exists(os.path.join(run, "src", c)): os.remove(os.path.join(run, "src", c))
        log(f"{c}: {res[c]}")
    timing["build_validate_s"] = round(time.time() - t, 1)
    good = [c for c, v in res.items() if not {"skip", "hold", "defer"} & set(v)]
    if not good:
        report({"published": [], "status": "nothing to publish"}); return 0

    backup_tree(good, run)
    backed, published = list(good), []
    try:
        for _ in range(3):
            base = live_state()
            t = time.time()
            rc, outdir, text = publisher(good, run, dry=True)
            timing["dry_run_s"] = round(time.time() - t, 1)
            if rc == 2 and "nothing accepted" in text:
                for c in good: res[c]["hold"] = "refused by publisher gate: " + gate_reason(text, c)
                report({"published": [], "status": "every candidate held"}); return 0
            if rc not in (0, 10) or not outdir:
                report({"published": [], "status": f"publisher dry run failed rc={rc}", "log_tail": text[-1500:]}); return 1
            accepted = [c for c in good if os.path.exists(os.path.join(outdir, "prices", c + ".json"))]
            for c in set(good) - set(accepted):
                res[c]["hold"] = "refused by publisher gate: " + gate_reason(text, c)
            problems, bad = diff_check(outdir, base, accepted, restore)
            if problems:
                report({"published": [], "status": "diff check failed: " + "; ".join(problems), "outdir": outdir}); return 1
            for c, why in bad.items(): res[c]["hold"] = why
            keep = [c for c in accepted if c not in bad]
            if keep == good: break
            restore_tree(good, run)
            good = keep
            if not good:
                report({"published": [], "status": "every candidate held"}); return 0
        else:
            report({"published": [], "status": "publisher set did not stabilise"}); return 1
        counts = {"candidates": len(jobs), "to_publish": len(good), "keys": len(good) + 4,
                  "index_total": len(base["index"])}
        if not live:
            report({"published": [], "status": "dry run ok", "would_publish": good, "counts": counts}); return 0
        if live_state()["manifest"]["generated_at"] != base["manifest"]["generated_at"]:
            report({"published": [], "status": "live changed under us; rerun"}); return 1
        pending = os.path.join(run, "pending.json")
        with open(pending + ".tmp", "w") as f: json.dump({"good": good, "res": res, "counts": counts, "restore": sorted(restore)}, f)
        os.replace(pending + ".tmp", pending)
        published = upload(run, good, res, counts, timing, report)
        return 0 if published else 1
    finally:
        restore_tree([c for c in backed if c not in published], run)


def reparse_ccns(run):
    """CCNs of this run that are re-runs of live pages. Kept here: this file is shipped on its own."""
    try:
        with open(os.path.join(run, "jobs.json")) as f: return {j["ccn"] for j in json.load(f) if j.get("why") == "reparse"}
    except FileNotFoundError:
        return set()


def upload(run, good, res, counts, timing, report):
    """Publish, read back, install. pending.json stays until all three are done, so any
    failure or crash is finished by --resume. Returns the CCNs published and installed."""
    t = time.time()
    rc, outdir, text = publisher(good, run, dry=False)
    timing["publish_s"] = round(time.time() - t, 1)
    if rc not in (0, 10) or "byte-verify OK" not in text:
        report({"published": [], "status": f"LIVE PUBLISH FAILED rc={rc}", "outdir": outdir, "log_tail": text[-1500:]}); return []
    good = [c for c in good if os.path.exists(os.path.join(outdir, "prices", c + ".json"))]
    t = time.time()
    for _ in range(30):
        now = live_state()
        bad = []
        if now["manifest"]["artifacts"]["prices/index.json"]["sha256"] != sha(os.path.join(outdir, "prices/index.json")):
            bad.append("manifest")
        bad += [c for c in good if str(live_record(c).get("source_updated"))[:10] != str(res[c]["source_updated"])[:10]]
        # a re-run can keep the date, so the served page must be the one just built
        for c in sorted(reparse_ccns(run) & set(good)):
            with open(os.path.join(outdir, "prices", c + ".json")) as f: built = json.load(f).get("fetched_at")
            if live_record(c).get("fetched_at") != built: bad.append(c)
        if not bad: break
        time.sleep(20)
    timing["live_verify_s"] = round(time.time() - t, 1)
    if bad:
        report({"published": [], "status": f"uploaded but live read-back mismatched: {bad}", "outdir": outdir}); return []
    for c in good:
        for name in (c + ".json.gz", c + ".rust-receipt.json"):
            old = os.path.join(STORE, name)
            if os.path.exists(old):
                os.makedirs(os.path.join(run, "store-backup"), exist_ok=True)
                if not os.path.exists(os.path.join(run, "store-backup", name)):
                    shutil.copy2(old, os.path.join(run, "store-backup", name))
            shutil.copy2(os.path.join(run, "out", name), old + ".tmp")
            os.replace(old + ".tmp", old)
    report({"published": good, "status": "published and verified live", "counts": counts,
            "live_generated_at": now["manifest"]["generated_at"], "outdir": outdir})
    os.remove(os.path.join(run, "pending.json"))
    return good


def resume(run, holds, report_to):
    with open(os.path.join(run, "pending.json")) as f: p = json.load(f)
    res, good, restore = p["res"], [], set(p.get("restore") or [])
    for c in p["good"]:
        # only a declared restore may lack a live record; for any other CCN a 404 still stops the resume
        rec = live_record(c) if c in restore else json.loads(get(f"/api/prices/{c}"))
        live = str(rec.get("source_updated") or "")[:10]
        if c in holds or c in QUARANTINE: res[c]["hold"] = "held since the interrupted run"
        elif live > str(res[c]["source_updated"])[:10]: res[c]["hold"] = "live is already newer"
        else: good.append(c)
    report = report_to(res)
    if not good:
        os.remove(os.path.join(run, "pending.json"))
        report({"published": [], "status": "nothing left to resume"}); return 0
    backup_tree(good, run)
    base = live_state()
    rc, outdir, text = publisher(good, run, dry=True)
    if rc == 2 and "nothing accepted" in text:
        for c in good: res[c]["hold"] = "refused by publisher gate: " + gate_reason(text, c)
        restore_tree(good, run)
        report({"published": [], "status": "every candidate held"})
        os.remove(os.path.join(run, "pending.json"))
        return 0
    if rc not in (0, 10) or not outdir:
        report({"published": [], "status": f"resume dry run failed rc={rc}", "log_tail": text[-1500:]}); return 1
    accepted = [c for c in good if os.path.exists(os.path.join(outdir, "prices", c + ".json"))]
    problems, bad = diff_check(outdir, base, accepted, restore)
    if problems or bad:     # pending stays: part of this may already be uploaded, so a person looks
        report({"published": [], "status": f"resume blocked by diff check: {problems} {bad}", "outdir": outdir}); return 1
    for c in set(good) - set(accepted): res[c]["hold"] = "refused by publisher gate: " + gate_reason(text, c)
    return 0 if upload(run, accepted, res, p["counts"], {}, report) else 1


if __name__ == "__main__":
    sys.exit(main())
