#!/usr/bin/env python3
"""Build universe.json {ccn: {url, source_updated, fetched_at, published}} for detect.py.

Sources, newest fetch wins: R2 parsed heads (via the probe Worker), the Mini's
local parsed files (mini_urls.py over ssh; cached copy if the Mini is away), then
the repo's mrf_seed. CCN 150042 is quarantined and never listed. The weekly
discovery's promotions are merged last (discovery_bridge.py): they add CCNs, never
replace a URL. Unreadable discovery data keeps the previous universe, loudly.
"""
import json, os, sqlite3, subprocess, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = sys.argv[1] if len(sys.argv) > 1 else "."
WORKER = os.environ.get("HL_PROBE_WORKER", "https://hl-probe.barkleesanders.workers.dev")
INDEX = "https://hospitalledger.com/data/prices/index.json"
SEED_DB = os.environ.get("HL_SEED_DB", os.path.join(HERE, "..", "..", "db", "hospital_ledger.db"))
MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")
QUARANTINE = {"150042"}

def get(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "hl-probe-client/1", **(headers or {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)

def mini_urls():
    cache = os.path.join(STATE, "mini_urls.json")
    try:
        with open(os.path.join(HERE, "mini_urls.py")) as src:
            out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", MINI, "python3 -I -"],
                                 stdin=src, capture_output=True, text=True, timeout=900, check=True).stdout
        data = json.loads(out)
        with open(cache, "w") as f: json.dump(data, f)
        return data
    except Exception as e:
        print(f"mini sources unavailable ({type(e).__name__}); using cache", file=sys.stderr)
        with open(cache) as f: return json.load(f)

def pick(r2, mini, seed_url):
    cands = [(n, r) for n, r in (("r2", r2), ("mini", mini)) if r and str(r.get("url") or "").startswith("http")]
    cands.sort(key=lambda x: (x[1].get("fetched_at") or ""), reverse=True)
    if cands: return cands[0]
    return ("seed", {"url": seed_url}) if seed_url else None

def main():
    with open(os.path.expanduser("~/.config/hl-probe/token")) as f: tok = f.read().strip()
    idx = sorted(h["ccn"] for h in get(INDEX)["hospitals"])
    post = lambda ccns: get(WORKER + "/sources", json.dumps({"ccns": ccns}).encode(), {"Authorization": "Bearer " + tok})["rows"]
    with ThreadPoolExecutor(16) as ex:
        r2 = {x["ccn"]: x for rows in ex.map(post, [idx[i:i+100] for i in range(0, len(idx), 100)]) for x in rows}
    mini = mini_urls()
    seed = {}
    with sqlite3.connect(SEED_DB) as db:
        for c, u in db.execute("select ccn, mrf_url from mrf_seed where mrf_url like 'http%'"): seed.setdefault(c, u)
    found = sum(not x.get("missing") for x in r2.values())
    if found < 0.5 * len(idx):
        raise SystemExit(f"R2 returned only {found}/{len(idx)} parsed records; keeping the old universe")
    published = set(idx)
    uni = {}
    for c in sorted(set(idx) | set(seed)):
        got = None if c in QUARANTINE else pick(r2.get(c), mini.get(c), seed.get(c))
        if got:
            name, rec = got
            uni[c] = {"url": rec["url"], "source_updated": rec.get("source_updated"),
                      "fetched_at": rec.get("fetched_at"), "from": name, "published": c in published}
    if sum(v["published"] for v in uni.values()) < 0.9 * len(idx):
        raise SystemExit("universe covers under 90% of the published index; keeping the old one")
    flag = os.path.join(STATE, "discovery-failed")
    try:
        import discovery_bridge
        counts = discovery_bridge.merge(STATE, uni, published)
    except Exception as e:
        line = f"DISCOVERY BRIDGE FAILED: {type(e).__name__}: {e}"[:400] + " -- keeping the previous universe and candidates"
        with open(flag, "w") as f: f.write(line)
        raise SystemExit(line)
    if os.path.exists(flag): os.remove(flag)
    print("discovery bridge: " + json.dumps(counts))
    path = os.path.join(STATE, "universe.json")
    with open(path + ".tmp", "w") as f: json.dump(uni, f)
    os.replace(path + ".tmp", path)
    print(f"universe: {len(uni)} ccns, {len({v['url'] for v in uni.values()})} urls, published index {len(idx)}")

if __name__ == "__main__":
    main()
