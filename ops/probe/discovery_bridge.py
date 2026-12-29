#!/usr/bin/env python3
"""discovery_bridge — the off-VM weekly discovery's promotions reach the publisher's universe.

The discovery run (ops/hl-edge/offvm.sh, hl-discovery.timer) writes its promotions into its own
database, which nothing on the publish path read (2026-12-29: 186 promotions, none seen). This reads
that database and, for each CCN's newest promoted URL:

  CCN not on the site and not in the universe   the URL is added (from="discovery") so the detector watches it
  CCN on the site or already in the universe    never written into the universe: the publisher's URL stands
                                                (identity_sweep reads the universe URL for a live page)

and, for every URL that differs from what the universe holds or whose CCN is not on the site, judges
the file's own header with the identity sweep (hl_source_identity + hl_admission). Only the gate's
own ACCEPT becomes a candidate in STATE/candidates.json. The consumer (cloud_consume) then fetches,
builds and publishes candidates through every gate a normal or restore run has; this file publishes nothing.

Fail closed: discovery data or the holds or deny list that cannot be read raises, and universe.py keeps
the previous universe and candidates.
"""
import datetime, gzip, json, os, shutil, sqlite3, sys, tarfile, tempfile, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import consume

DB = os.environ.get("HL_DISCOVERY_DB") or os.path.expanduser("~/.local/state/hl-discovery/out/hospital_ledger.db.gz")
BUNDLE = os.environ.get("HL_STATE_BUNDLE") or os.path.expanduser("~/.local/share/hl-cloud/state.tar.gz")
REGISTRY = "https://hospitalledger.com/data/hospitals.json"
SINCE = "promoted-2026-12-29"       # the first off-VM run; older promotions are already in the publisher's registry
QUARANTINE = {"150042"}
REJUDGE_DAYS = 7


def promotions(path):
    """{ccn: [url, ...]} of off-VM promotions, newest first. Raises when the database cannot be read."""
    with tempfile.TemporaryDirectory() as tmp:
        plain = os.path.join(tmp, "d.db")
        with gzip.open(path, "rb") as src, open(plain, "wb") as dst:
            shutil.copyfileobj(src, dst)
        db = sqlite3.connect(plain)
        try:
            rows = db.execute("select ccn, mrf_url from mrf_seed where mrf_url_status >= ? and mrf_url_status like 'promoted-%' "
                              "and mrf_url like 'http%' order by mrf_url_status desc, entry_date desc, mrf_url", (SINCE,)).fetchall()
        finally:
            db.close()
    out = {}
    for c, u in rows:
        out.setdefault(str(c), []).append(u)
    if not out:
        raise RuntimeError(f"no promotion at or after {SINCE} in {path}: not a discovery database")
    return out


def holds(path):
    with tarfile.open(path) as tf:
        text = tf.extractfile("hl-fleet/adjudicated_holds.txt").read().decode()
    out = {line.split()[0] for line in text.splitlines() if line.strip() and not line.startswith("#")}
    if not out:
        raise RuntimeError("empty holds file")
    return out


def deny_pairs():
    import cloud_consume
    pairs = cloud_consume.denied_pairs()
    if not pairs:
        raise RuntimeError("identity deny list unreadable or empty")
    return {(c, consume._norm(u)) for c, u in pairs}


def judge(ccn, url, registry):
    """(class, reason, size, head_sha): the identity sweep's verdict on the file's own header, and the
    detector's fingerprint of the same URL. Only class "ok" is the gate's ACCEPT."""
    import identity_sweep, probe
    row = identity_sweep.sweep_one(ccn, url, registry)
    if row["class"] != "ok":
        return row["class"], row.get("reason", ""), None, None
    head = probe.one(url)
    if not head.get("head_sha") or head.get("html"):
        return "unreachable", "no head on the second read", None, None
    return "ok", row.get("reason", ""), head.get("total"), head["head_sha"]


def declared(url):
    """The update date (ISO) the file at `url` declares in its first bytes, or "" when unreadable."""
    import detect, probe
    d = detect.day(probe.one(url).get("updated_on"))
    return str(d) if d else ""


def floor(entry, declared=declared):
    """The newest date the publisher's own URL is known to carry. A candidate older than it is held:
    a legacy live record states no date, so "not newer than live" cannot see this (CCN 141347,
    2026-12-29: a 2024 file replaced a page whose URL declared 2026)."""
    import detect
    days = [detect.day(str(entry.get("source_updated") or "")), detect.day(declared(entry["url"]))]
    # a date after today is a typo in the file; as a floor it would hold every later update
    return str(max((d for d in days if d and d <= datetime.date.today()), default=""))


def registry_rows():
    req = urllib.request.Request(REGISTRY, headers={"User-Agent": "hl-probe-client/1"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return {h["ccn"]: {k: h.get(k) for k in ("name", "city", "state", "zip")} for h in json.load(r)}


def load(path, default):
    try:
        with open(path) as f: return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj):
    with open(path + ".tmp", "w") as f: json.dump(obj, f)
    os.replace(path + ".tmp", path)


def merge(state, universe, published, db=None, bundle=None, registry=None, judge=judge, now=None, declared=declared):
    """Add unknown CCNs to `universe` in place, write STATE/candidates.json, return the counts."""
    now = now or time.time()
    found = promotions(db or DB)
    held, denied = holds(bundle or BUNDLE), deny_pairs()
    counts = dict.fromkeys(("promoted_ccns", "held_or_denied", "same_url", "entered_universe",
                            "kept_publisher_url", "candidates", "refused"), 0)
    counts["promoted_ccns"] = len(found)
    ask = []
    for c, urls in sorted(found.items()):
        urls = [u for u in urls if (c, consume._norm(u)) not in denied]
        if c in held or c in QUARANTINE or not urls:
            counts["held_or_denied"] += 1
            continue
        have = universe.get(c)
        if have and consume._norm(have["url"]) in {consume._norm(u) for u in urls}:
            if c in published:
                counts["same_url"] += 1
                continue
            url = have["url"]
        else:
            url = urls[0]
            if have or c in published:
                counts["kept_publisher_url"] += 1
            else:
                universe[c] = {"url": url, "source_updated": None, "fetched_at": None, "from": "discovery",
                               "published": False}
                counts["entered_universe"] += 1
        ask.append((c, url))
    registry = registry if registry is not None else registry_rows()
    cache = load(os.path.join(state, "discovery-verdicts.json"), {})
    fresh = lambda c, u: (v := cache.get(f"{c} {u}")) and now - v["at"] < REJUDGE_DAYS * 86400 and v["class"] != "unreachable"
    todo = [(c, u) for c, u in ask if not fresh(c, u)]
    with ThreadPoolExecutor(8) as ex:
        for (c, u), r in zip(todo, ex.map(lambda p: judge(p[0], p[1], registry.get(p[0])), todo)):
            cache[f"{c} {u}"] = {"class": r[0], "reason": r[1], "total": r[2], "head_sha": r[3], "at": now}
    candidates = []
    for c, u in ask:
        v = cache[f"{c} {u}"]
        if v["class"] == "ok":
            have = universe.get(c)
            older_than = floor(have, declared) if c in published and have and consume._norm(have["url"]) != consume._norm(u) else ""
            candidates.append({"ccn": c, "url": u, "total": v["total"], "head_sha": v["head_sha"], "published": c in published,
                               "floor": older_than})
        else:
            counts["refused"] += 1
    counts["candidates"] = len(candidates)
    counts["refused_by_class"] = {}
    for c, u in ask:
        k = cache[f"{c} {u}"]["class"]
        if k != "ok":
            counts["refused_by_class"][k] = counts["refused_by_class"].get(k, 0) + 1
    save(os.path.join(state, "discovery-verdicts.json"), cache)
    save(os.path.join(state, "candidates.json"), candidates)
    return counts
