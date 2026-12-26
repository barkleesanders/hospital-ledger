#!/usr/bin/env python3
"""Deterministic full-universe change detection (no agent in the loop).

worker pass -> direct-fetch rescue of anything the Worker could not read ->
compare with state -> write changed.json / report.json. Never publishes.
Exit 0 = healthy (changes are normal output), 2 = exception that needs an agent.
State keeps `consumed` (bytes last reparsed OK) separate from `seen`; only
`--ack URL...` (after a successful reparse) advances `consumed`.
"""
import argparse, datetime, fcntl, json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe

QUARANTINE = {"150042"}
MIN_OK_RATIO = 0.90          # fail closed if reachable URLs drop below 90% of the last good run

def ok(r):
    return (r.get("status") in (200, 206) and not r.get("html")
            and not (r.get("ctype") or "").lower().startswith("text/html"))
def fp(r): return {"total": r.get("total"), "head_sha": r.get("head_sha")}
def differs(a, b):
    if a["head_sha"] != b["head_sha"]: return True
    return a["total"] is not None and b["total"] is not None and a["total"] != b["total"]
def day(s):
    s = (s or "").strip()
    for fmt, n in (("%Y-%m-%d", 10), ("%m/%d/%Y", None)):
        try: return datetime.datetime.strptime(s[:n] if n else s, fmt).date()
        except ValueError: pass
    return None

def save(path, obj):
    with open(path + ".tmp", "w") as f: json.dump(obj, f)
    os.replace(path + ".tmp", path)

def load(path, default):
    try:
        with open(path) as f: return json.load(f)
    except FileNotFoundError: return default

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".", help="holds universe.json, state.json, outputs")
    ap.add_argument("--worker", default="https://hl-probe.barkleesanders.workers.dev/probe")
    ap.add_argument("--ack", nargs="*")
    a = ap.parse_args()
    P = lambda n: os.path.join(a.dir, n)
    lock = open(P("detect.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    state = load(P("state.json"), {"urls": {}, "last_ok": 0})
    if a.ack is not None:
        for u in a.ack:
            s = state["urls"][u]; s["consumed"] = s["seen"]
        save(P("state.json"), state); return 0
    uni = {c: v for c, v in load(P("universe.json"), {}).items() if c not in QUARANTINE}
    if not uni: raise SystemExit("empty universe")
    urls = sorted({v["url"] for v in uni.values()})
    t0 = time.time()
    rows = {r["url"]: r for r in probe.run_worker(urls, a.worker, 60)}
    t_worker = time.time() - t0
    shard_failed = sum((r.get("error") or "").startswith("shard:") for r in rows.values())
    rescue = [u for u in urls if not ok(rows[u]) and rows[u].get("status") not in (404, 410)]
    rescued = 0
    for r in probe.run_direct(rescue, 128):
        if ok(r): rows[r["url"]] = r; rescued += 1
    good = [u for u in urls if ok(rows[u])]
    report = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
              "ccns": len(uni), "urls": len(urls), "reachable": len(good), "rescued_direct": rescued,
              "gone": sum(rows[u].get("status") in (404, 410) for u in urls),
              "worker_pass_s": round(t_worker, 1), "worker_failed_urls": shard_failed, "wall_s": round(time.time() - t0, 1)}
    if len(good) < max(1, MIN_OK_RATIO * state["last_ok"]):
        report["exception"] = f"reachable {len(good)} < {MIN_OK_RATIO:.0%} of last good {state['last_ok']}; state not advanced"
        save(P("report.json"), report); print(json.dumps(report)); return 2
    # confirm: refetch each candidate twice; bytes that differ between two back-to-back
    # fetches are volatile (dynamic page), not a hospital update
    cand = [u for u in good if u in state["urls"] and differs(state["urls"][u]["consumed"], fp(rows[u]))]
    volatile = set()
    if cand:
        x = probe.run_direct(cand, 16); y = probe.run_direct(cand, 16)
        volatile = {p["url"] for p, q in zip(x, y) if ok(p) and ok(q) and differs(fp(p), fp(q))}
    rc = 0
    if shard_failed > 0.05 * len(urls):   # bad token / Worker down: rescue hid it, so say so
        report["exception"] = f"Worker lane failed for {shard_failed}/{len(urls)} URLs"; rc = 2
    ccns = {}
    for c, v in uni.items(): ccns.setdefault(v["url"], []).append(c)
    baseline = changed = 0; out = []; stale = []
    for u in good:
        now = fp(rows[u]); s = state["urls"].get(u)
        if s is None:
            state["urls"][u] = {"consumed": now, "seen": now}; baseline += 1
        else:
            s["seen"] = now
            if differs(s["consumed"], now) and u not in volatile:
                out.append({"url": u, "ccns": sorted(ccns[u]), **now, "updated_on": rows[u].get("updated_on")}); changed += 1
        live = day(rows[u].get("updated_on"))
        for c in ccns[u]:
            # what we hold: the file's own declared date, else the day we fetched it
            have = day(uni[c].get("source_updated")) or day((uni[c].get("fetched_at") or "")[:10])
            if uni[c].get("published") and live and have and live > have and live <= datetime.date.today():
                stale.append({"ccn": c, "url": u, "ours": str(have), "live_updated_on": str(live)})
    report.update(baselined=baseline, changed=changed, volatile=len(volatile), stale_vs_published=len(stale))
    state["last_ok"] = len(good)
    save(P("changed.json"), out); save(P("stale.json"), stale); save(P("state.json"), state); save(P("report.json"), report)
    with open(P("history.jsonl"), "a") as f: f.write(json.dumps(report) + "\n")
    print(json.dumps(report)); return rc

if __name__ == "__main__":
    sys.exit(main())
