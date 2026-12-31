"""hl_r2_guard — fail-closed preflight for writes to the live Hospital Ledger R2 objects.

r2_put.py calls check() before it uploads anything. A batch is refused, whole, when it
was built on an older copy of live than what R2 holds now, or would take data away:

  prices/<ccn>.json   older source_updated, or fewer rows (a drop of up to 30% is
                      allowed only with a strictly newer source_updated)
  prices/index.json   a CCN removed or zeroed, or an entry that does not match the
                      price file that will be live (the stale-base signature)
  meta/hospitals.json a CCN removed, or a CCN's mrf_verified going back in time
  meta/summary.json   older generated_at, or counts that disagree with what will be live
  meta/manifest.json  older generated_at, or hashes that will not match live

Identity (2026-12-27, CCN 070028): hl_identity_denylist.json beside this file names
(CCN, source file) pairs whose file is another hospital's (the file's own header says so).
No batch may leave such a pair live: a price file for that CCN built from that file is
refused, and so is an index that lists that CCN with rows while its price file is that
file. The list binds the CCN, the registry name and the source URL, so the hospital's own
file publishes normally. A missing or invalid list refuses every live write (fail closed).
There is no opt-out variable, and no variable that points the guard at another list
(HL_IDENTITY_DENYLIST was one until 2026-12-28: aimed at an empty list it let a denied pair
through). An empty list is invalid too. A pair leaves the list by a reviewed edit of the file.

HL_R2_BASE="key=sha256,..." (set by publish_mini) additionally requires live to still be
the exact base the caller built on.

Deliberate changes need an explicit opt-in, per run:
  HL_R2_ALLOW_TAKEDOWN=ccn,ccn      remove or zero these CCNs (index, hospitals, price file)
  HL_R2_ALLOW_ROW_DROP=ccn,ccn      fewer rows for these CCNs
  HL_R2_ALLOW_OLDER_SOURCE=ccn,ccn  older source_updated for these CCNs
  HL_R2_ALLOW_REGISTRY_REGRESSION=1 older registry probe stamps
"""
import datetime as dt
import hashlib
import json
import os
import re
from urllib.parse import unquote, urlsplit

INDEX, SUMMARY, HOSP, MANIFEST = ("prices/index.json", "meta/summary.json",
                                  "meta/hospitals.json", "meta/manifest.json")
PRICE_RE = re.compile(r"prices/([0-9A-Z]{6})\.json")
MIN_ROW_RATIO = 0.7
MAX_UNBACKED_CHANGES = 100


DENYLIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hl_identity_denylist.json")
_DENY_KEYS = {"ccn", "source_url", "registry_name", "file_name", "file_address", "reason", "decided"}


class DenylistError(ValueError):
    """The identity deny list is missing or invalid. Every live write must be refused."""


def _url(u):
    """A source URL as compared here: scheme and host lower-cased, path unquoted, query kept."""
    p = urlsplit(str(u or "").strip())
    return (p.scheme.lower(), p.netloc.lower(), unquote(p.path), p.query)


def load_denylist(path=None):
    """{ccn: [entry, ...]}. Strict: an entry that could never match, or that does not say which
    hospital the file names, is an error and not a silently ignored line."""
    path = path or DENYLIST
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as exc:
        raise DenylistError(f"cannot read identity deny list {path}: {exc}") from exc
    if not isinstance(doc, dict) or set(doc) != {"version", "entries"} or doc["version"] != 1 \
            or not isinstance(doc["entries"], list):
        raise DenylistError("identity deny list must be {\"version\": 1, \"entries\": [...]}")
    if not doc["entries"]:
        raise DenylistError("identity deny list has no entries: an empty list is a disabled check")
    out, seen = {}, set()
    for i, e in enumerate(doc["entries"]):
        if not isinstance(e, dict) or set(e) != _DENY_KEYS or not all(isinstance(v, str) for v in e.values()):
            raise DenylistError(f"entries[{i}]: needs exactly the string fields {sorted(_DENY_KEYS)}")
        if not re.fullmatch(r"[0-9A-Z]{6}", e["ccn"]):
            raise DenylistError(f"entries[{i}]: {e['ccn']!r} is not a CCN")
        if not re.match(r"^https?://\S+$", e["source_url"]):
            raise DenylistError(f"entries[{i}] ({e['ccn']}): source_url must be the exact http(s) file")
        for k in ("registry_name", "file_name", "reason", "decided"):
            if not e[k].strip():
                raise DenylistError(f"entries[{i}] ({e['ccn']}): {k} is empty")
        pair = (e["ccn"], _url(e["source_url"]))
        if pair in seen:
            raise DenylistError(f"entries[{i}]: duplicate pair for {e['ccn']}")
        seen.add(pair)
        out.setdefault(e["ccn"], []).append(e)
    return out


def head_field(body, key):
    """A top-level string field of a price file, read from its first bytes when it is there (the
    files run to 100 MB and the publisher writes the header fields first), else from a full parse."""
    m = re.search(rb'"' + key.encode() + rb'"\s*:\s*("(?:[^"\\]|\\.)*")', body[:65536])
    if m:
        return json.loads(m.group(1))
    return json.loads(body).get(key)


def _denied(deny, ccn, price_body):
    """The deny entry a price file for `ccn` falls under, or None."""
    if ccn not in deny or price_body is None:
        return None
    got = _url(head_field(price_body, "source_url"))
    return next((e for e in deny[ccn] if _url(e["source_url"]) == got), None)


def _deny_text(e):
    return (f"{e['ccn']} ({e['registry_name']}): its price file is built from {e['source_url']}, whose own "
            f"header names '{e['file_name']}' ({e['file_address'] or 'no address'}): another hospital's "
            "prices (hl_identity_denylist.json)")


def protected(key):
    return key.startswith("meta/") or key.startswith("prices/")


def _day(s):
    s = str(s or "").strip()
    for text, fmt in ((s[:10], "%Y-%m-%d"), (s.split(" ")[0], "%m/%d/%Y")):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _when(s):
    d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _sha(b):
    return hashlib.sha256(b).hexdigest()


def _by_ccn(rows, what):
    out = {r["ccn"]: r for r in rows}
    if len(out) != len(rows):
        raise ValueError(f"{what}: duplicate CCN")
    return out


def check(pairs, fetch, env):
    """pairs [(local_path, key)], fetch(key) -> (bytes, etag) or (None, None) when the
    object does not exist (any other failure must raise). Returns (problems, etags);
    etags are what live held when it was checked, for If-Match on the upload."""
    problems, etags, cache = [], {}, {}

    def allow(name):
        return set(env.get(name, "").replace(",", " ").split())

    takedown = allow("HL_R2_ALLOW_TAKEDOWN")
    row_drop = allow("HL_R2_ALLOW_ROW_DROP") | takedown
    older_source = allow("HL_R2_ALLOW_OLDER_SOURCE") | takedown

    head = getattr(fetch, "head", fetch)    # only the header fields are judged; a caller may read just those bytes

    def live(key):
        if key not in cache:
            cache[key] = fetch(key)
        return cache[key]

    batch = {}
    try:
        for local, key in pairs:
            if protected(key):
                with open(local, "rb") as f:
                    batch[key] = f.read()

        def after(key):                       # what R2 will hold once this batch lands
            return batch[key] if key in batch else live(key)[0]

        deny = load_denylist()          # always the list beside this file: no variable names another one
        for key, body in batch.items():
            m = PRICE_RE.fullmatch(key)
            if m and _denied(deny, m.group(1), body):
                problems.append("identity: " + _deny_text(_denied(deny, m.group(1), body)))
            elif key == INDEX:
                for row in json.loads(body)["hospitals"]:
                    c = row.get("ccn")
                    if c in deny and (row.get("n") or 0) > 0:
                        pk = f"prices/{c}.json"         # read, judged and dropped: never cached
                        hit = _denied(deny, c, batch[pk] if pk in batch else head(pk)[0])
                        if hit:
                            problems.append("identity: index would list " + _deny_text(hit))

        declared = dict(p.split("=", 1) for p in env.get("HL_R2_BASE", "").split(",") if p)
        for key, want in declared.items():
            body = live(key)[0]
            if key in batch and body is not None and _sha(body) not in (want, _sha(batch[key])):
                problems.append(f"{key}: live changed since this publish synced its base "
                                "(base is older than live)")

        for key, body in batch.items():
            old, etags[key] = live(key)
            if old is None or old == body:
                continue
            new, cur = json.loads(body), json.loads(old)
            m = PRICE_RE.fullmatch(key)
            if m:
                ccn = m.group(1)
                n, n0 = len(new.get("items") or []), len(cur.get("items") or [])
                d, d0 = _day(new.get("source_updated")), _day(cur.get("source_updated"))
                if d0 and (d is None or d < d0) and ccn not in older_source:
                    problems.append(f"{ccn}: source_updated would go back "
                                    f"{cur.get('source_updated')} -> {new.get('source_updated')}")
                newer = d is not None and (d0 is None or d > d0)  # undated live + dated file
                if n < n0 and ccn not in row_drop and not (newer and n >= MIN_ROW_RATIO * n0):
                    problems.append(f"{ccn}: rows would drop {n0} -> {n}")
            elif key == INDEX:
                a, b = _by_ccn(cur["hospitals"], "live index"), _by_ccn(new["hospitals"], "new index")
                gone = sorted(set(a) - set(b) - takedown)
                if gone:
                    problems.append(f"index: {len(gone)} CCN(s) would be removed, e.g. {gone[:5]}")
                zeroed = sorted(c for c in set(a) & set(b) - takedown
                                if (a[c].get("n") or 0) > 0 and not (b[c].get("n") or 0) > 0)
                if zeroed:
                    problems.append(f"index: {len(zeroed)} CCN(s) would go to zero rows, e.g. {zeroed[:5]}")
                changed = sorted(c for c in b if a.get(c) != b[c] and c not in takedown)
                unbacked = [c for c in changed if f"prices/{c}.json" not in batch]
                if len(unbacked) > MAX_UNBACKED_CHANGES:
                    problems.append(f"index: {len(unbacked)} entries change without their price files "
                                    "(older or rebuilt base)")
                    continue
                for c in changed:
                    price = after(f"prices/{c}.json")
                    n = b[c].get("n") or 0
                    if price is None:
                        if n:
                            problems.append(f"index: {c} claims {n} rows but has no price file")
                    elif len(json.loads(price).get("items") or []) != n:
                        problems.append(f"index: {c} entry ({n} rows) does not match its live price file "
                                        "(built on an older base)")
            elif key == HOSP:
                a, b = _by_ccn(cur, "live hospitals"), _by_ccn(new, "new hospitals")
                gone = sorted(set(a) - set(b) - takedown)
                if gone:
                    problems.append(f"hospitals: {len(gone)} CCN(s) would be removed, e.g. {gone[:5]}")
                back = sorted(c for c in set(a) & set(b)
                              if a[c].get("mrf_verified") and b[c].get("mrf_verified")
                              and str(b[c]["mrf_verified"]) < str(a[c]["mrf_verified"]))
                if back and env.get("HL_R2_ALLOW_REGISTRY_REGRESSION") != "1":
                    problems.append(f"hospitals: {len(back)} CCN(s) carry older probe stamps than live, "
                                    f"e.g. {back[:5]} (stale registry)")
            elif key in (SUMMARY, MANIFEST):
                if _when(new["generated_at"]) < _when(cur["generated_at"]):
                    problems.append(f"{key}: generated_at {new['generated_at']} is older than live "
                                    f"{cur['generated_at']}")

        if SUMMARY in batch:
            s = json.loads(batch[SUMMARY])
            rows = json.loads(after(INDEX))["hospitals"]
            reg = json.loads(after(HOSP))
            want = {"standardized_price_index_hospitals": len(rows),
                    "standardized_price_hospitals": sum((r.get("n") or 0) > 0 for r in rows),
                    "standardized_price_rows": sum(r.get("n") or 0 for r in rows),
                    "total_facilities": len(reg),
                    "cms_required_total": sum(bool(r.get("required")) for r in reg),
                    "compliant": sum(bool(r.get("required") and r.get("has_live_mrf")) for r in reg)}
            bad = [f"{k}={s.get(k)} (live would be {v})" for k, v in want.items() if s.get(k) != v]
            if bad:
                problems.append("summary disagrees with the data it describes: " + "; ".join(bad))

        if MANIFEST in batch:
            for key, rec in (json.loads(batch[MANIFEST]).get("artifacts") or {}).items():
                body = after(key)
                if body is None or _sha(body) != rec.get("sha256"):
                    problems.append(f"manifest: {key} hash will not match what is live")
    except Exception as exc:                  # cannot prove it safe, so it is not
        problems.append(f"guard could not verify this upload ({type(exc).__name__}: {exc})")
    return problems, etags
