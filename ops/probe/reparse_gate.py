#!/usr/bin/env python3
"""reparse_gate — before a re-run of an already-live page overwrites it, prove nothing a reader sees is lost.

Runs inside the publish container, wrapped round mini_consume.diff_check (publish_stage.py), for jobs
marked why="reparse" only. For each one it reads the object now stored at prices/<ccn>.json and compares it
with the file the publisher would upload:

  same content          held "unchanged" (nothing to upload)
  anything lost         held "loss: ..." (the live page stays as it is)
  nothing lost          the old object is saved to R2 first (rollback), then the CCN goes on

A service is its description (by code when the description no longer exists). "Lost" means: the service is
gone, a list/cash/min/max price it showed is gone, it has fewer payer rates, or a payer it showed is gone
without five higher rates having displaced it (the page shows the top five).
"""
import json, os, re, tempfile

WHY = "reparse"
ROLLBACK = "_pipeline/cloud/reparse/rollback"
PRICES = ("gross", "cash", "min", "max")
TOP = 5


def _text(s):
    return re.sub(r"[^0-9a-z]+", "", str(s or "").lower())


def _codes(item):
    return {str(c) for c in (item.get("code"), item.get("lc")) if c}


def losses(old, new):
    """{kind: (count, example)} of what `new` (a price file) no longer shows that `old` showed.
    Old rows are compared per (description, code, setting, billing class): a price on a sibling row never
    stands in for one this row lost."""
    by_desc, by_code = {}, {}
    for i in new.get("items") or []:
        if _text(i.get("desc")): by_desc.setdefault(_text(i["desc"]), []).append(i)
        for c in _codes(i): by_code.setdefault(c, []).append(i)
    groups, services = {}, {}
    for i in old.get("items") or []:
        key = _text(i.get("desc"))
        groups.setdefault((key, str(i.get("code") or ""), i.get("s") or "", i.get("bc") or ""), []).append(i)
        services.setdefault(key or "code:" + str(i.get("code")), []).append(i)
    out = {}

    def lost(kind, example, n=1):
        count, first = out.get(kind, (0, example))
        out[kind] = (count + n, first)

    for (key, code, setting, billing), items in groups.items():
        label = f"{code} {str(items[0].get('desc'))[:40]}"
        found = by_desc.get(key) or by_code.get(code) or []
        if not found:
            lost("services", label); continue
        if code:
            found = [n for n in found if code in _codes(n)]
            if not found:
                lost("codes", label); continue
        for field, want, name in (("s", setting, "setting"), ("bc", billing, "billing_class")):
            if want and any(n.get(field) for n in found):
                kept = [n for n in found if (n.get(field) or "") in (want, "")]
                if not kept: lost(name, f"{label}: {want}")
                found = kept or found
        for f in PRICES:
            gone = {round(float(i[f]), 2) for i in items if i.get(f) is not None} - \
                   {round(float(i[f]), 2) for i in found if i.get(f) is not None}
            if gone: lost(f, f"{label}: {sorted(gone)[0]}", len(gone))
        fewer = sum(i.get("pc") or 0 for i in items) - sum(i.get("pc") or 0 for i in found)
        if fewer > 0: lost("payer_rates", label, fewer)
        rates = {(p.get("p"), p.get("r")) for i in found for p in i.get("payers") or []}
        names = {p for p, _ in rates}
        floors = [min(p["r"] for p in i["payers"]) for i in found if len(i.get("payers") or []) >= TOP]
        for i in items:
            for p in i.get("payers") or []:
                if (p.get("p"), p.get("r")) in rates or any(f >= p.get("r", 0) for f in floors): continue
                lost("payer_rate_values" if p.get("p") in names else "payers", f"{label}: {p.get('p')} {p.get('r')}")
    # rows merged together must still carry every payer rate between them
    for items in services.values():
        found = by_desc.get(_text(items[0].get("desc"))) or []
        fewer = sum(i.get("pc") or 0 for i in items) - sum(i.get("pc") or 0 for i in found)
        if found and fewer > 0 and "payer_rates" not in out: lost("payer_rates", str(items[0].get("desc"))[:40], fewer)
    return out


def describe(found):
    return "; ".join(f"{k} {n} (e.g. {ex})" for k, (n, ex) in sorted(found.items()))


def unchanged(old, new):
    keys = ("items", "source_url", "source_updated", "hospital_name", "compliance", "n_total_raw")
    return all(old.get(k) == new.get(k) for k in keys)


def reparse_ccns(run):
    try:
        with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)
    except FileNotFoundError:
        return set()
    return {j["ccn"] for j in jobs if j.get("why") == WHY}


def judge(ccn, old_bytes, new_bytes):
    """Hold reason, or None when the new file may replace the old one."""
    if old_bytes is None: return "loss: no published object to compare with"
    old, new = json.loads(old_bytes), json.loads(new_bytes)
    if unchanged(old, new): return "unchanged: the new parse gives the same page"
    found = losses(old, new)
    return "loss: " + describe(found) if found else None


def wrap(diff_check, run, run_id, fetch, put, guard, log=print):
    """mini_consume.diff_check plus the loss gate. `fetch(key)` -> (bytes|None, etag); `put(local, key)` -> bool;
    `guard` is hl_r2_guard: a page it would refuse at upload is held here, so it cannot fail a whole batch
    after the pending record is written."""
    ccns_of_run = reparse_ccns(run)

    def save(ccn, name, body):
        with tempfile.NamedTemporaryFile(suffix=".json") as f:
            f.write(body); f.flush()
            return put(f.name, f"{ROLLBACK}/{run_id}/{name}")

    def checked(outdir, base, ccns, restore=()):
        problems, holds = diff_check(outdir, base, ccns, restore)
        if problems: return problems, holds
        for c in ccns:
            if c not in ccns_of_run or c in holds: continue
            try:
                old = fetch(f"prices/{c}.json")[0]
                with open(os.path.join(outdir, "prices", c + ".json"), "rb") as f: new = f.read()
                why = judge(c, old, new)
                if not why:
                    said, _ = guard.check([(os.path.join(outdir, "prices", c + ".json"), f"prices/{c}.json")],
                                          lambda key, body=old: (body, None), {})
                    if said: why = "guard would refuse: " + "; ".join(said)
                if not why and not (save(c, c + ".json", old) and
                                    save(c, c + ".index.json", json.dumps(base["index"].get(c)).encode())):
                    why = "rollback copy could not be saved"
            except Exception as e:
                why = f"reparse gate could not judge ({type(e).__name__}: {e})"[:300]
            if why:
                holds = {**holds, c: why[:600]}
                log(f"reparse gate: {c} held: {why[:600]}")
        return problems, holds
    return checked
