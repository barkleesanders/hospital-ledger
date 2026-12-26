#!/usr/bin/env python3
"""Full-universe MRF change detection: one ranged GET (first 4 KiB) per unique URL.

Fingerprint = (total size, etag, last-modified, sha256 of head bytes). Lanes:
  --lane direct   fetch from this machine
  --lane worker   POST shards to the hl-probe Worker (--worker URL, token in $HL_PROBE_TOKEN)
Input: JSON {ccn: {url, source_updated}}. Output: JSONL, one row per unique URL.
"""
import argparse, hashlib, json, os, re, sys, threading, time, urllib.parse, urllib.request, urllib.error, http.client
from concurrent.futures import ThreadPoolExecutor

# same UA the parser uses (scripts/mrf_parse.py); hospital CDNs 403 bot agents
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
HEAD_BYTES = 4096
DATE_RE = re.compile(r'last_updated_on["\s,:]*(?:[^\n]*\n[^\n]*?)??\s*"?(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})', re.I)

def updated_on(head: bytes):
    t = head.decode("utf-8", "replace")
    m = re.search(r'"last_updated_on"\s*:\s*"([^"]{6,20})"', t)
    if m: return m.group(1)
    lines = t.lstrip("\ufeff").splitlines()          # CMS CSV: header row, value row
    if len(lines) >= 2:
        import csv
        h, v = next(csv.reader([lines[0]]), []), next(csv.reader([lines[1]]), [])
        for i, k in enumerate(h):
            if k.strip().lower() == "last_updated_on" and i < len(v): return v[i].strip() or None
    return None

def one(url, timeout=25):
    t0 = time.time(); r = {"url": url}
    try:
        req = urllib.request.Request(url.replace(" ", "%20"), headers={"User-Agent": UA, "Range": f"bytes=0-{HEAD_BYTES-1}", "Accept": "*/*"})
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            r.update(status=e.code); return r
        with resp:
            head = resp.read(HEAD_BYTES)
            cr = resp.headers.get("content-range", "")
            total = cr.rsplit("/", 1)[1] if "/" in cr else resp.headers.get("content-length")
            r.update(status=resp.status, total=int(total) if total and total.isdigit() else None,
                     etag=resp.headers.get("etag"), last_modified=resp.headers.get("last-modified"),
                     ctype=resp.headers.get("content-type"), head_sha=hashlib.sha256(head).hexdigest(),
                     updated_on=updated_on(head), html=head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")))
    except Exception as e:
        r.update(status=None, error=f"{type(e).__name__}: {e}"[:160])
    finally:
        r["ms"] = int((time.time() - t0) * 1000)
    return r

def run_direct(urls, conc, per_host=4):
    sems, lock = {}, threading.Lock()
    def go(u):
        h = urllib.parse.urlparse(u).hostname or ""
        with lock: s = sems.setdefault(h, threading.Semaphore(per_host))
        with s: return one(u)
    with ThreadPoolExecutor(conc) as ex: return list(ex.map(go, urls))

def run_worker(urls, worker, conc, shard=20):
    tok = os.environ["HL_PROBE_TOKEN"]
    # round-robin across hosts so one slow hospital chain does not fill a shard
    urls = sorted(urls, key=lambda u: hashlib.sha1(u.encode()).hexdigest())
    shards = [urls[i:i+shard] for i in range(0, len(urls), shard)]
    def go(s):
        for attempt in range(3):
            try:
                req = urllib.request.Request(worker, data=json.dumps({"urls": s}).encode(), method="POST",
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "User-Agent": "hl-probe-client/1"})
                with urllib.request.urlopen(req, timeout=180) as resp:
                    rows = json.load(resp)["rows"]
                assert len(rows) == len(s)
                return rows
            except Exception as e:
                err = f"shard: {type(e).__name__}: {e}"[:160]
                time.sleep(2 * (attempt + 1))
        return [{"url": u, "status": None, "error": err} for u in s]
    with ThreadPoolExecutor(conc) as ex: return [r for rows in ex.map(go, shards) for r in rows]

def klass(r):
    s = r.get("status")
    if s in (200, 206): return "html" if r.get("html") else "ok"
    if s in (404, 410): return "gone"
    if s is None: return "transport"
    return "http_%dxx" % (s // 100)

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("universe"); ap.add_argument("--out", required=True)
    ap.add_argument("--lane", choices=["direct", "worker"], default="direct")
    ap.add_argument("--worker"); ap.add_argument("--conc", type=int, default=64)
    ap.add_argument("--sample", type=int, default=0)
    a = ap.parse_args()
    uni = json.load(open(a.universe))
    urls = sorted({v["url"] for v in uni.values() if v["url"].startswith("http")})
    if a.sample:  # deterministic slice, identical on every lane
        urls = sorted(urls, key=lambda u: hashlib.sha1(u.encode()).hexdigest())[:a.sample]
    t0 = time.time()
    rows = run_direct(urls, a.conc) if a.lane == "direct" else run_worker(urls, a.worker, a.conc)
    wall = time.time() - t0
    with open(a.out, "w") as f:
        for r in rows: f.write(json.dumps(r) + "\n")
    from collections import Counter
    print(json.dumps({"lane": a.lane, "urls": len(urls), "wall_s": round(wall, 1), "per_min": round(len(urls) / wall * 60),
                      "classes": Counter(map(klass, rows)), "updated_on_found": sum(1 for r in rows if r.get("updated_on"))}))
