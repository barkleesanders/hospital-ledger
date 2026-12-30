#!/usr/bin/env python3
"""counts_refresh — the weekly counts/compliance rebuild, off the Muse VM.

  counts_refresh.py [--state DIR] [--live]        without --live: probe, build, validate, no upload

The live meta/hospitals.json is the base, never a local ledger DB (a stale DB would roll the
registry back). Only each hospital's MRF fields change, and only on evidence:
  a candidate file answers with data            -> has_live_mrf true, mrf_verified = this probe
  every candidate answers 404/410, twice        -> has_live_mrf false
  anything else (403, 5xx, timeout, HTML page)  -> the record is left exactly as it was
  a URL the record is not counted on today      -> used only if the publish identity gate (hl_publish_gate on
                                                   the file's own header) accepts it for that CCN and neither it
                                                   nor its redirect target is denied. Refused or cannot be judged:
                                                   the existing link stays and counts by its own liveness
  the live mrf_url is a denied pair             -> it is another hospital's file: unless another
                                                   candidate answers with data, has_live_mrf false
Candidates are the live mrf_url, the discovery database's mrf_seed rows and the source file of the
hospital's published price page, minus denied pairs. A page's source is judged like any other new
link: publishing a page never records its link in mrf_seed, so without this the count lists a
hospital as missing while the site shows its own file (2026-12-29: 4090 counted, 4199 true).
CCN 150042 is never touched. prices/ is never written. Probe answers are checkpointed per chunk,
so a killed run resumes. Publishing takes the R2 publish lock, goes through hl_r2_guard, writes
the manifest last and byte-verifies. Exit 0 = done, 1 = failed or held (nothing uploaded unless it
says INCOMPLETE).
"""
import argparse, csv, fcntl, glob, hashlib, json, os, re, sqlite3, subprocess, sys, tarfile, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "..", "..", "scripts")):
    if p not in sys.path:
        sys.path.append(p)
import consume
import hl_admission
import hl_publish_gate
import identity_sweep
import probe
import r2_cloud
from site_data_metrics import price_index_metrics

HOSP, SUMMARY, MANIFEST, INDEX = "meta/hospitals.json", "meta/summary.json", "meta/manifest.json", "prices/index.json"
QUARANTINE = {"150042"}
CHUNK = 400
MAX_DROP, MAX_RISE = 0.01, 0.05     # change in compliant, as a share of required hospitals
MIN_ANSWERED = 0.85                 # URLs that got any HTTP status
MIN_CURRENT_OK = 0.65               # live mrf_urls that served data (detector measured 0.78 on 2026-12-28)
RUN_TTL_H = 48
CONSUMER_WAIT_S = 3600              # one batch is about 10 min; the probe before it takes about 35 of the unit's 120
SITE = "https://hospitalledger.com"
MAX_BLANK_SOURCES = 0.20            # pages whose source cannot be read (24 of 5,609 have none, 2026-12-28)
SOURCES_DEADLINE_S = 900            # measured 107 s for 5,392 pages; a hung site must not eat the 2 h unit
BUNDLE = os.path.expanduser("~/.local/share/hl-cloud/state.tar.gz")     # holds + verdicts, kept by sync_state
BUNDLE_MAX_DAYS = 7                                                     # sync_state.MAX_AGE_DAYS
MRF_KEYS = ("mrf_url", "mrf_format", "mrf_bytes", "mrf_status", "mrf_verified", "mrf_source")


class Held(ValueError):
    """Built, but the change is too large to publish unreviewed (exit 3)."""


def sha(b): return hashlib.sha256(b).hexdigest()
def stamp(): return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
def dumps(o): return json.dumps(o, separators=(",", ":")).encode()


def verdict(row):
    if row.get("status") in (200, 206):
        html = row.get("html") or (row.get("ctype") or "").lower().startswith("text/html")
        return "unknown" if html else "ok"
    return "gone" if row.get("status") in (404, 410) else "unknown"


def load_seeds(db_path):
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
        rows = db.execute("select ccn, mrf_url, file_format from mrf_seed where mrf_url like 'http%' "
                          "order by ccn, mrf_url").fetchall()
    out = {}
    for ccn, url, fmt in rows:
        out.setdefault(ccn, []).append((url, fmt or ""))
    return out


def public_source(url):
    """True for a link a hospital could have published: http(s) on a public host name. A page's source
    comes from stored data (two live pages named http://127.0.0.1:8899 on 2026-12-29), and an archive
    copy or our own site is not the hospital's file."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or "." not in host or ":" in host or re.fullmatch(r"[0-9.]+", host):
        return False
    ours = urlsplit(SITE).hostname
    return not any(host == d or host.endswith("." + d)
                   for d in ("localhost", "local", "internal", "web.archive.org", ours))


def add_page_sources(seeds, entries, fetch=None):
    """seeds plus, last, the source file of each published price page. fetch(ccn) -> url or ''.
    Raises when too many pages will not say, because that measures the site, not the hospitals."""
    ccns = sorted(e["ccn"] for e in entries if e.get("n"))
    fetch = fetch or (lambda c: identity_sweep.live_source_url(c, SITE))
    stop = time.monotonic() + SOURCES_DEADLINE_S
    with ThreadPoolExecutor(16) as ex:           # past the deadline a page counts as unread
        got = dict(zip(ccns, ex.map(lambda c: fetch(c) if time.monotonic() < stop else "", ccns)))
    blank = sum(not u for u in got.values())
    if blank > MAX_BLANK_SOURCES * len(got):
        raise ValueError(f"{blank} of {len(got)} price pages gave no source link: not counting without them")
    out = {c: list(rows) for c, rows in seeds.items()}
    added = 0
    for ccn, url in got.items():
        if not public_source(url) or any(url == u for u, _ in out.get(ccn, [])):
            continue
        ext = urlsplit(url).path.rsplit(".", 1)[-1].lower()
        out.setdefault(ccn, []).append((url, ext if ext in ("csv", "json", "zip", "xlsx") else ""))
        added += 1
    print(f"page sources: {len(got)} pages read, {added} links not in the seed table, {blank} without one", flush=True)
    return out


def candidates(rec, seeds, denied):
    """Ordered (url, format) for one hospital: the live URL first. denied(ccn, url) -> bool."""
    out, seen = [], set()
    cur = [(rec["mrf_url"], rec.get("mrf_format", ""))] if rec.get("mrf_url") else []
    for url, fmt in cur + seeds.get(rec["ccn"], []):
        if url.startswith("http") and url not in seen and not denied(rec["ccn"], url):
            seen.add(url)
            out.append((url, fmt))
    return out


def gate_inputs(bundle):
    """(holds, {ccn: verdict rows}) from the publisher's state bundle. Raises when it cannot be trusted."""
    if time.time() - os.path.getmtime(bundle) > BUNDLE_MAX_DAYS * 86400:
        raise ValueError("publisher state bundle is too old")
    holds, verdicts = set(), {}
    with tarfile.open(bundle) as tf:
        text = tf.extractfile("hl-fleet/adjudicated_holds.txt").read().decode()
        holds = {l.split()[0] for l in text.splitlines() if l.strip() and not l.startswith("#")}
        for name in sorted(tf.getnames()):
            m = re.fullmatch(r"hl-fleet/verdicts/d1_verdicts_b(\d+)\.tsv", name)
            if not m:
                continue
            rows = csv.DictReader(tf.extractfile(name).read().decode("utf-8", "replace").splitlines(), delimiter="\t")
            for r in rows:                    # as publish_mini: anything that is not ACCEPT is a REJECT
                v = hl_admission.ACCEPT if r.get("verdict") == hl_admission.ACCEPT else "REJECT"
                verdicts.setdefault(r.get("ccn"), []).append((int(m.group(1)), r.get("url") or "", v, r.get("detail") or ""))
    if not holds or not verdicts:
        raise ValueError("publisher state bundle has no holds or no verdicts")
    return holds, verdicts


def make_judge(bundle, denied):
    """judge(record, url) -> why this URL may NOT replace the record's link, or None. Fails closed."""
    try:
        holds, verdicts = gate_inputs(bundle)
    except Exception as e:
        print(f"identity gate inputs unreadable ({type(e).__name__}: {e}): no link will be swapped", file=sys.stderr)
        why = "cannot judge: holds/verdicts unreadable"
        return lambda rec, url: why
    hosts, lock = {}, threading.Lock()

    def judge(rec, url):
        try:
            ccn = rec["ccn"]
            if denied(ccn, url):
                return "deny list"
            with lock:
                slot = hosts.setdefault(urlsplit(url).hostname, threading.Semaphore(2))
            with slot:
                ask = url.replace(" ", "%20")
                head, final, total = identity_sweep.read_head(ask)
                if head is None:
                    return f"cannot judge: unreadable ({final})"
                if final != ask and denied(ccn, final):
                    return "deny list (redirect target)"
                ident, _ = identity_sweep.extract_source_identity_ranged(
                    identity_sweep.ranged_reader(ask, head, total), head=head)
            registry = {k: rec.get(k) for k in ("name", "city", "state", "zip")}
            return hl_publish_gate.gate_from_policy(ccn, {"source_url": url, "source_identity": ident},
                                                    dict(registry, aliases=[]), holds, verdicts.get(ccn, []))[0]
        except Exception as e:
            return f"cannot judge: {type(e).__name__}: {e}"[:200]
    return judge


def judge_swaps(hospitals, seeds, answers, denied, judge):
    """{(ccn, url): refusal or None} for every replacement apply_probe will ask about, read in parallel."""
    asked = {}
    def one(rec):
        def remember(r, url):
            asked[r["ccn"], url] = why = judge(r, url)
            return why
        apply_probe([rec], seeds, answers, denied, "", remember)
    with ThreadPoolExecutor(12) as ex:
        list(ex.map(one, hospitals))
    return asked


def apply_probe(hospitals, seeds, answers, denied, now, judge=lambda rec, url: "no identity gate", refused=None):
    """New registry list from the live one. answers = {url: probe row with 'verdict'}. Only here does a URL
    enter the registry. judge(record, url) -> None to allow a link the record is not counted on today;
    refusals are appended to `refused`."""
    out = []
    for rec in hospitals:
        cands = candidates(rec, seeds, denied)
        cur = rec.get("mrf_url") if rec.get("has_live_mrf") else None
        wrong = bool(cur) and denied(rec["ccn"], cur)      # deny list is evidence; no probe needed
        if rec["ccn"] in QUARANTINE or not (cands or wrong):
            out.append(rec)
            continue
        verdicts = [answers.get(u, {}).get("verdict", "unknown") for u, _ in cands]
        pick = None
        if cur and cands and cands[0][0] == cur and verdicts[0] == "unknown":
            out.append(rec)            # the live file could not be judged: never swap or drop it
            continue
        for (url, fmt), v in zip(cands, verdicts):
            if v != "ok":
                continue
            why = None if url == cur else judge(rec, url)
            if why is None:
                pick = (url, fmt)
                break
            if refused is not None:
                refused.append({"ccn": rec["ccn"], "url": url, "why": why})
        cur_gone = bool(cur) and bool(cands) and cands[0][0] == cur and verdicts[0] == "gone"
        if pick:
            url, fmt = pick
            a = answers[url]
            new = dict(rec, has_live_mrf=True, mrf_url=url, mrf_format=fmt, mrf_status=a["status"],
                       mrf_verified=a["at"], mrf_bytes=a.get("total") or (rec.get("mrf_bytes", 0) if url == cur else 0),
                       mrf_source=rec.get("mrf_source") if url == rec.get("mrf_url") else "tpafs-seed")
            out.append(new)
        elif wrong or cur_gone or (rec.get("has_live_mrf") and all(v == "gone" for v in verdicts)):
            out.append(dict({k: v for k, v in rec.items() if k not in MRF_KEYS}, has_live_mrf=False))
        else:
            out.append(rec)
    return out


def summarize(hospitals, base, entries, now):
    """scripts/build_site_data.py's summary, from registry records instead of the ledger DB."""
    required = [h for h in hospitals if h["required"]]
    compliant = [h for h in required if h["has_live_mrf"]]
    missing = [h for h in required if not h["has_live_mrf"]]
    enf = lambda h: h.get("enforcement_count", 0)
    missing_enf = sorted((h for h in missing if enf(h) > 0), key=lambda h: -enf(h))
    states, types = {}, {}
    for h in required:
        for table, key in ((states, h["state"]), (types, h["type"])):
            t = table.setdefault(key, {"total": 0, "live": 0})
            t["total"] += 1
            t["live"] += bool(h["has_live_mrf"])
    pct = lambda t: round(100 * t["live"] / t["total"], 1)
    out = dict(base)
    out.update({
        "generated_at": now,
        "total_facilities": len(hospitals),
        "cms_required_total": len(required),
        "live_mrf_total": sum(bool(h["has_live_mrf"]) for h in hospitals),
        "compliant": len(compliant),
        "compliance_pct": round(100 * len(compliant) / len(required), 1),
        "missing": len(missing),
        "under_enforcement": sum(enf(h) > 0 for h in required),
        "missing_with_enforcement": len(missing_enf),
        "enforcement_actions_total": sum(enf(h) for h in required),
        **price_index_metrics(hospitals, entries),
        "states": sorted(({"state": s, **t, "pct": pct(t)} for s, t in states.items() if t["total"] >= 5),
                         key=lambda x: x["pct"]),
        "types": sorted(({"type": k, **t, "pct": pct(t)} for k, t in types.items()), key=lambda x: -x["total"]),
        "worst_offenders": [{"ccn": h["ccn"], "name": h["name"], "city": h["city"], "state": h["state"],
                             "enforcement_count": enf(h)} for h in missing_enf[:25]],
    })
    return out


PARITY = ("total_facilities", "cms_required_total", "live_mrf_total", "compliant", "compliance_pct", "missing",
          "under_enforcement", "missing_with_enforcement", "enforcement_actions_total",
          "standardized_price_index_hospitals", "standardized_price_hospitals", "standardized_price_rows")


def build(base, hospitals_new, now):
    """(files, report) from live objects {key: bytes}. Raises ValueError to hold the run."""
    old = json.loads(base[HOSP])
    summary, manifest = json.loads(base[SUMMARY]), json.loads(base[MANIFEST])
    entries = json.loads(base[INDEX])["hospitals"]
    again = summarize(old, summary, entries, summary["generated_at"])
    drift = [k for k in PARITY if again.get(k) != summary.get(k)]
    if drift:
        raise ValueError(f"this code does not reproduce the live summary ({', '.join(drift)}): not publishing")
    if manifest["artifacts"][INDEX]["sha256"] != sha(base[INDEX]):
        raise ValueError("live manifest does not describe the live price index: not publishing over it")
    if [h["ccn"] for h in old] != [h["ccn"] for h in hospitals_new]:
        raise ValueError("registry CCN list changed")
    new = summarize(hospitals_new, summary, entries, now)
    files = {HOSP: dumps(hospitals_new), SUMMARY: dumps(new)}
    manifest.update(generated_at=now, producer="hl-counts-oracle", refresh_tier="counts",
                    note=f"counts_refresh {now} compliant {summary['compliant']}->{new['compliant']}")
    for key in (HOSP, SUMMARY):
        manifest["artifacts"][key] = {"bytes": len(files[key]), "sha256": sha(files[key])}
    for k in list(manifest.get("summary") or {}):
        manifest["summary"][k] = new.get(k)
    files[MANIFEST] = json.dumps(manifest, indent=2, sort_keys=True).encode()
    flips = lambda a, b: sorted(x["ccn"] for x, y in zip(old, hospitals_new) if x["has_live_mrf"] is a and y["has_live_mrf"] is b)
    report = {"at": now, "compliant": [summary["compliant"], new["compliant"]],
              "live_mrf_total": [summary["live_mrf_total"], new["live_mrf_total"]],
              "turned_live": flips(False, True), "turned_dead": flips(True, False)}
    return files, report


def check_move(report, required, accept=None):
    """Hold a large change in `compliant`. accept = the count a person reviewed: that or more may publish."""
    old, new = report["compliant"]
    delta = new - old
    if delta > MAX_RISE * required or (delta < -MAX_DROP * required and (accept is None or new < accept)):
        raise Held(f"compliant would move {old} -> {new}: held for a person")


def write(path, body):
    with open(path + ".tmp", "wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)


def read(path):
    with open(path, "rb") as f:
        return f.read()


def run_dir(state):
    """The unfinished run younger than RUN_TTL_H, else a new one."""
    root = os.path.join(state, "runs")
    os.makedirs(root, exist_ok=True)
    for name in sorted(os.listdir(root), reverse=True)[:1]:
        d = os.path.join(root, name)
        age = time.time() - os.path.getmtime(d)
        if not os.path.exists(os.path.join(d, "complete")) and age < RUN_TTL_H * 3600:
            return d
    d = os.path.join(root, stamp().replace(":", "").replace("-", ""))
    os.makedirs(d)
    return d


def probe_all(urls, path, fetch):
    """{url: row} with every URL answered once; appends to path one chunk at a time."""
    done = {}
    if os.path.exists(path):
        for line in read(path).split(b"\n"):
            try:
                r = json.loads(line)
                done[r["url"]] = r
            except (ValueError, KeyError):
                pass                                   # a torn last line: probed again
    todo = [u for u in urls if u not in done]
    print(f"probe: {len(urls)} urls, {len(done)} from checkpoint, {len(todo)} to go", flush=True)
    for i in range(0, len(todo), CHUNK):
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = fetch(todo[i:i + CHUNK])
        with open(path, "a") as f:
            f.write("\n")
            for r in rows:
                keep = {"url": r["url"], "status": r.get("status"), "total": r.get("total"), "verdict": verdict(r), "at": at}
                done[r["url"]] = keep
                f.write(json.dumps(keep) + "\n")
            f.flush()
            os.fsync(f.fileno())
        print(f"probe: {min(i + CHUNK, len(todo))}/{len(todo)}", flush=True)
    return done


def settle(url, votes):
    """One row from the vantage points that looked: data wins; gone needs two of them to say so."""
    good = next((r for r in votes if verdict(r) == "ok"), None)
    if good:
        return good
    gone = [r for r in votes if verdict(r) == "gone"]
    if len(gone) >= 2:
        return gone[0]
    other = next((r for r in votes if verdict(r) != "gone" and r.get("status") is not None), None)
    return other or {"url": url, "status": 0 if gone else None}     # 0: answered, not judged


def make_fetch(token, worker):
    def fetch(urls):
        os.environ["HL_PROBE_TOKEN"] = token
        votes = {r["url"]: [r] for r in probe.run_worker(urls, worker, 30)}
        for r in probe.run_direct([u for u in urls if verdict(votes[u][0]) != "ok"], 64):
            votes[r["url"]].append(r)
        left = [u for u in urls if verdict(settle(u, votes[u])) == "unknown"]
        for r in probe.run_mini(left):
            votes[r["url"]].append(r)
        return [dict(settle(u, votes[u]), url=u) for u in urls]
    return fetch


def gates(hospitals, seeds, answers, denied):
    urls = {u for h in hospitals for u, _ in candidates(h, seeds, denied)}
    answered = sum(answers.get(u, {}).get("status") is not None for u in urls) / max(1, len(urls))
    cur = [h["mrf_url"] for h in hospitals if h.get("has_live_mrf") and h.get("mrf_url")]
    ok = sum(answers.get(u, {}).get("verdict") == "ok" for u in cur) / max(1, len(cur))
    if answered < MIN_ANSWERED or ok < MIN_CURRENT_OK:
        raise ValueError(f"probe measured the transport, not the hospitals (answered {answered:.0%}, "
                         f"live files readable {ok:.0%})")
    return {"urls": len(urls), "answered": round(answered, 3), "live_files_ok": round(ok, 3)}


def validate(run, files, index_b):
    tree = os.path.join(run, "tree")
    for key, body in {**files, INDEX: index_b}.items():
        path = os.path.join(tree, key)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write(path, body)
    script = next(p for p in (os.path.join(HERE, "validate_site_data.py"),
                              os.path.join(HERE, "..", "..", "scripts", "validate_site_data.py")) if os.path.exists(p))
    if subprocess.run([sys.executable, script, tree, "--tier", "counts", "--quiet"]).returncode:
        raise ValueError("validate_site_data.py --tier counts failed")


def publish(run, seeds, answers, denied, live, r2=r2_cloud, accept=None, judge=None):
    """Lock, read live, build, validate, upload (manifest last), byte-verify."""
    owner = "hl-counts-" + os.path.basename(run)
    if live and not r2.lock("acquire", owner, 900):
        raise ValueError("publish lock held elsewhere")
    try:
        base, etags = {}, {}
        for key in (HOSP, SUMMARY, MANIFEST, INDEX):
            base[key], etags[key] = r2.guard_fetch(key)
            if base[key] is None:
                raise ValueError(f"live {key} is missing")
        hospitals = json.loads(base[HOSP])
        probed = gates(hospitals, seeds, answers, denied)
        now = stamp()
        judge = judge or make_judge(BUNDLE, denied)
        asked = judge_swaps(hospitals, seeds, answers, denied, judge)
        refused = []
        new = apply_probe(hospitals, seeds, answers, denied, now,
                          lambda rec, url: asked.get((rec["ccn"], url), "cannot judge: not read"), refused)
        files, report = build(base, new, now)
        report["probe"] = probed
        report["swaps_refused"] = {"links": len(refused), "hospitals": len({r["ccn"] for r in refused}), "list": refused}
        report["swaps_accepted"] = sum(why is None for why in asked.values())
        write(os.path.join(run, "report.json"), json.dumps(report, indent=1).encode())     # also when held
        print(f"identity gate: {report['swaps_accepted']} new links accepted, {len(refused)} refused "
              f"({report['swaps_refused']['hospitals']} hospitals)", flush=True)
        check_move(report, json.loads(base[SUMMARY])["cms_required_total"], accept)
        validate(run, files, base[INDEX])
        print(json.dumps({**report, "turned_live": len(report["turned_live"]), "turned_dead": len(report["turned_dead"]),
                          "swaps_refused": {k: report["swaps_refused"][k] for k in ("links", "hospitals")}}))
        for key in (HOSP, SUMMARY, MANIFEST):              # what live held, kept for a rollback by hand
            path = os.path.join(run, "before", key)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write(path, base[key])
        pairs = [x for key in (HOSP, SUMMARY, MANIFEST) for x in (os.path.join(run, "tree", key), key)]
        if not live:
            if r2.main(["--guard-check", *pairs]):
                raise ValueError("hl_r2_guard would refuse this upload")
            print("dry run: built, validated, guard passed; nothing uploaded")
            return 0
        cas = os.path.join(run, "cas.json")
        write(cas, json.dumps({MANIFEST: etags[MANIFEST]}).encode())
        os.environ.update(HL_LOCK_OWNER=owner, HL_CAS_FILE=cas,
                          HL_R2_BASE=",".join(f"{k}={sha(base[k])}" for k in (HOSP, SUMMARY, MANIFEST)))
        rc = r2.main(pairs)
        landed = {k: r2.get_sha256(k) == sha(files[k]) for k in (HOSP, SUMMARY, MANIFEST)}
        print(json.dumps({"rc": rc, "byte_verified": landed}))
        if rc or not all(landed.values()):
            raise ValueError("INCOMPLETE: upload or byte-verify failed; copies of the previous objects are in "
                             + os.path.join(run, "before"))
        return 0
    finally:
        if live:
            r2.lock("release", owner)


def publish_when_idle(inflight, go, wait=CONSUMER_WAIT_S, lock=None):
    """Publish between consumer batches. A running batch keeps `inflight` too, so the file means an
    interrupted publish only once the consumer's lock is ours (2026-12-30: 3 runs stopped beside a live batch)."""
    with consume.publisher_idle(wait, lock):
        if os.path.exists(inflight):
            raise ValueError("an interrupted cloud publish is pending; hl-consume must finish it first")
        return go()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=os.path.expanduser("~/.local/state/hl-counts"))
    ap.add_argument("--db", default=os.path.expanduser("~/.local/state/hl-discovery/db/hospital_ledger.db"))
    ap.add_argument("--inflight", default=os.path.expanduser("~/.local/state/hl-probe/cloud_inflight.json"))
    ap.add_argument("--worker", default="https://hl-probe.barkleesanders.workers.dev/probe")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--accept-compliant", type=int,
                    help="publish a reviewed drop, provided compliant is not below this number")
    a = ap.parse_args(argv)
    os.makedirs(a.state, exist_ok=True)
    lock = open(os.path.join(a.state, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        import hl_r2_guard
        deny = hl_r2_guard.load_denylist()
        denied = lambda ccn, url: ccn in deny and bool(
            hl_r2_guard._denied(deny, ccn, json.dumps({"source_url": url, "hospital_name": ""}).encode()))
        os.environ.setdefault("HL_PUBLISH_URL", "https://hl-publish.barkleesanders.workers.dev")
        with open(os.path.expanduser("~/.config/hl-cloud/token")) as f:
            os.environ.setdefault("HL_PUBLISH_TOKEN", f.read().strip())
        with open(os.path.expanduser("~/.config/hl-probe/token")) as f:
            probe_token = f.read().strip()
        live_reg, live_index = r2_cloud.guard_fetch(HOSP)[0], r2_cloud.guard_fetch(INDEX)[0]
        if live_reg is None or live_index is None:
            raise ValueError(f"live {HOSP} or {INDEX} is missing")
        seeds = add_page_sources(load_seeds(a.db), json.loads(live_index)["hospitals"])
        urls = sorted({u for h in json.loads(live_reg) for u, _ in candidates(h, seeds, denied)})
        run = run_dir(a.state)
        answers = probe_all(urls, os.path.join(run, "probe.jsonl"), make_fetch(probe_token, a.worker))
        if a.live:
            publish_when_idle(a.inflight, lambda: publish(run, seeds, answers, denied, True, accept=a.accept_compliant))
        else:
            publish(run, seeds, answers, denied, False, accept=a.accept_compliant)
        if a.live:
            write(os.path.join(run, "complete"), stamp().encode())
        return 0
    except Held as e:
        print(f"HELD: {e}; see report.json in {run}", file=sys.stderr)
        return 3
    except BlockingIOError:
        print("another counts refresh is running", file=sys.stderr)
        return 1
    except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError) as e:
        print(f"STOP: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
