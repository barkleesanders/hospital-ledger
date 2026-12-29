#!/usr/bin/env python3
"""Feed detector lists (changed.json, then stale.json) to the Mini reparse/publisher.

  consume.py [--limit N] [--live] [--ccns A,B,...]

Bounded batch. Without --live it stops after the publisher dry run. Holds, CCN 150042,
suffixed keys and recorded skips are excluded. detect.py --ack runs only for URLs whose
every CCN in the batch was verified live. Ledger: consume.jsonl, skips.json.
"""
import argparse, datetime, fcntl, json, os, re, shlex, subprocess, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
S = os.environ.get("HL_PROBE_STATE") or os.path.expanduser("~/.local/state/hl-probe")
MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")
ROOT = "/Volumes/Share/hl-fleet/consumer"
RETRY_DAYS = 7                      # a skipped or held URL is retried after this, or when the file changes again
MAX_BATCH_BYTES = 3 * 10**9
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", MINI]


def load(name, default):
    try:
        with open(os.path.join(S, name)) as f: return json.load(f)
    except FileNotFoundError: return default


def save(name, obj):
    with open(os.path.join(S, name + ".tmp"), "w") as f: json.dump(obj, f)
    os.replace(os.path.join(S, name + ".tmp"), os.path.join(S, name))


def mini(cmd, **kw):
    return subprocess.run(SSH + [cmd], capture_output=True, text=True, timeout=kw.pop("timeout", 300), **kw)


def select(limit, only, holds, names, now, alone_max=MAX_BATCH_BYTES):
    """MAX_BATCH_BYTES bounds a batch of several files. One larger file may run alone, up to `alone_max`,
    what the building host can take now (cloud_consume.host_capacity)."""
    state, uni = load("state.json", {"urls": {}})["urls"], load("universe.json", {})
    skips = load("skips.json", {})
    flagged = [(c, e["url"], "changed") for e in load("changed.json", []) for c in e["ccns"]]
    flagged += [(e["ccn"], e["url"], "stale") for e in load("stale.json", [])]
    batch, seen, size = [], set(), 0
    for c, url, why in flagged:
        if c in seen or (only and c not in only): continue
        seen.add(c)
        if c == "150042" or c in holds or not re.fullmatch(r"\d{6}", c) or c not in names: continue
        if uni.get(c, {}).get("url") != url or url not in state: continue
        fp = state[url]["seen"]
        k = skips.get(c)
        if k and not only and k["head_sha"] == fp["head_sha"] and now - k["at"] < RETRY_DAYS * 86400: continue
        total = fp.get("total") or 0
        if total > alone_max:
            print(f"select: {c} left out: source of {total} bytes is over what this host can take now ({alone_max})", file=sys.stderr)
            continue
        if batch and size + total > MAX_BATCH_BYTES: continue
        size += total
        batch.append({"ccn": c, "name": names[c], "url": url, "why": why, **fp})
        if len(batch) >= limit: break
    return batch


RESTORE_MAX = 10                    # a restore batch is read back by a person; keep it small
RESTORE_UNKNOWN_BYTES = 1024 ** 3    # a source of unknown size is budgeted at this


def discovery_batch(candidates, only, holds, live_names, registry, denied, skips, state_dir, limit, room, now, alone_max=0):
    """Jobs for the discovery bridge's candidates (discovery_bridge.py, STATE/candidates.json), taken
    after the detector's own lists with the capacity left (`limit` jobs, `room` bytes). When the detector
    took nothing, the caller passes `alone_max` and one file over `room` may run alone (see select).

    A CCN on the site: why="discovery", judged like any refresh (newer than live, rows, priced share,
    identity gate, diff, guard). A CCN not on the site: the restore path (restore_batch, at most
    RESTORE_MAX), the one existing path for a CCN with no live record. Holds, 150042, denied pairs and
    an unreadable deny list take nothing; a held candidate waits RETRY_DAYS unless its bytes change.
    Returns (jobs, {ccn: why it was left out})."""
    if not denied: return [], {c["ccn"]: "deny list unreadable or empty; failing closed" for c in candidates}
    bad = {(c, _norm(u)) for c, u in denied}
    jobs, left, new, size = [], {}, {}, 0
    for e in candidates:
        c, url = e["ccn"], e["url"]
        if only and c not in only: continue
        k = skips.get(c + ":discovery")
        if c == "150042" or c in holds: left[c] = "quarantined or adjudicated hold"
        elif (c, _norm(url)) in bad: left[c] = "denied (CCN, file) pair"
        elif k and not only and k["url"] == url and k["head_sha"] == e["head_sha"] and now - k["at"] < RETRY_DAYS * 86400: continue
        elif c not in live_names: new[c] = e
        else:
            total = e.get("total") or RESTORE_UNKNOWN_BYTES
            if len(jobs) >= limit or (size + total > room and (jobs or total > alone_max)): continue
            size += total
            jobs.append({"ccn": c, "name": live_names[c], "url": url, "why": "discovery", "source": "discovery",
                         "total": e.get("total"), "head_sha": e["head_sha"], "floor": e.get("floor") or ""})
    if new and len(jobs) < limit:
        path = os.path.join(state_dir, "discovery-new.json")
        with open(path, "w") as f:
            json.dump({"ccns": {c: {"url": e["url"], "size": e.get("total")} for c, e in new.items()}}, f)
        taken, why = restore_batch(path, None, holds, live_names, registry, denied, limit - len(jobs),
                                   alone_max or MAX_BATCH_BYTES)
        left.update(why)
        for j in taken:
            total = new[j["ccn"]].get("total") or RESTORE_UNKNOWN_BYTES
            if size + total > room and (jobs or total > alone_max): left[j["ccn"]] = "over this batch's byte bound; rerun"; continue
            size += total
            jobs.append({**j, "source": "discovery", "total": new[j["ccn"]].get("total"), "head_sha": new[j["ccn"]]["head_sha"]})
    return jobs, left


def _norm(url):
    try:
        p = urllib.parse.urlsplit((url or "").strip())
        return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc.lower(), urllib.parse.unquote(p.path), p.query, ""))
    except Exception:
        return (url or "").strip()


def restore_batch(path, only, holds, live_names, registry, denied, limit, alone_max=MAX_BATCH_BYTES):
    """Jobs for CCNs that were taken off the site and now have a verified replacement file.

    select() can never pick these: it needs the CCN in the live index and its URL in the detector's
    universe, and an unpublished CCN has neither. `path` is {"ccns": {ccn: {"url": ...}}} (the
    replacement lane's sourced.json: each URL's own header was judged ACCEPT against the registry).
    A CCN is taken only when it is NOT in the live index (a listed CCN goes through select()), is in
    the registry, is not held or quarantined, and (ccn, url) is not a denied pair. `denied` is the set
    of (ccn, source_url) pairs of hl_identity_denylist.json; None or empty (unreadable list) takes nothing.
    The batch obeys select()'s byte bounds (MAX_BATCH_BYTES, one larger file alone up to alone_max)
    using each entry's "size".
    Returns (jobs, {ccn: why it was left out}). The jobs carry why="restore"; every later gate
    (build, validation, identity gate, dry run, diff, guard, byte-verify, read-back) still runs."""
    with open(path) as f: want = json.load(f)["ccns"]
    if not denied: return [], {c: "deny list unreadable or empty; failing closed" for c in want}
    denied = {(c, _norm(u)) for c, u in denied}
    jobs, left, size = [], {}, 0
    for c in sorted(want):
        if only and c not in only: continue
        entry = want[c] if isinstance(want[c], dict) else {}
        url = str(entry.get("url") or "")
        try: total = max(int(entry.get("size") or 0), 0)
        except (TypeError, ValueError): total = 0
        total = total or RESTORE_UNKNOWN_BYTES       # the same batch byte bound as select(); unknown counts as a full file
        if c == "150042" or c in holds: left[c] = "quarantined or adjudicated hold"
        elif not re.fullmatch(r"\d{6}", c): left[c] = "not a plain CCN"
        elif c in live_names: left[c] = "already in the live index; use the normal path"
        elif not (registry.get(c) or {}).get("name"): left[c] = "no registry row"
        elif not url.startswith(("http://", "https://")): left[c] = "no http source url"
        elif (c, _norm(url)) in denied: left[c] = "denied (CCN, file) pair"
        elif len(jobs) >= min(limit, RESTORE_MAX): left[c] = "over this batch's bound; rerun"
        elif total > alone_max: left[c] = f"source of {total} bytes is over the batch byte bound for one file ({alone_max})"
        elif jobs and size + total > MAX_BATCH_BYTES: left[c] = "over this batch's byte bound; rerun"
        else:
            size += total
            jobs.append({"ccn": c, "name": registry[c]["name"], "url": url, "why": "restore", "total": 0, "head_sha": "restore"})
    return jobs, left


def floor_replaced(jobs, urls, live_record=None, floor=None):
    """A live record that states no date cannot be compared by "not newer than live", so each job gets
    a floor from the file it replaces (the live record's own source_url): what that URL declares now, or
    what the detector last saw it declare (`urls` is state.json's). mini_consume.validate holds a file
    older than job["floor"]. A restore has no live record. A live record that cannot be read leaves the
    job out of this run; it stays queued."""
    if live_record is None: from mini_consume import live_record
    if floor is None: from discovery_bridge import floor
    import detect

    def one(job):
        if job.get("why") == "restore": return job
        try:
            live = live_record(job["ccn"])
            old = live.get("source_url")
            if live.get("source_updated") or not old: return job
            seen = urls.get(old) or {}
            newest = floor({"url": old, "source_updated": seen.get("updated_on")})
            # a file replaced at the same URL: only the detector's record of the published bytes still dates it
            was = detect.day(seen.get("consumed_updated_on"))
            if was and was <= datetime.date.today(): newest = max(newest, str(was))
        except Exception as e:
            print(f"{job['ccn']} left for the next run: cannot date the file it replaces ({type(e).__name__}: {e})"[:300],
                  file=sys.stderr, flush=True)
            return None
        return {**job, "floor": max(job.get("floor") or "", newest)}

    with ThreadPoolExecutor(8) as ex:
        return [j for j in ex.map(one, jobs) if j]


def settle(run, batch, live, rc):
    """Apply a finished run's report: skip ledger, ack, stale list, history."""
    rep = mini(f"cat {run}/report.json")
    if rep.returncode: raise SystemExit(f"no report (rc={rc}); see {run}/run.log")
    rep = json.loads(rep.stdout)
    rep.update(rc=rc, run_dir=run, at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    published = set(rep.get("published") or [])
    if live:
        skips = load("skips.json", {})
        for j in batch:
            v = rep["ccns"].get(j["ccn"], {})
            why = v.get("skip") or v.get("hold")
            if why: skips[j["ccn"]] = {"url": j["url"], "head_sha": j["head_sha"], "why": why[:300], "at": time.time()}
            elif j["ccn"] in published: skips.pop(j["ccn"], None)
        save("skips.json", skips)
    if published:
        rep["acked_urls"] = ack(batch, published)
        # stale.json is only recomputed by the daily detect; a later run today must not redo these
        save("stale.json", [e for e in load("stale.json", []) if e["ccn"] not in published])
    with open(os.path.join(S, "consume.jsonl"), "a") as f: f.write(json.dumps(rep) + "\n")
    print(json.dumps(rep, indent=1))
    return rc


def ack(batch, published):
    """Ack a URL once every CCN on it has been published at these bytes, in this run or earlier ones."""
    done, uni = load("published.json", {}), load("universe.json", {})
    # restore and discovery URLs are not in the detector's state yet: nothing to ack, detect lists them next pass
    batch = [j for j in batch if j.get("why") not in ("restore", "discovery", "reparse")]
    for j in batch:
        if j["ccn"] in published: done[j["ccn"]] = j["head_sha"]
    save("published.json", done)
    entries = [{"url": j["url"], "total": j["total"], "head_sha": j["head_sha"]} for j in batch
               if j["ccn"] in published
               and all(done.get(c) == j["head_sha"] for c, v in uni.items() if v["url"] == j["url"] and c != "150042")]
    save("ack.json", entries)
    subprocess.run([sys.executable, os.path.join(HERE, "detect.py"), "--dir", S, "--ack", os.path.join(S, "ack.json")], check=True)
    return len(entries)


def start(run, flags):
    py = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    with open(os.path.join(HERE, "mini_consume.py")) as f:
        mini(f"cat > {ROOT}/mini_consume.py", input=f.read(), check=True)
    # detached on the Mini: a dropped SSH session must not kill a publish
    mini(f"cd {ROOT} && rm -f {run}/rc && nohup sh -c {shlex.quote(f'{py} mini_consume.py {run} {flags} > {run}/run.log 2>&1; echo $? > {run}/rc')} >/dev/null 2>&1 &", check=True)


def wait(run):
    deadline = time.time() + 4 * 3600
    while time.time() < deadline:
        time.sleep(20)
        r = mini(f"cat {run}/rc 2>/dev/null")
        if r.returncode == 0 and r.stdout.strip(): return int(r.stdout.strip())
        # rc 1 from pgrep = nothing running; 255 = SSH down, keep waiting
        if mini(f"pgrep -f 'mini_consume.py {run}' >/dev/null").returncode == 1 and not mini(f"cat {run}/rc").stdout.strip():
            return -1
    raise SystemExit(f"run did not finish in 4h; see {run}")


def recover():
    """Finish the last dispatched live run if this side never settled it."""
    last = load("inflight.json", None)
    if not last: return
    run = last["run"]
    rc = wait(run)
    r = mini(f"test -f {run}/pending.json")
    if r.returncode == 0:
        print(f"resuming interrupted publish: {run}", flush=True)
        start(run, "--resume")
        rc = wait(run)
        r = mini(f"test -f {run}/pending.json")
        if r.returncode != 1: raise SystemExit(f"publish still unfinished, no new batch until it is: {run}")
    elif r.returncode != 1:
        raise SystemExit("cannot reach the Mini")
    r = mini(f"test -f {run}/report.json")
    if r.returncode not in (0, 1): raise SystemExit("cannot reach the Mini")   # keep inflight
    if r.returncode == 0: settle(run, last["batch"], True, rc)
    os.remove(os.path.join(S, "inflight.json"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--ccns")
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    lock = open(os.path.join(S, "consume.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if a.live: recover()
    r = mini("cat ~/hl-fleet/adjudicated_holds.txt")
    if r.returncode or not r.stdout.strip(): raise SystemExit("cannot read the holds file on the Mini; failing closed")
    holds = {l.split()[0] for l in r.stdout.splitlines() if l.strip() and not l.startswith("#")}
    req = urllib.request.Request("https://hospitalledger.com/data/prices/index.json", headers={"User-Agent": "hl-consume/1"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        names = {h["ccn"]: h.get("name") or h["ccn"] for h in json.load(resp)["hospitals"]}
    # the Mini builds on the Share, where the fetcher's own disk check is the bound
    batch = select(a.limit, set(a.ccns.split(",")) if a.ccns else None, holds, names, time.time(), float("inf"))
    batch = floor_replaced(batch, load("state.json", {"urls": {}})["urls"])
    if not batch:
        print("nothing to consume"); return 0
    run = f"{ROOT}/runs/{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
    mini(f"mkdir -p {run}", check=True)
    mini(f"cat > {run}/jobs.json", input=json.dumps(batch), check=True)
    if a.live: save("inflight.json", {"run": run, "batch": batch})
    start(run, "--live" if a.live else "")
    print(f"batch of {len(batch)} dispatched: {run}", flush=True)
    rc = wait(run)
    unfinished = a.live and mini(f"test -f {run}/pending.json").returncode != 1
    rc = settle(run, batch, a.live, rc)
    if a.live and not unfinished: os.remove(os.path.join(S, "inflight.json"))
    return rc


if __name__ == "__main__":
    sys.exit(main())
