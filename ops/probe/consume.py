#!/usr/bin/env python3
"""Feed detector lists (changed.json, then stale.json) to the Mini reparse/publisher.

  consume.py [--limit N] [--live] [--ccns A,B,...]

Bounded batch. Without --live it stops after the publisher dry run. Holds, CCN 150042,
suffixed keys and recorded skips are excluded. detect.py --ack runs only for URLs whose
every CCN in the batch was verified live. Ledger: consume.jsonl, skips.json.
"""
import argparse, datetime, fcntl, json, os, re, shlex, subprocess, sys, time, urllib.request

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


def select(limit, only, holds, names, now):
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
        if size + total > MAX_BATCH_BYTES: continue
        size += total
        batch.append({"ccn": c, "name": names[c], "url": url, "why": why, **fp})
        if len(batch) >= limit: break
    return batch


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--ccns")
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    lock = open(os.path.join(S, "consume.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    r = mini("cat ~/hl-fleet/adjudicated_holds.txt")
    if r.returncode or not r.stdout.strip(): raise SystemExit("cannot read the holds file on the Mini; failing closed")
    holds = {l.split()[0] for l in r.stdout.splitlines() if l.strip() and not l.startswith("#")}
    req = urllib.request.Request("https://hospitalledger.com/data/prices/index.json", headers={"User-Agent": "hl-consume/1"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        names = {h["ccn"]: h.get("name") or h["ccn"] for h in json.load(resp)["hospitals"]}
    batch = select(a.limit, set(a.ccns.split(",")) if a.ccns else None, holds, names, time.time())
    if not batch:
        print("nothing to consume"); return 0
    run = f"{ROOT}/runs/{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
    mini(f"mkdir -p {run}", check=True)
    mini(f"cat > {run}/jobs.json", input=json.dumps(batch), check=True)
    with open(os.path.join(HERE, "mini_consume.py")) as f:
        mini(f"cat > {ROOT}/mini_consume.py", input=f.read(), check=True)
    py = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
    flag = " --live" if a.live else ""
    # detached on the Mini: a dropped SSH session must not kill a publish
    mini(f"cd {ROOT} && nohup sh -c {shlex.quote(f'{py} mini_consume.py {run}{flag} > {run}/run.log 2>&1; echo $? > {run}/rc')} >/dev/null 2>&1 &", check=True)
    print(f"batch of {len(batch)} dispatched: {run}", flush=True)
    deadline = time.time() + 4 * 3600
    while time.time() < deadline:
        time.sleep(20)
        r = mini(f"cat {run}/rc 2>/dev/null")
        if r.returncode == 0 and r.stdout.strip(): break
    else:
        raise SystemExit(f"run did not finish in 4h; see {run}")
    rc = int(r.stdout.strip())
    rep = mini(f"cat {run}/report.json")
    if rep.returncode: raise SystemExit(f"no report (rc={rc}); see {run}/run.log")
    rep = json.loads(rep.stdout)
    rep.update(rc=rc, run_dir=run, at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
    published = set(rep.get("published") or [])
    if a.live:
        skips = load("skips.json", {})
        for j in batch:
            v = rep["ccns"].get(j["ccn"], {})
            why = v.get("skip") or v.get("hold")
            if why: skips[j["ccn"]] = {"url": j["url"], "head_sha": j["head_sha"], "why": why[:300], "at": time.time()}
            elif j["ccn"] in published: skips.pop(j["ccn"], None)
        save("skips.json", skips)
    if published:
        uni = load("universe.json", {})
        ack = [{"url": j["url"], "total": j["total"], "head_sha": j["head_sha"]} for j in batch
               if all(c in published for c, v in uni.items() if v["url"] == j["url"])]
        save("ack.json", ack)
        subprocess.run([sys.executable, os.path.join(HERE, "detect.py"), "--dir", S, "--ack", os.path.join(S, "ack.json")], check=True)
        rep["acked_urls"] = len(ack)
        # stale.json is only recomputed by the daily detect; a later run today must not redo these
        save("stale.json", [e for e in load("stale.json", []) if e["ccn"] not in published])
    with open(os.path.join(S, "consume.jsonl"), "a") as f: f.write(json.dumps(rep) + "\n")
    print(json.dumps(rep, indent=1))
    return rc


if __name__ == "__main__":
    sys.exit(main())
