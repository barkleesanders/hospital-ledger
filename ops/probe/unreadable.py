#!/usr/bin/env python3
"""Record URLs the detector has never been able to read as SKIPS, after 3 more methods.

The detector already tried the Worker and a direct fetch. This retries from the Mini's
network with three curl variants (first 4 KiB only) and writes unreadable.json. A skip is
a statement about our access on that date, never that a hospital or its file is gone.
"""
import json, os, subprocess, sys, datetime

S = os.environ.get("HL_PROBE_STATE") or os.path.expanduser("~/.local/state/hl-probe")
MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")
REMOTE = r'''
import json,subprocess,sys
from concurrent.futures import ThreadPoolExecutor
C="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
M=[("curl-hl",["-A","Mozilla/5.0 (HL research)"]),("curl-chrome",["-A",C]),
   ("curl-http11-headers",["-A",C,"--http1.1","--compressed","-H","Accept: text/csv,application/json,*/*","-H","Accept-Language: en-US,en;q=0.9"])]
def one(u):
    codes={}
    for name,extra in M:
        r=subprocess.run(["curl","-sS","-L","-m","25","-r","0-4095","--max-filesize","20000000","-o","-","-w","\n%{http_code} %{content_type}",*extra,u],capture_output=True,timeout=60)
        body,_,tail=r.stdout.rpartition(b"\n"); p=tail.decode("latin1").split(" ",1)
        code=p[0]; html="text/html" in (p[1] if len(p)>1 else "").lower() or b"<html" in body[:4096].lower()
        codes[name]=code+(" html" if html else "")+("" if r.returncode in (0,63) else " curl%d"%r.returncode)
        if code in ("200","206") and not html and body: return u,codes,True
    return u,codes,False
with ThreadPoolExecutor(24) as ex:
    print(json.dumps(list(ex.map(one,json.load(open(sys.argv[1]))))))
'''
def main():
    load = lambda n: json.load(open(os.path.join(S, n)))
    uni, state = load("universe.json"), load("state.json")["urls"]
    ccns = {}
    for c, v in uni.items():
        if c != "150042" and v["url"] not in state: ccns.setdefault(v["url"], []).append(c)
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", MINI]
    tmp = "/Volumes/Share/hl-fleet/consumer/unreadable-urls.json"
    subprocess.run(ssh + [f"cat > {tmp}"], input=json.dumps(sorted(ccns)), text=True, check=True)
    out = subprocess.run(ssh + [f"python3 -I - {tmp}"], input=REMOTE, capture_output=True, text=True, timeout=5400, check=True).stdout
    at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    rows = [{"url": u, "ccns": sorted(ccns[u]), "methods": m, "status": "readable-from-mini" if ok else "skipped-unreadable", "at": at}
            for u, m, ok in json.loads(out)]
    with open(os.path.join(S, "unreadable.json"), "w") as f: json.dump(rows, f)
    print(json.dumps({"urls": len(rows), "readable_from_mini": sum(r["status"] == "readable-from-mini" for r in rows),
                      "skipped": sum(r["status"] == "skipped-unreadable" for r in rows), "ccns": sum(len(r["ccns"]) for r in rows), "at": at}))
if __name__ == "__main__":
    sys.exit(main())
