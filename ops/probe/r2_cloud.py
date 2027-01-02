#!/usr/bin/env python3
"""r2_cloud — r2_put.py's command line, spoken to the hl-publish Worker instead of S3.

  r2_cloud.py <local> <key> [...]      upload (bulk first, index/meta last, stop at first failure)
  r2_cloud.py --get-file <key> <dest>  |  --get-sha256 <key>  |  --etag <key>
  r2_cloud.py --lock-acquire|--lock-refresh|--lock-release <owner> [--ttl N]

Env: HL_PUBLISH_URL, HL_PUBLISH_TOKEN; for live keys and totals HL_LOCK_OWNER and HL_CAS_FILE
(JSON {key: etag} read when the publish base was synced). Never deletes.
"""
import hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

PART = 40 * 1024 * 1024


def call(method, path, data=None, headers=None, timeout=900, tries=4, stream=False):
    url = os.environ["HL_PUBLISH_URL"].rstrip("/") + path
    h = {"Authorization": "Bearer " + os.environ["HL_PUBLISH_TOKEN"], "User-Agent": "hl-cloud/1", **(headers or {})}
    for i in range(tries):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method), timeout=timeout)
            if stream: return r
            with r: return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                return e.code, dict(e.headers), e.read()
        except OSError:
            if i == tries - 1: raise
        time.sleep(3 * (i + 1))


def q(key): return urllib.parse.quote(key, safe="/")


def get_file(key, dest):
    for i in range(3):
        r = call("GET", "/o/" + q(key), stream=True)
        if isinstance(r, tuple):
            print(f"GET {key} -> {r[0]}", file=sys.stderr); return False
        try:
            n = 0
            room_for(dest, int(r.headers["x-size"]))
            with r, open(dest + ".tmp", "wb") as f:
                for b in iter(lambda: r.read(1 << 20), b""):
                    f.write(b); n += len(b)
            if n == int(r.headers["x-size"]):
                os.replace(dest + ".tmp", dest)
                remember(key, r.headers["x-etag"]); return True
        except OSError:
            pass
        time.sleep(3)
    return False


def room_for(dest, size):
    """On the host that runs the consumer, a download stays inside the disk limit. Sandbox copies come without hl_disk.py."""
    try: import hl_disk
    except ImportError: return
    hl_disk.require(dest, size, f"a download of {size} bytes", wait=0)


def remember(key, tag):
    """Keep the etag of a compare-and-swap key as it was when this run read it."""
    path = os.environ.get("HL_CAS_FILE")
    if not path or key not in ("prices/index.json", "meta/manifest.json"): return
    try:
        with open(path) as f: cas = json.load(f)
    except FileNotFoundError: cas = {}
    cas.setdefault(key, tag)
    with open(path, "w") as f: json.dump(cas, f)


def get_sha256(key):
    r = call("GET", "/o/" + q(key), stream=True)
    if isinstance(r, tuple): return None
    h = hashlib.sha256()
    with r:
        for b in iter(lambda: r.read(1 << 20), b""): h.update(b)
    return h.hexdigest()


def etag(key):
    status, headers, _ = call("HEAD", "/o/" + q(key))
    if status == 404: return None
    if status != 200: raise RuntimeError(f"HEAD {key} -> {status}")
    return {k.lower(): v for k, v in headers.items()}["x-etag"]


def put(local, key):
    headers = {}
    if os.environ.get("HL_LOCK_OWNER"): headers["x-lock-owner"] = os.environ["HL_LOCK_OWNER"]
    cas = os.environ.get("HL_CAS_FILE")
    if cas and os.path.exists(cas):
        with open(cas) as f: tag = json.load(f).get(key)
        if tag: headers["x-if-match"] = tag
    size = os.path.getsize(local)
    if size <= PART:
        with open(local, "rb") as f: body = f.read()
        status, _, out = call("PUT", "/o/" + q(key), body, {**headers, "Content-Type": "application/octet-stream"})
    else:
        status, _, out = call("POST", "/mp/" + q(key), b"", headers)
        if status == 200:
            uid, parts = urllib.parse.quote(json.loads(out)["id"], safe=""), []
            with open(local, "rb") as f:
                for n, b in enumerate(iter(lambda: f.read(PART), b""), 1):
                    status, _, out = call("POST", f"/mp/{q(key)}?id={uid}&part={n}", b, {**headers, "Content-Type": "application/octet-stream"})
                    if status != 200: break
                    parts.append(json.loads(out))
            if status == 200:
                status, _, out = call("POST", f"/mp/{q(key)}?id={uid}", json.dumps(parts).encode(), {**headers, "Content-Type": "application/json"})
    print(f"{'ok  ' if status == 200 else 'FAIL'} PUT {key} ({size} B) -> {status}" + ("" if status == 200 else f" {out[:200]!r}"))
    return status == 200


def lock(action, owner, ttl=900):
    status, _, out = call("POST", f"/lock/{action}?owner={urllib.parse.quote(owner)}&ttl={ttl}", b"")
    print(f"lock {action}: {status} {out.decode()[:200]}")
    return status == 200 and json.loads(out).get("ok") is True


def guard_fetch(key):
    """(bytes, etag) of a live object, (None, None) when absent; anything else raises."""
    r = call("GET", "/o/" + q(key), stream=True)
    if isinstance(r, tuple):
        if r[0] == 404: return None, None
        raise RuntimeError(f"GET {key} -> {r[0]}")
    with r:
        body = r.read()
        if len(body) != int(r.headers["x-size"]): raise RuntimeError(f"GET {key}: truncated")
        return body, r.headers["x-etag"]


HEAD_BYTES = 65536                  # what hl_r2_guard.head_field searches before it parses the whole file


def guard_head(key):
    """guard_fetch for a caller that only reads a price file's header fields: the first bytes when `source_url`
    is in them, else the whole object. 2.0 GB per check became 13 MB for the 199 pages read this way (2026-12-31)."""
    r = call("GET", "/o/" + q(key), stream=True)
    if isinstance(r, tuple):
        if r[0] == 404: return None, None
        raise RuntimeError(f"GET {key} -> {r[0]}")
    with r:
        body = r.read(HEAD_BYTES)
        if re.search(rb'"source_url"\s*:\s*"(?:[^"\\]|\\.)*"', body): return body, r.headers["x-etag"]
    return guard_fetch(key)


guard_fetch.head = guard_head


def guard(pairs):
    """Same live-data guard as the Mini's r2_put; missing or unsure means refuse."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import hl_r2_guard
        if not any(hl_r2_guard.protected(k) for _, k in pairs): return True
        problems, _ = hl_r2_guard.check(pairs, guard_fetch, os.environ)
    except Exception as e:
        problems = [f"guard unavailable ({type(e).__name__}: {e})"]
    for p in problems: print(f"REFUSED by hl_r2_guard: {p}", file=sys.stderr)
    return not problems


def main(argv):
    check_only = argv[:1] == ["--guard-check"]
    if check_only: argv = argv[1:]
    if argv[:1] == ["--get-file"]: return 0 if get_file(argv[1], argv[2]) else 1
    if argv[:1] == ["--get-sha256"]:
        d = get_sha256(argv[1])
        if d: print(d)
        return 0 if d else 1
    if argv[:1] == ["--etag"]:
        print(etag(argv[1])); return 0
    if argv and argv[0].startswith("--lock-"):
        ttl = int(argv[argv.index("--ttl") + 1]) if "--ttl" in argv else 900
        return 0 if lock(argv[0][7:], argv[1], ttl) else 1
    if len(argv) < 2 or len(argv) % 2:
        print(__doc__, file=sys.stderr); return 2
    pairs = list(zip(argv[0::2], argv[1::2]))
    # price files first; the index and manifest must never describe a key that did not land
    order = lambda p: (p[1] == "meta/manifest.json", p[1].startswith("meta/") or p[1] == "prices/index.json", p[1] != "prices/index.json")
    cas = os.environ.get("HL_CAS_FILE")
    if cas and any(k == "prices/index.json" for _, k in pairs):
        with open(cas) as f: seen = json.load(f)
        moved = sorted(k for k, tag in seen.items() if etag(k) != tag)
        if moved or len(seen) != 2:
            print(f"live changed since the base was read ({moved or sorted(seen)}); nothing uploaded", file=sys.stderr)
            return 1
    if not guard(pairs): return 1
    if check_only: return 0
    for local, key in sorted(pairs, key=order):
        if not put(local, key):
            print("upload stopped; later keys were not uploaded", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
