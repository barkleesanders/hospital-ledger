#!/usr/bin/env python3
"""Deterministic full-universe change detection (no agent in the loop).

worker pass -> direct-fetch rescue of anything the Worker could not read ->
Mini leg for URLs recorded as readable only from the Mini -> compare with state -> write changed.json / report.json. Never publishes.
Exit 0 = healthy (changes are normal output), 2 = exception that needs an agent.
State keeps `consumed` (bytes last reparsed OK) separate from `seen`; only
`--ack FILE` (a copy of changed.json taken before reparsing, trimmed to what
reparsed OK) advances `consumed` to exactly those bytes.
`--mini-only` probes just the Mini-leg URLs and merges them into state/changed/stale
without touching other entries, report.json, history or best_share.
"""
import argparse, datetime, fcntl, json, os, re, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import probe

QUARANTINE = {"150042"}
MIN_OK_RATIO = 0.90          # fail closed below 90% of the best reachable share ever seen
MAX_UNIVERSE_AGE_H = 72      # a universe that stopped refreshing is an exception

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

def mini_leg(P, state, urls):
    """URLs for the Mini: listed readable-from-mini by unreadable.py, or ever read that way.
    The state flag is sticky because unreadable.py drops URLs once they have a state entry."""
    listed = {r["url"] for r in load(P("unreadable.json"), []) if r.get("status") == "readable-from-mini"}
    return {u for u in urls if u in listed or state["urls"].get(u, {}).get("mini_leg")}

def probe_mini(state, urls):
    return probe.run_mini(urls, {u: state["urls"].get(u, {}).get("method") for u in urls})

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".", help="holds universe.json, state.json, outputs")
    ap.add_argument("--worker", default="https://hl-probe.barkleesanders.workers.dev/probe")
    ap.add_argument("--ack")
    ap.add_argument("--mini-only", action="store_true")
    a = ap.parse_args()
    P = lambda n: os.path.join(a.dir, n)
    lock = open(P("detect.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX if a.ack else fcntl.LOCK_EX | fcntl.LOCK_NB)  # an ack waits its turn
    state = load(P("state.json"), {"urls": {}, "best_share": 0})
    if a.ack:
        for e in load(a.ack, []):
            # the date of the bytes now published: what a later same-URL update must not be older than
            s = state["urls"][e["url"]]
            s["consumed"] = fp(e)
            if not differs(s["consumed"], s["seen"]) and s.get("updated_on"): s["consumed_updated_on"] = s["updated_on"]
        save(P("state.json"), state); return 0
    uni = {c: v for c, v in load(P("universe.json"), {}).items() if c not in QUARANTINE}
    if not uni: raise SystemExit("empty universe")
    urls = sorted({v["url"] for v in uni.values()})
    leg = mini_leg(P, state, urls)
    if a.mini_only: urls = sorted(leg)
    t0 = time.time()
    rows = {r["url"]: r for r in (probe_mini(state, urls) if a.mini_only else probe.run_worker(urls, a.worker, 60))}
    t_worker = time.time() - t0
    shard_failed = sum((r.get("error") or "").startswith("shard:") for r in rows.values())
    rescue = [] if a.mini_only else [u for u in urls if not ok(rows[u]) and rows[u].get("status") not in (404, 410)]
    rescued = 0
    for r in probe.run_direct(rescue, 128):
        if ok(r): rows[r["url"]] = r; rescued += 1
    sent = sorted(leg) if a.mini_only else [u for u in sorted(leg) if not ok(rows[u])]
    if not a.mini_only:
        for r in probe_mini(state, sent):
            if ok(r) or r.get("status") in (404, 410): rows[r["url"]] = r
    via_mini = {u for u in urls if rows[u].get("method") and ok(rows[u])}
    good = [u for u in urls if ok(rows[u])]
    report = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
              "ccns": len(uni), "urls": len(urls), "reachable": len(good), "rescued_direct": rescued,
              "gone": sum(rows[u].get("status") in (404, 410) for u in urls),
              "mini_leg": len(leg), "mini_sent": len(sent), "mini_read": len(via_mini),
              "mini_failed": [u for u in sent if u not in via_mini],
              "worker_pass_s": round(t_worker, 1), "worker_failed_urls": shard_failed, "wall_s": round(time.time() - t0, 1)}
    share = len(good) / len(urls)
    out_report = P("mini-report.json" if a.mini_only else "report.json")
    if not good or (not a.mini_only and share < MIN_OK_RATIO * state["best_share"]):
        report["exception"] = f"reachable {share:.0%} < {MIN_OK_RATIO:.0%} of best {state['best_share']:.0%}; state not advanced"
        save(out_report, report); print(json.dumps(report)); return 2
    # confirm: refetch each candidate twice; bytes that differ between two back-to-back
    # fetches are volatile (dynamic page), not a hospital update
    cand = [u for u in good if u in state["urls"] and differs(state["urls"][u]["consumed"], fp(rows[u]))]
    volatile = set()
    if cand:
        pairs = []
        for some, fetch in (([u for u in cand if u not in via_mini], lambda s: probe.run_direct(s, 16)),
                            ([u for u in cand if u in via_mini], lambda s: probe_mini(state, s))):
            if some: pairs += zip(fetch(some), fetch(some))
        for p, q in pairs:
            # head bytes that differ between two back-to-back fetches: dynamic page.
            # A new size that both fetches agree on is still a real change.
            u = p["url"]
            if ok(p) and ok(q) and differs(fp(p), fp(q)):
                resized = p.get("total") is not None and p["total"] == q.get("total") != state["urls"][u]["consumed"]["total"]
                if not resized: volatile.add(u)
    rc = 0
    if time.time() - os.path.getmtime(P("universe.json")) > MAX_UNIVERSE_AGE_H * 3600:
        report["exception"] = f"universe.json not refreshed in over {MAX_UNIVERSE_AGE_H}h"; rc = 2
    if shard_failed > 0.05 * len(urls):   # bad token / Worker down: rescue hid it, so say so
        report["exception"] = f"Worker lane failed for {shard_failed}/{len(urls)} URLs"; rc = 2
    if sent and not via_mini:   # Mini away or ssh broken: those URLs went unchecked
        report["exception"] = f"Mini leg read 0 of {len(sent)} URLs"; rc = 2
    ccns = {}
    for c, v in uni.items(): ccns.setdefault(v["url"], []).append(c)
    baseline = 0; stale = []
    for u in good:
        now = fp(rows[u]); s = state["urls"].get(u)
        if s is None:
            state["urls"][u] = {"consumed": now, "seen": now, "updated_on": rows[u].get("updated_on"),
                                "consumed_updated_on": rows[u].get("updated_on")}; baseline += 1
        elif u not in volatile:
            # entries from before this field: while nothing is pending, updated_on still dates the consumed bytes
            if not differs(s["consumed"], s["seen"]) and not s.get("consumed_updated_on"):
                s["consumed_updated_on"] = s.get("updated_on")
            s["seen"] = now; s["updated_on"] = rows[u].get("updated_on")
            # an unreadable date is not final: fill it the first time these same bytes show one
            if not differs(s["consumed"], now) and not s.get("consumed_updated_on"):
                s["consumed_updated_on"] = s["updated_on"]
        if u in via_mini: state["urls"][u].update(mini_leg=True, method=rows[u]["method"])
        live = day(rows[u].get("updated_on"))
        for c in ccns[u]:
            # what we hold: the file's own declared date, else the day we fetched it
            have = day(uni[c].get("source_updated")) or day((uni[c].get("fetched_at") or "")[:10])
            if uni[c].get("published") and live and have and live > have and live <= datetime.date.today():
                stale.append({"ccn": c, "url": u, "ours": str(have), "live_updated_on": str(live)})
    # from state, not from today's fetches: an unacked change survives a bad day
    out = [{"url": u, "ccns": sorted(ccns[u]), **s["seen"], "updated_on": s.get("updated_on")}
           for u, s in state["urls"].items() if u in ccns and differs(s["consumed"], s["seen"])]
    if a.mini_only:   # replace only what this pass looked at
        out = [e for e in load(P("changed.json"), []) if e["url"] not in leg] + [e for e in out if e["url"] in leg]
        checked = {c for u in good for c in ccns[u]}
        stale = [e for e in load(P("stale.json"), []) if e["ccn"] not in checked] + stale
    changed = len(out)
    report.update(baselined=baseline, changed=changed, volatile=len(volatile), stale_vs_published=len(stale))
    if not a.mini_only: state["best_share"] = max(state["best_share"], share)
    save(P("changed.json"), out); save(P("stale.json"), stale); save(P("state.json"), state); save(out_report, report)
    if a.mini_only:
        print(json.dumps(report)); return rc
    with open(P("history.jsonl"), "a") as f: f.write(json.dumps(report) + "\n")
    print(json.dumps(report)); return rc

if __name__ == "__main__":
    sys.exit(main())
