#!/usr/bin/env python3
"""Weekly counts refresh: what changes a record, what holds a run, resume, publish order."""
import json, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import counts_refresh as c

never = lambda ccn, url: False
ok = lambda u: {"url": u, "status": 206, "total": 10, "verdict": "ok", "at": "2027-01-03T12:00:00Z"}
gone = lambda u: {"url": u, "status": 404, "verdict": "gone", "at": "2027-01-03T12:00:00Z"}
unk = lambda u: {"url": u, "status": 403, "verdict": "unknown", "at": "2027-01-03T12:00:00Z"}


def rec(ccn, live=True, **kw):
    r = {"ccn": ccn, "name": "H" + ccn, "city": "c", "state": "CA", "type": "Acute Care Hospitals",
         "required": True, "has_live_mrf": live}
    if live:
        r.update(mrf_url=f"https://x/{ccn}", mrf_format="csv", mrf_bytes=5, mrf_status=200,
                 mrf_verified="2026-10-18T00:00:00Z", mrf_source="tpafs-seed")
    r.update(kw)
    return r


def apply(recs, answers, seeds=None, denied=never):
    return c.apply_probe(recs, seeds or {}, {a["url"]: a for a in answers}, denied, "now")


u = "https://x/000001"
assert apply([rec("000001")], [ok(u)])[0]["mrf_verified"] == "2027-01-03T12:00:00Z"
assert apply([rec("000001")], [unk(u)])[0] == rec("000001"), "403 must not change a record"
assert apply([rec("000001")], [])[0] == rec("000001"), "unprobed must not change a record"
dead = apply([rec("000001")], [gone(u)])[0]
assert dead["has_live_mrf"] is False and not any(k in dead for k in c.MRF_KEYS)
other = {"000001": [("https://x/new", "json")]}
assert apply([rec("000001")], [unk(u), ok("https://x/new")], other)[0] == rec("000001"), "unjudged live file is kept"
assert apply([rec("000001")], [gone(u), ok("https://x/new")], other)[0]["mrf_url"] == "https://x/new"
assert apply([rec("000001")], [gone(u), unk("https://x/new")], other)[0] == rec("000001"), "one unknown keeps it"
assert apply([rec("000001", False)], [ok("https://x/new")], other)[0]["has_live_mrf"] is True
assert apply([rec("000001", False)], [ok("https://x/new")], other, lambda ccn, url: True)[0]["has_live_mrf"] is False
assert apply([rec("150042")], [gone("https://x/150042")])[0] == rec("150042"), "quarantined CCN untouched"

# a denied live file is another hospital's: it never stays counted, whatever the other candidates say
wrong = lambda ccn, url: url == u
for answers, seeds in (([], None), ([unk("https://x/new")], other), ([gone("https://x/new")], other)):
    got = apply([rec("000001")], answers, seeds, wrong)[0]
    assert got["has_live_mrf"] is False and not any(k in got for k in c.MRF_KEYS), "denied live file still counted"
assert apply([rec("000001")], [ok("https://x/new")], other, wrong)[0]["mrf_url"] == "https://x/new"
assert apply([rec("150042")], [], None, lambda ccn, url: True)[0] == rec("150042"), "quarantine beats the deny list"

# the probe follows redirects; 403/429/timeouts are never "gone"
import threading, http.server
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code, loc = {"/moved": (301, "/file"), "/moved-dead": (301, "/nothing"), "/file": (206, None),
                     "/blocked": (403, None), "/slow-down": (429, None)}.get(self.path, (404, None))
        self.send_response(code)
        if loc:
            self.send_header("Location", loc)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"a,")
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["no_proxy"] = "127.0.0.1"
for path, want in (("/moved", "ok"), ("/moved-dead", "gone"), ("/blocked", "unknown"), ("/slow-down", "unknown")):
    got = c.verdict(c.probe.one(f"http://127.0.0.1:{srv.server_port}{path}"))
    assert got == want, (path, got)
srv.shutdown()

# two vantage points must agree before a file counts as gone
r = lambda s, **kw: dict({"url": u, "status": s}, **kw)
assert c.verdict(c.settle(u, [r(404), r(403)])) == "unknown"
assert c.verdict(c.settle(u, [r(404), r(None)])) == "unknown"
assert c.verdict(c.settle(u, [r(404), r(410)])) == "gone"
assert c.verdict(c.settle(u, [r(403), r(200)])) == "ok"
assert c.verdict(r(200, html=True)) == "unknown"

# resume: a second pass asks only for what the checkpoint lacks
d = tempfile.mkdtemp(); ck = os.path.join(d, "probe.jsonl")
urls = [f"https://y/{i}" for i in range(c.CHUNK + 3)]
asked = []
def fetch(chunk):
    if asked:
        raise KeyboardInterrupt            # killed during the second chunk
    asked.extend(chunk)
    return [{"url": x, "status": 200} for x in chunk]
try:
    c.probe_all(urls, ck, fetch)
except KeyboardInterrupt:
    pass
with open(ck, "a") as f:
    f.write('{"url": "https://y/torn')     # a torn last line
again = []
got = c.probe_all(urls, ck, lambda chunk: again.extend(chunk) or [{"url": x, "status": 200} for x in chunk])
assert len(got) == len(urls) and again == urls[c.CHUNK:], len(again)


import follow_main
assert follow_main.layout("probe", "scripts/validate_site_data.py") == "validate_site_data.py", "the deployed gate must follow main"


class R2:
    def __init__(self, objs, held=False, fail=None):
        self.objs, self.held, self.fail, self.puts, self.released = dict(objs), held, fail, [], 0
    def lock(self, action, owner, ttl=900):
        if action == "release":
            self.released += 1
        return not self.held
    def guard_fetch(self, key): return self.objs.get(key), "e"
    def get_sha256(self, key): return c.sha(self.objs[key])
    def main(self, argv):
        if argv[0] == "--guard-check":
            return 0
        for local, key in zip(argv[::2], argv[1::2]):
            if key == self.fail:
                return 1
            self.objs[key] = c.read(local); self.puts.append(key)
        return 0


def live(n=200):
    recs = [rec(f"{i:06d}") for i in range(1, n + 1)]
    entries = [{"ccn": "000001", "n": 5}]
    now = "2026-12-29T01:00:00Z"
    hosp, index = c.dumps(recs), c.dumps({"hospitals": entries})
    summ = c.dumps(c.summarize(recs, {"generated_at": now}, entries, now))
    manifest = json.dumps({"generated_at": now, "summary": {"compliant": n}, "artifacts": {
        k: {"sha256": c.sha(b), "bytes": len(b)} for k, b in ((c.HOSP, hosp), (c.SUMMARY, summ), (c.INDEX, index))}}).encode()
    return recs, {c.HOSP: hosp, c.SUMMARY: summ, c.MANIFEST: manifest, c.INDEX: index}


def go(r2, answers, is_live=True, accept=None):
    run = go.run = tempfile.mkdtemp()
    c.validate = lambda run, files, index: [
        (os.makedirs(os.path.dirname(os.path.join(run, "tree", k)), exist_ok=True),
         c.write(os.path.join(run, "tree", k), b)) for k, b in files.items()]
    return c.publish(run, {}, {a["url"]: a for a in answers}, never, is_live, r2, accept)


def refused(r2, answers):
    try:
        go(r2, answers)
    except ValueError as e:
        return str(e)
    raise AssertionError("run was not held")


recs, objs = live()
good = [ok(h["mrf_url"]) for h in recs]
r2 = R2(objs)
assert go(r2, good) == 0 and r2.puts == [c.HOSP, c.SUMMARY, c.MANIFEST] and r2.released == 1, r2.puts
m = json.loads(r2.objs[c.MANIFEST])
assert m["artifacts"][c.HOSP]["sha256"] == c.sha(r2.objs[c.HOSP]) and m["producer"] == "hl-counts-oracle"
assert r2.objs[c.INDEX] == objs[c.INDEX], "the price index is never written"

r2 = R2(objs); assert go(r2, good, False) == 0 and not r2.puts, "dry run uploads nothing"
r2 = R2(objs, held=True); assert "lock" in refused(r2, good) and not r2.puts
r2 = R2(objs); assert "transport" in refused(r2, [unk(h["mrf_url"]) for h in recs]) and not r2.puts
many = good[10:] + [gone(h["mrf_url"]) for h in recs[:10]]
r2 = R2(objs); assert "held for a person" in refused(r2, many) and not r2.puts and r2.released == 1
assert json.load(open(os.path.join(go.run, "report.json")))["turned_dead"] == [h["ccn"] for h in recs[:10]]
r2 = R2(objs)
try:
    go(r2, many, accept=191)
    raise AssertionError("below the reviewed count")
except c.Held:
    assert not r2.puts
r2 = R2(objs); assert go(r2, many, accept=190) == 0 and r2.puts[-1] == c.MANIFEST
r2 = R2(objs, fail=c.SUMMARY); assert "INCOMPLETE" in refused(r2, good) and c.MANIFEST not in r2.puts
bad = dict(objs, **{c.SUMMARY: c.dumps(dict(json.loads(objs[c.SUMMARY]), compliant=1))})
r2 = R2(bad); assert "reproduce" in refused(r2, good) and not r2.puts
bad = dict(objs, **{c.INDEX: c.dumps({"hospitals": []})})
r2 = R2(bad); refused(r2, good); assert not r2.puts
print("ok")
