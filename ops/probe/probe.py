#!/usr/bin/env python3
"""Full-universe MRF change detection: one ranged GET (first 4 KiB) per unique URL.

Fingerprint = (total size, etag, last-modified, sha256 of head bytes). Lanes:
  --lane direct   fetch from this machine
  --lane worker   POST shards to the hl-probe Worker (--worker URL, token in $HL_PROBE_TOKEN)
Input: JSON {ccn: {url, source_updated}}. Output: JSONL, one row per unique URL.
"""
import argparse, base64, hashlib, json, os, re, subprocess, sys, threading, time, urllib.parse, urllib.request, urllib.error, http.client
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

# The Mini leg: URLs that neither the Worker nor this host can read. The Mini only fetches
# the first bytes (curl, same three methods as unreadable.py); hashing and parsing happen
# here so a fingerprint means the same thing on every lane.
MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")
MINI_REMOTE = r'''
import base64, json, subprocess, sys, threading, urllib.parse
from concurrent.futures import ThreadPoolExecutor
C = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
M = {"curl-hl": ["-A", "Mozilla/5.0 (HL research)"], "curl-chrome": ["-A", C],
     "curl-http11-headers": ["-A", C, "--http1.1", "--compressed", "-H", "Accept: text/csv,application/json,*/*",
                             "-H", "Accept-Language: en-US,en;q=0.9"]}
N, WAIT = 4096, 25

def fetch(url, method):
    name, _, full = method.partition("/")   # "<name>/full": no Range header
    p = subprocess.Popen(["curl", "-sS", "-i", "--suppress-connect-headers", "-L", "-m", str(WAIT), *([] if full else ["-r", "0-%d" % (N - 1)]), *M[name], url],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    buf, status, hdr, body = b"", None, {}, False
    while not body or len(buf) < N:
        chunk = p.stdout.read1(65536)
        if not chunk: break
        buf += chunk
        while not body and buf.startswith(b"HTTP/") and b"\r\n\r\n" in buf:
            block, buf = buf.split(b"\r\n\r\n", 1)
            lines = block.decode("latin1").split("\r\n")
            status = int(lines[0].split()[1])
            hdr = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:])}
            body = not (100 <= status < 200 or (300 <= status < 400 and "location" in hdr))
    if len(buf) >= N:                     # enough bytes; a server ignoring Range must not stream the whole file
        p.kill(); p.wait(); rc = 0
    else:
        rc = p.wait()
    head = buf[:N]
    total = None
    cr = hdr.get("content-range", "")
    if not hdr.get("content-encoding"):   # a compressed length is not the file size
        t = cr.rsplit("/", 1)[1] if "/" in cr else (hdr.get("content-length") if status == 200 else "")
        total = int(t) if t and t.isdigit() else None
    # a truncated head would hash differently and look like a change: only whole heads count
    complete = len(head) == N or rc == 0 or (total is not None and len(head) == total)
    r = {"url": url, "status": status, "total": total, "etag": hdr.get("etag"), "method": method,
         "last_modified": hdr.get("last-modified"), "ctype": hdr.get("content-type"),
         "head": base64.b64encode(head).decode()}
    if status in (200, 206) and (not head or not complete):
        r.update(status=None, error="truncated head curl%d" % rc)
    return r

def good(r):
    head = base64.b64decode(r.get("head") or "").lstrip()[:15].lower()
    return (r["status"] in (200, 206) and not head.startswith((b"<!doctype", b"<html"))
            and not (r.get("ctype") or "").lower().startswith("text/html"))

sems, lock = {}, threading.Lock()
def one(job):
    url, prefer = job
    with lock: s = sems.setdefault(urllib.parse.urlparse(url).hostname, threading.Semaphore(3))
    with s:
        todo = ([prefer] if prefer else []) + [n for n in M if n != prefer]
        while todo:
            method = todo.pop(0)
            try: r = fetch(url.replace(" ", "%20"), method)
            except Exception as e: r = {"url": url, "status": None, "error": type(e).__name__}
            r["url"] = url
            if good(r) or r["status"] in (404, 410): break
            # some servers stall on a ranged reply but serve a plain GET
            if "/" not in method and str(r.get("error")).startswith("truncated"): todo.insert(0, method + "/full")
    return r

with ThreadPoolExecutor(24) as ex:
    print(json.dumps(list(ex.map(one, JOBS))))
'''

def mini_row(r):
    """Remote fetch result -> the same row shape as one()."""
    head = base64.b64decode(r.pop("head", "") or "")
    if r.get("status") in (200, 206):
        r.update(head_sha=hashlib.sha256(head).hexdigest(), updated_on=updated_on(head),
                 html=head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")))
    return r

def run_mini(urls, prefer=None):
    """One row per URL, in order. If the Mini is unreachable every row is an error row."""
    if not urls: return []
    jobs = [[u, (prefer or {}).get(u)] for u in urls]
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", MINI, "python3 -I -"],
                             input=f"import json\nJOBS = json.loads({json.dumps(jobs)!r})\n" + MINI_REMOTE,
                             capture_output=True, text=True, timeout=900, check=True).stdout
        rows = [mini_row(r) for r in json.loads(out)]
        assert [r["url"] for r in rows] == list(urls)
        return rows
    except Exception as e:
        return [{"url": u, "status": None, "error": f"mini: {type(e).__name__}: {e}"[:160]} for u in urls]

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
