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


allow = lambda rec, url: None


def apply(recs, answers, seeds=None, denied=never, judge=allow, refused=None):
    return c.apply_probe(recs, seeds or {}, {a["url"]: a for a in answers}, denied, "now", judge, refused)


u = "https://x/000001"
assert apply([rec("000001")], [ok(u)])[0]["mrf_verified"] == "2027-01-03T12:00:00Z"
assert apply([rec("000001")], [unk(u)])[0] == rec("000001"), "403 must not change a record"
assert apply([rec("000001")], [])[0] == rec("000001"), "unprobed must not change a record"
dead = apply([rec("000001")], [gone(u)])[0]
assert dead["has_live_mrf"] is False and not any(k in dead for k in c.MRF_KEYS)
other = {"000001": [("https://x/new", "json")]}
assert apply([rec("000001")], [unk(u), ok("https://x/new")], other)[0] == rec("000001"), "unjudged live file is kept"
assert apply([rec("000001")], [gone(u), ok("https://x/new")], other)[0]["mrf_url"] == "https://x/new"
assert apply([rec("000001")], [gone(u), unk("https://x/new")], other)[0]["has_live_mrf"] is False, \
    "a dead link is not held up by an alternative that cannot be judged"
assert apply([rec("000001", False)], [ok("https://x/new")], other, judge=lambda r, url: "no")[0] == rec("000001", False)
assert c.apply_probe([rec("000001", False)], other, {"https://x/new": ok("https://x/new")}, never, "now")[0]["has_live_mrf"] \
    is False, "with no gate given, nothing is swapped in"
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

# a published page's source is a candidate, last, and still judged; an unreadable site stops the count
pages = {"000001": "https://x.org/page.csv", "000002": "https://x.org/seeded", "000003": "", "000004": c.SITE + "/x",
         "000005": "https://x.org/e", "000006": "https://x.org/f", "000007": "https://x.org/g", "000008": "https://x.org/h",
         "000009": "https://x.org/i", "000010": "https://x.org/j"}
entries = [{"ccn": k, "n": 3} for k in pages] + [{"ccn": "000099", "n": 0}]
table = {"000001": [("https://x.org/old", "json")], "000002": [("https://x.org/seeded", "csv")]}
got = c.add_page_sources(table, entries, pages.__getitem__)
assert got["000001"] == [("https://x.org/old", "json"), ("https://x.org/page.csv", "csv")], got["000001"]
assert got["000002"] == table["000002"] and "000003" not in got and "000004" not in got and "000099" not in got
assert table["000001"] == [("https://x.org/old", "json")], "the seed table passed in is not changed"
missing = rec("000001", False)
assert apply([missing], [ok("https://x.org/page.csv")], got)[0]["mrf_url"] == "https://x.org/page.csv"
assert apply([missing], [ok("https://x.org/page.csv")], got, judge=lambda r, u: "no")[0] == missing
for bad in ("http://127.0.0.1:8899/mrf.json", "http://localhost/x", "http://10.0.0.5/x", "http://[::1]/x",
            "https://web.archive.org/web/1/https://h.org/a.csv", c.SITE + "/x", "ftp://h.org/a", "http://[bad", "httpfoo"):
    assert not c.public_source(bad), bad
assert c.public_source("https://www.h.org/a.csv") and c.public_source("http://h.org/a.csv")
c.SOURCES_DEADLINE_S, was = -1, c.SOURCES_DEADLINE_S
try:
    c.add_page_sources(table, entries, pages.__getitem__)
    raise SystemExit("counted although the site never answered in time")
except ValueError:
    pass
c.SOURCES_DEADLINE_S = was
try:
    c.add_page_sources(table, entries, lambda ccn: "")
    raise SystemExit("counted although no page gave a source")
except ValueError:
    pass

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
threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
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


# the 161364 shape: the live link is another hospital's by name and denied, the seed is a third file naming
# "JEFFERSON COUNTY HOSPITAL" for "JEFFERSON COUNTY HEALTH CENTER". The real gate reads the real header.
import io, tarfile
FILES = {"/theirs": b"hospital_name,last_updated_on,hospital_address\nJEFFERSON COUNTY HOSPITAL,2026-01-01,"
                    b"\"1 Main St, Waurika, OK 73573\"\n",
         "/ours": b"hospital_name,last_updated_on,hospital_address\nJefferson County Health Center,2026-01-01,"
                  b"\"2000 S Main St, Fairfield, IA 52556\"\n"}
class F(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/to-denied":
            self.send_response(302); self.send_header("Location", "/theirs"); self.end_headers()
            return
        body = FILES.get(self.path)
        self.send_response(200 if body else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), F)
threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
base_url = f"http://127.0.0.1:{srv.server_port}"
d = tempfile.mkdtemp()
def bundle(name, holds=b"999999 held\n"):
    path = os.path.join(d, name)
    with tarfile.open(path, "w:gz") as tf:
        for member, data in (("hl-fleet/adjudicated_holds.txt", holds),
                             ("hl-fleet/verdicts/d1_verdicts_b1.tsv", b"ccn\turl\tverdict\tdetail\n999999\tx\tREJECT\t\n")):
            info = tarfile.TarInfo(member); info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path
jeff = rec("161364", name="JEFFERSON COUNTY HEALTH CENTER", city="FAIRFIELD", state="IA", zip="52556")
old, theirs, ours = jeff["mrf_url"], base_url + "/theirs", base_url + "/ours"
jdeny = lambda ccn, url: url == old
judge = c.make_judge(bundle("state.tar.gz"), jdeny)
assert "identity mismatch" in judge(jeff, theirs), judge(jeff, theirs)
assert judge(jeff, ours) is None, judge(jeff, ours)
assert judge(jeff, base_url + "/missing"), "an unreadable file cannot be judged, so no swap"
assert "redirect" in c.make_judge(bundle("s2.tar.gz"), lambda ccn, url: url == theirs)(jeff, base_url + "/to-denied")
assert "hold" in c.make_judge(bundle("s3.tar.gz", b"161364 held\n"), never)(jeff, ours)
for broken in (os.path.join(d, "absent"), bundle("s4.tar.gz", b"# empty\n")):
    assert "cannot judge" in c.make_judge(broken, never)(jeff, ours), "no hold list, no swap"

def swap(url, deny, live_rec=jeff, answers=()):
    seeds, ans, refused = {"161364": [(url, "csv")]}, {a["url"]: a for a in [ok(url), *answers]}, []
    asked = c.judge_swaps([live_rec], seeds, ans, deny, judge)
    got = c.apply_probe([live_rec], seeds, ans, deny, "now", lambda r, x: asked.get((r["ccn"], x), "not read"), refused)
    return got[0], refused
got, refused = swap(theirs, jdeny)                       # denied live link, wrong replacement: not counted
assert got["has_live_mrf"] is False and "mrf_url" not in got and len(refused) == 1, got
got, refused = swap(theirs, never, answers=[gone(old)])  # dead live link, wrong replacement: not counted
assert got["has_live_mrf"] is False and "mrf_url" not in got and len(refused) == 1, got
got, refused = swap(ours, jdeny)                         # the hospital's own file: swapped
assert got["mrf_url"] == ours and got["has_live_mrf"] and not refused, (got, refused)
got, refused = swap(theirs, never, answers=[ok(old)])    # a live link that answers is never judged or moved
assert got["mrf_url"] == old and not refused, got
srv.shutdown()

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
    return c.publish(run, {}, {a["url"]: a for a in answers}, never, is_live, r2, accept, allow)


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
# the run's report carries how many links were refused
recs2, objs2 = live()
r2 = R2(objs2); run = tempfile.mkdtemp()
seeds = {"000001": [("https://x/new", "csv")]}
answers = {a["url"]: a for a in [ok(h["mrf_url"]) for h in recs2[1:]] + [gone(recs2[0]["mrf_url"]), ok("https://x/new")]}
assert c.publish(run, seeds, answers, never, False, r2, None, lambda r, url: "identity mismatch") == 0
got = json.load(open(os.path.join(run, "report.json")))
assert got["swaps_refused"]["links"] == 1 == got["swaps_refused"]["hospitals"] and got["swaps_accepted"] == 0, got
assert got["turned_dead"] == ["000001"]
# beside a running consumer: its in-flight file is no error, the publish waits for its lock
import subprocess
d = tempfile.mkdtemp(); lock, inflight = os.path.join(d, "consume.lock"), os.path.join(d, "cloud_inflight.json")
batch = subprocess.Popen(
    [sys.executable, "-c", "import fcntl, os, sys, time\nf = open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX)\n"
     "open(sys.argv[2], 'w').close(); print('locked', flush=True); sys.stdin.read(1); os.remove(sys.argv[2])", lock, inflight],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
batch.stdout.readline(); seen = []
real_flock = c.consume.fcntl.flock
def flock(f, op):
    assert os.path.exists(inflight) and not seen, "published beside the batch"
    batch.stdin.write(b"x"); batch.stdin.flush()      # the batch ends only now that the publish waits for it
    return real_flock(f, op)
c.consume.fcntl.flock = flock
try: assert c.publish_when_idle(inflight, lambda: seen.append(batch.poll()) or 0, 30, lock) == 0 and len(seen) == 1
finally: c.consume.fcntl.flock = real_flock
batch.wait()
# an in-flight file nobody is working on is an interrupted publish: nothing runs
open(inflight, "w").close()
try: c.publish_when_idle(inflight, lambda: seen.append("ran"), 5, lock); raise AssertionError("ran over an interrupted publish")
except ValueError: pass
os.remove(inflight)
# a consumer that never ends: a stated failure, not a hang
import fcntl
with open(lock, "w") as held:
    fcntl.flock(held, fcntl.LOCK_EX)
    try: c.publish_when_idle(inflight, lambda: seen.append("ran"), 1, lock); raise AssertionError("ran beside the consumer")
    except TimeoutError: pass
assert len(seen) == 1
print("ok")
