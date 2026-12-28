#!/usr/bin/env python3
"""live_takedown — unpublish CCNs that serve another hospital's file. Nothing is deleted.

  live_takedown.py plan  --dir WORK            read live, prove we understand it, build the new objects
  live_takedown.py apply --dir WORK            upload them (publish lock, compare-and-swap, guard, byte-verify)

The set to remove is not an argument: it is every CCN on the identity deny list
(scripts/hl_identity_denylist.json) that is in the live index AND whose live price file is
built from the denied source file. A CCN whose live file is some other file is left alone
and reported. So this tool can only remove what the deny list names, bound to the CCN, the
registry name and the source URL.

It writes exactly three live objects: prices/index.json, meta/summary.json and
meta/manifest.json (manifest last). The price objects stay in R2, unlisted; the site serves
only what the index lists (src/lib/published.ts). meta/hospitals.json is not touched, so the
compliance counts do not move.

plan stops, writing nothing, when:
  * the live summary cannot be reproduced from the live index and registry field for field
    (we do not understand the state we would edit);
  * the live manifest's hashes are not the live objects';
  * the deny list is invalid.
apply stops when live moved since plan (compare-and-swap), when the guard refuses, or when the
publish lock is held elsewhere. A partial upload is reported with what landed.
"""
import argparse, hashlib, json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
sys.path.insert(0, HERE)
import hl_r2_guard as G  # noqa: E402
from site_data_metrics import price_index_metrics  # noqa: E402

INDEX, SUMMARY, HOSP, MANIFEST = G.INDEX, G.SUMMARY, G.HOSP, G.MANIFEST
COMPACT = {"separators": (",", ":")}


def sha(b):
    return hashlib.sha256(b).hexdigest()


def build(index_b, summary_b, hosp_b, manifest_b, deny, price_of, now):
    """-> (new {key: bytes}, report). Pure apart from price_of(ccn) -> price-file bytes or None.
    Raises ValueError when the live state is not understood."""
    index, summary, hosp, manifest = (json.loads(b) for b in (index_b, summary_b, hosp_b, manifest_b))
    want = price_index_metrics(hosp, index["hospitals"])
    off = {k: (summary.get(k), v) for k, v in want.items() if summary.get(k) != v}
    if off:
        raise ValueError(f"live summary is not reproduced from the live index and registry: {off}")
    for key, body in ((INDEX, index_b), (SUMMARY, summary_b), (HOSP, hosp_b)):
        rec = (manifest.get("artifacts") or {}).get(key) or {}
        if rec.get("sha256") != sha(body):
            raise ValueError(f"live manifest does not describe live {key}")
    live = {h["ccn"]: h for h in index["hospitals"]}
    remove, left, evidence = [], [], []
    for ccn in sorted(set(deny) & set(live)):
        body = price_of(ccn)
        hit = G._denied(deny, ccn, body)
        if hit is None:
            left.append(ccn)
            continue
        head = {k: G.head_field(body, k) for k in ("source_url", "fetched_at", "hospital_name")}
        remove.append(ccn)
        evidence.append({"ccn": ccn, "index_entry_n": live[ccn].get("n"), "index_name": live[ccn].get("name"),
                         "price_sha256": sha(body), "price_bytes": len(body), "live_source_url": head.get("source_url"),
                         "live_fetched_at": head.get("fetched_at"), "live_hospital_name": head.get("hospital_name"),
                         "deny": hit})
    gone = set(remove)
    new_index = {**index, "hospitals": [h for h in index["hospitals"] if h["ccn"] not in gone]}
    new_summary = dict(summary)
    new_summary.update(price_index_metrics(hosp, new_index["hospitals"]))
    new_summary["generated_at"] = now
    out = {INDEX: json.dumps(new_index, **COMPACT).encode(), SUMMARY: json.dumps(new_summary, **COMPACT).encode()}
    new_manifest = json.loads(json.dumps(manifest))
    new_manifest["generated_at"] = now
    new_manifest["producer"] = "live_takedown"
    new_manifest["note"] = f"identity takedown ccns={','.join(remove)}"
    for key in (INDEX, SUMMARY):
        new_manifest["artifacts"][key] = {"bytes": len(out[key]), "sha256": sha(out[key])}
    if isinstance(new_manifest.get("summary"), dict):
        for k in new_manifest["summary"]:
            new_manifest["summary"][k] = new_summary.get(k)
    out[MANIFEST] = json.dumps(new_manifest, indent=2, sort_keys=True).encode()
    keys = sorted(want) + ["compliant", "cms_required_total", "compliance_pct", "total_facilities"]
    report = {"at": now, "remove": remove, "on_list_but_live_file_differs": left,
              "on_list_not_live": sorted(set(deny) - set(live)),
              "before": {k: summary.get(k) for k in keys}, "after": {k: new_summary.get(k) for k in keys},
              "evidence": evidence}
    for k in ("compliant", "cms_required_total", "compliance_pct", "total_facilities"):
        if report["before"][k] != report["after"][k]:
            raise ValueError(f"{k} would move; a takedown must not change the compliance counts")
    return out, report


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("plan", "apply"))
    ap.add_argument("--dir", required=True)
    a = ap.parse_args(argv)
    import r2_cloud
    os.makedirs(os.path.join(a.dir, "new"), exist_ok=True)
    plan_path = os.path.join(a.dir, "plan.json")
    names = {INDEX: "index.json", SUMMARY: "summary.json", MANIFEST: "manifest.json"}
    if a.cmd == "plan":
        deny = G.load_denylist(os.environ.get("HL_IDENTITY_DENYLIST") or None)
        base, etags = {}, {}
        for key in (INDEX, SUMMARY, HOSP, MANIFEST):
            base[key], etags[key] = r2_cloud.guard_fetch(key)
            if base[key] is None:
                raise SystemExit(f"live {key} is missing; nothing planned")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            out, report = build(base[INDEX], base[SUMMARY], base[HOSP], base[MANIFEST], deny,
                                lambda c: r2_cloud.guard_fetch(f"prices/{c}.json")[0], now)
        except ValueError as e:
            raise SystemExit(f"STOP: {e}")
        for key, body in out.items():
            with open(os.path.join(a.dir, "new", names[key]), "wb") as f:
                f.write(body)
        report["base_etags"] = etags
        with open(plan_path, "w") as f:
            json.dump(report, f, indent=1)
        print(json.dumps({k: report[k] for k in ("remove", "on_list_but_live_file_differs", "before", "after")}, indent=1))
        return 0
    with open(plan_path) as f:
        plan = json.load(f)
    if not plan["remove"]:
        print("nothing to remove")
        return 0
    owner = "hl-takedown-" + plan["at"].replace(":", "").replace("-", "")
    if not r2_cloud.lock("acquire", owner, 900):
        raise SystemExit("publish lock held elsewhere; nothing uploaded")
    try:
        cas = os.path.join(a.dir, "cas.json")
        with open(cas, "w") as f:
            json.dump({INDEX: plan["base_etags"][INDEX], MANIFEST: plan["base_etags"][MANIFEST]}, f)
        os.environ.update(HL_LOCK_OWNER=owner, HL_CAS_FILE=cas, HL_R2_ALLOW_TAKEDOWN=",".join(plan["remove"]))
        pairs = [x for key in (INDEX, SUMMARY, MANIFEST) for x in (os.path.join(a.dir, "new", names[key]), key)]
        rc = r2_cloud.main(pairs)
        landed = {}
        for key in (INDEX, SUMMARY, MANIFEST):
            with open(os.path.join(a.dir, "new", names[key]), "rb") as f:
                landed[key] = r2_cloud.get_sha256(key) == sha(f.read())
        with open(os.path.join(a.dir, "applied.json"), "w") as f:
            json.dump({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "rc": rc, "byte_verified": landed}, f, indent=1)
        print(json.dumps({"rc": rc, "byte_verified": landed}))
        if rc or not all(landed.values()):
            print("TAKEDOWN INCOMPLETE: live may hold a new index with an old summary or manifest; "
                  "re-plan from live and apply again", file=sys.stderr)
            return 1
        return 0
    finally:
        r2_cloud.lock("release", owner)


if __name__ == "__main__":
    sys.exit(main())
