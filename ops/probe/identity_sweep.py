#!/usr/bin/env python3
"""identity_sweep — does every LIVE hospital page serve its own hospital's file?

WHY THIS EXISTS (2026-12-27, CCN 070028)
----------------------------------------
The publish gate (scripts/hl_publish_gate.py) judges only the candidate that is about to be
published. A page that went live before the gate existed is never re-judged, and when the gate
later refuses a fresh copy of the very same file, the refusal is filed as a routine skip while
the old copy stays live. CCN 070028 (a Bridgeport, CT hospital) served an Erie, PA hospital's
prices that way for seven months; the gate refused the fresh copy on 2026-12-26 and nothing
looked at the live page.

This sweep closes that side: for every live priced CCN it reads the first bytes of the live
record's own source file, extracts the file's stated identity with the repo's one reader
(scripts/hl_source_identity.py), and judges it against the registry with the repo's one admission
function (scripts/hl_admission.py). No second identity rule lives here.

  identity_sweep.py sweep  --dir STATE                            read headers, write the lists
  identity_sweep.py sweep  --dir STATE --limit N | --ccns A,B     a slice, to identity_sweep.partial.json only
  identity_sweep.py report --dir STATE                            print the last sweep's counts

Writes STATE/identity_sweep.json (one row per live CCN) and STATE/identity_wrong.json (the
confirmed set, the input of live_guard.py). Read-only towards the live site and R2.

CLASSES (one per live CCN; `classify` is pure and tested)
---------------------------------------------------------
  ok          the gate's own ACCEPT: name consistent and address anchored
  alias       the name differs but the file's own address IS the registry address (legal-entity
              or rebrand name on the right building). Right hospital; the gate needs an alias.
  wrong       every address in the file's header is in ANOTHER STATE than the registry hospital
              (under a matching name or not), with no doubt attached (see DOUBTS). This is the
              only class the tooling acts on without a person.
  suspect     a contradiction that needs a person: same-state contradictions (a sibling campus
              or a badly written city cannot be told apart from the header alone), any
              contradiction carrying a doubt, or a differing name with no address that settles it
  unproven    the header has a name but nothing to anchor it, or the CCN has no registry row
  no-header   nothing readable in the first bytes (zip, xlsx, a custom layout, a web page)
  unreachable the source did not answer this host

DOUBTS (each one turns `wrong` into `suspect`; the row keeps the list in `doubts`)
---------------------------------------------------------------------------
  truncated-header   an identity field reached the reader's 200-character cut: a campus list may
                     go on past what was read, and the registry hospital may be in the rest
  po-box             the header address is a PO box, i.e. a billing address, not a building
  redirected         the source URL now answers from a different HOST than the one on record
  same-state         the contradiction is inside one state: a sibling campus under the same
                     CCN, a suburb, or a city the header writes without a comma all look like this
  shared-brand       the URL serves more than one live CCN and the header shares a distinctive word
                     with the registry name: a multi-state system's combined file can name only
                     its flagship
  registry-state-blank the registry row has no state, so "another state" cannot be established
  slug-names-registry the header names another hospital, but the URL's own file name names the
                     registry hospital

BLIND SPOTS (a clean sweep does not cover these; `report` prints the counts every time)
--------------------------------------------------------------------------------------
  * no-header and unreachable rows are NOT judged. They are counted, never called clean.
  * The header is the source file as it is TODAY. A page whose hospital replaced the file at the
    same URL since our copy was fetched is judged on the new file.
  * A wrong file whose header names the right hospital and address (a mislabelled export) passes.
  * A combined system file passes for every member it lists; per-member price columns are not read.
"""
import argparse, collections, json, os, re, sys, time, urllib.request
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
sys.path.insert(0, HERE)  # deployed flat on Oracle: the three modules sit beside this file
import hl_admission as A  # noqa: E402
import hl_publish_gate as G  # noqa: E402
from hl_source_identity import extract_source_identity  # noqa: E402

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
HEAD_BYTES = 65536
CLASSES = ("ok", "alias", "wrong", "suspect", "unproven", "no-header", "unreachable")
JUDGED = ("ok", "alias", "wrong", "suspect", "unproven")


def classify(ccn, registry, identity):
    """-> (class, reason, detail). `registry` is {'name','city','state','zip','aliases'} or None;
    `identity` is the file's own header as extract_source_identity returns it ({} = none)."""
    if not identity:
        return "no-header", "no-header", "the first bytes of the source carry no readable identity"
    source = G.source_from_identity(identity)
    v = A.admit(ccn, registry, source)
    if v.outcome == A.ACCEPT:
        return "ok", v.reason, v.detail
    if v.outcome == A.UNPROVEN:
        return "unproven", v.reason, v.detail
    reg_state, reg_city, reg_zip = A._norm_state(registry.get("state")), A._norm_city(registry.get("city")), A._zip5(registry.get("zip"))
    addrs = source["addresses"]
    judged = [A._judge_address(reg_state, reg_city, reg_zip, a, registry.get("city") or "") for a in addrs]
    if v.reason == A.R_STATE_CONTRADICTION:
        return "wrong", v.reason, v.detail
    if v.reason == A.R_CITY_CONTRADICTION:
        return "suspect", v.reason, v.detail
    # name mismatch: the address decides what kind
    if any(j[0] == A.ACCEPT for j in judged):
        return "alias", "name-mismatch-address-anchored", v.detail + "; but the file's own address is the registry address"
    if judged and all(j[0] == A.REFUSE for j in judged):
        return "wrong", "name-mismatch-address-contradicts", v.detail + "; and " + judged[0][2]
    return "suspect", "name-mismatch-address-unsettled", v.detail + "; no address in the header settles it"


_CUT = 200  # hl_source_identity's field cut


def _slug_name(url):
    """The hospital name a CMS-style file name carries (<ein>_<name>_standardcharges), else ''."""
    base = os.path.basename((url or "").split("?")[0])
    m = re.match(r"^\d{2}-?\d{7}(?:-\d{10})?[_-](.+?)[_-]standard[_-]?charges", base, re.IGNORECASE)
    return re.sub(r"[-_]+", " ", m.group(1)) if m else ""


# Words that name no particular hospital; sharing only these is not a shared brand.
_GENERIC = frozenset("hospital hospitals medical center centre health healthcare care system systems regional community "
                     "memorial general county district saint mount fort the of and at inc llc corp association authority "
                     "clinic clinics services service north south east west university valley city".split())


def doubts(row, registry, identity, shared):
    """Why a `wrong` row is not certain enough to act on without a person. [] = none.
    `shared` = how many live CCNs carry this row's source URL."""
    out = []
    if any(len(str(identity.get(k) or "")) >= _CUT for k in ("hospital_name", "location_name", "hospital_address")):
        out.append("truncated-header")
    if re.search(r"\bP\.?\s*O\.?\s*Box\b", str(identity.get("hospital_address") or ""), re.IGNORECASE):
        out.append("po-box")
    if row.get("final_url") and urlsplit(row["final_url"]).netloc.lower() != urlsplit(row["url"]).netloc.lower():
        out.append("redirected")
    if not A._norm_state((registry or {}).get("state")):
        out.append("registry-state-blank")
    elif "another-state" not in row.get("flags", ()):
        out.append("same-state")
    if shared > 1:
        mine = set(A.tokens((registry or {}).get("name"))) - _GENERIC
        theirs = set(A.tokens(identity.get("hospital_name"))) | set(A.tokens(identity.get("location_name")))
        if mine & (theirs - _GENERIC):
            out.append("shared-brand")
    slug = _slug_name(row["url"])
    if slug and registry and row["reason"] != A.R_STATE_CONTRADICTION and A.name_consistent(slug, [registry.get("name")]):
        out.append("slug-names-registry")
    return out


def read_head(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": f"bytes=0-{HEAD_BYTES - 1}", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(HEAD_BYTES), r.geturl()
    except Exception as e:  # a host that will not answer is a recorded class, never a guess
        return None, f"{type(e).__name__}: {e}"[:160]


def registry_rows(path):
    with open(path) as f:
        return {h["ccn"]: {"name": h.get("name"), "city": h.get("city"), "state": h.get("state"), "zip": h.get("zip")}
                for h in json.load(f)}


def sweep_one(ccn, url, registry, shared=1):
    raw, info = read_head(url)
    if raw is None:
        return {"ccn": ccn, "url": url, "class": "unreachable", "reason": "unreachable", "detail": info}
    try:
        ident = extract_source_identity(raw)
    except Exception as e:
        ident = {}
        info = f"{type(e).__name__}: {e}"[:160]
    return judge(ccn, url, registry, ident, shared, final_url=info)


def judge(ccn, url, registry, ident, shared=1, final_url=None):
    """One sweep row from a header identity that has already been read. Pure."""
    cls, reason, detail = classify(ccn, registry, ident)
    reg = registry or {}
    row = {"ccn": ccn, "url": url, "final_url": final_url, "class": cls, "reason": reason, "detail": detail,
           "shared": shared, "registry_name": reg.get("name"), "registry_city": reg.get("city"),
           "registry_state": reg.get("state"), "file_name": ident.get("hospital_name"),
           "file_location": ident.get("location_name"), "file_address": ident.get("hospital_address"), "doubts": []}
    if cls == "wrong":
        states = {a.get("state") for a in G.source_from_identity(ident)["addresses"] if a.get("state")}
        if states and A._norm_state(reg.get("state")) and A._norm_state(reg.get("state")) not in states:
            row["flags"] = ["another-state"]
        row["doubts"] = doubts(row, registry, ident, shared)
        if row["doubts"]:
            row["class"] = "suspect"
    return row


def counts(rows):
    c = collections.Counter(r["class"] for r in rows)
    return {k: c.get(k, 0) for k in CLASSES}


def report(doc, out=sys.stdout):
    c = doc["counts"]
    judged = sum(c[k] for k in JUDGED)
    print(f"identity sweep as of {doc['at']}: {doc['live_priced']} live priced CCNs, {judged} judged from their "
          f"file's own header", file=out)
    print("  " + "  ".join(f"{k}={c[k]}" for k in CLASSES), file=out)
    print(f"  BLIND SPOT: {c['no-header'] + c['unreachable']} live CCNs were NOT judged (no-header {c['no-header']}, "
          f"unreachable {c['unreachable']}); {doc.get('not_swept', 0)} more have no source URL on record. "
          "They are not clean, they are unmeasured.", file=out)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("sweep", "report"))
    ap.add_argument("--dir", required=True)
    ap.add_argument("--registry", help="meta/hospitals.json (default: STATE/hospitals.json)")
    ap.add_argument("--index", help="prices/index.json (default: STATE/index.json)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ccns", default="")
    ap.add_argument("--threads", type=int, default=32)
    a = ap.parse_args(argv)
    out = os.path.join(a.dir, "identity_sweep.json")
    partial = bool(a.limit or a.ccns)
    if partial:   # a slice must never replace the full sweep the monitor reads, or reset its clock
        out = os.path.join(a.dir, "identity_sweep.partial.json")
    if a.cmd == "report":
        with open(out) as f:
            report(json.load(f))
        return 0
    with open(os.path.join(a.dir, "universe.json")) as f:
        uni = json.load(f)
    with open(a.index or os.path.join(a.dir, "index.json")) as f:
        live = {h["ccn"] for h in json.load(f)["hospitals"] if h.get("n", 0) > 0}
    reg = registry_rows(a.registry or os.path.join(a.dir, "hospitals.json"))
    want = set(filter(None, a.ccns.split(",")))
    jobs = [(c, uni[c]["url"]) for c in sorted(live) if c in uni and str(uni[c].get("url") or "").startswith("http")
            and (not want or c in want)]
    not_swept = len([c for c in live if not want or c in want]) - len(jobs)
    if a.limit:
        jobs = jobs[:a.limit]
    t0 = time.time()
    share = collections.Counter(G._norm_url(uni[c]["url"]) for c in live if c in uni and uni[c].get("url"))
    with ThreadPoolExecutor(a.threads) as ex:
        rows = list(ex.map(lambda j: sweep_one(j[0], j[1], reg.get(j[0]), share[G._norm_url(j[1])]), jobs))
    doc = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "live_priced": len(live), "swept": len(rows),
           "not_swept": not_swept, "wall_s": round(time.time() - t0, 1), "counts": counts(rows), "rows": rows}
    tmp = out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, out)
    if partial:
        report(doc)
        print(f"  PARTIAL run ({len(rows)} CCNs): written to {out}; the full sweep files are untouched")
        return 0
    wrong = {r["ccn"]: {"source_url": r["url"], "registry_name": r["registry_name"], "file_name": r["file_name"],
                        "file_address": r["file_address"], "reason": r["reason"], "detail": r["detail"], "seen": doc["at"]}
             for r in rows if r["class"] == "wrong"}
    tmp = os.path.join(a.dir, "identity_wrong.json.tmp")
    with open(tmp, "w") as f:
        json.dump(wrong, f, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(a.dir, "identity_wrong.json"))
    report(doc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
