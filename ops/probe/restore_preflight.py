#!/usr/bin/env python3
"""restore_preflight — ask the live-data guard about each restored CCN BEFORE the batch is uploaded.

A takedown removes a wrong-hospital page from the index but leaves that hospital's price object at
prices/<ccn>.json (R2 is never deleted). hl_r2_guard then compares the correct replacement file with
it, sees fewer rows or an older date, and refuses the WHOLE batch (22 CCNs on 2026-12-28).

This runs inside the publish container, wrapped round mini_consume.diff_check (publish_stage.py), so it
sees exactly the price files the publisher would upload. For every restore CCN it runs the guard's own
check() on that one price file:

  no problem            nothing to do
  problem, exemptable   the CCN is named in HL_R2_ALLOW_ROW_DROP / HL_R2_ALLOW_OLDER_SOURCE for this run
  any other problem     the CCN is held with the guard's words; the consumer drops it and publishes the rest

Exemptable means ALL of: the object now stored is a denied (CCN, source file) pair for that same CCN
(hl_r2_guard.load_denylist / _denied: the stored object is the wrong hospital's, so "fewer rows than
before" says nothing); the CCN is not listed with rows in the index; the new file is in the publisher's
out dir (it passed the identity and publish gates); the new file has at least MIN_ROWS rows; the guard's
only complaints are the row and date comparisons; and with the exemption the guard passes. A smaller
file is held for a person. The allow values are computed here on every pass, replace whatever the
environment held, and never name a CCN whose stored object is not a denied pair. The guard itself and
the deny list are not changed and still judge the upload.
"""
import json, os, sys

MIN_ROWS = 500                      # a replacement smaller than this is read by a person first
ROW_DROP, OLDER = "HL_R2_ALLOW_ROW_DROP", "HL_R2_ALLOW_OLDER_SOURCE"
ALLOW_PREFIX = "HL_R2_ALLOW_"


def load_guard(guard_dir):
    if guard_dir not in sys.path: sys.path.insert(0, guard_dir)
    import hl_r2_guard
    return hl_r2_guard


def _rows(path):
    with open(path, "rb") as f: return len(json.load(f).get("items") or [])


def judge(guard, deny, ccn, path, fetch, listed_rows):
    """(allow variables, hold reason) for one restore CCN. `fetch` is the guard's fetch."""
    key, cache = f"prices/{ccn}.json", {}

    def once(k):                                  # one read of the stored object for all the checks below
        if k not in cache: cache[k] = fetch(k)
        return cache[k]

    if not os.path.exists(path): return [], "no price file in the publisher's out dir (not accepted by the gates)"
    problems, _ = guard.check([(path, key)], once, {})
    if not problems: return [], None
    said = "; ".join(problems)
    kinds = {ROW_DROP: f"{ccn}: rows would drop ", OLDER: f"{ccn}: source_updated would go back "}
    need = sorted(v for v, start in kinds.items() if any(p.startswith(start) for p in problems))
    if not need or any(not p.startswith(tuple(kinds.values())) for p in problems):
        return [], f"guard would refuse: {said}"
    stored = once(key)[0]
    if stored is None or not guard._denied(deny, ccn, stored):
        return [], f"guard would refuse: {said} (the stored object is not a denied pair for {ccn}: no exemption)"
    if listed_rows > 0:
        return [], f"guard would refuse: {said} (the index lists {ccn} with {listed_rows} rows: no exemption)"
    n = _rows(path)
    if n < MIN_ROWS:
        return [], f"new file has {n} rows, under {MIN_ROWS}: held for a person ({said})"
    still, _ = guard.check([(path, key)], once, {v: ccn for v in need})
    if still: return [], "guard would still refuse with the exemption: " + "; ".join(still)
    return need, None


def preflight(guard, outdir, ccns, restore, fetch, listed):
    """({variable: [ccn, ...]}, {ccn: hold reason}) for the restore CCNs of `ccns`.
    `listed` is {ccn: rows} of the index as it is now. Any failure to judge a CCN holds it."""
    allow, holds = {ROW_DROP: [], OLDER: []}, {}
    todo = sorted(c for c in ccns if c in restore)
    if not todo: return allow, holds
    try:
        deny = guard.load_denylist()
    except Exception as e:
        return allow, {c: f"deny list unreadable ({type(e).__name__}): no exemption, not uploaded" for c in todo}
    for c in todo:
        try:
            need, why = judge(guard, deny, c, os.path.join(outdir, "prices", c + ".json"), fetch, int(listed.get(c) or 0))
        except Exception as e:
            need, why = [], f"preflight could not judge ({type(e).__name__}: {e})"[:300]
        if why: holds[c] = why
        for v in need: allow[v].append(c)
    return allow, holds


def wrap(diff_check, guard_dir, fetch, environ, log=print):
    """mini_consume.diff_check plus the preflight. Its per-CCN holds make the consumer drop the CCN and
    re-run its dry run on the rest; the exemptions are written to `environ` for the upload that follows."""
    def checked(outdir, base, ccns, restore=()):
        problems, holds = diff_check(outdir, base, ccns, restore)
        for k in [k for k in environ if k.startswith(ALLOW_PREFIX)]:
            del environ[k]                        # nothing typed by hand survives into a restore run
            if restore: log(f"restore preflight: ignored {k} from the environment")
        if problems or not restore: return problems, holds
        guard = load_guard(guard_dir)
        index = json.loads(fetch("prices/index.json")[0] or b'{"hospitals": []}')
        listed = {h["ccn"]: h.get("n") or 0 for h in index["hospitals"]}
        for c, row in (base.get("index") or {}).items():
            listed[c] = max(listed.get(c, 0), row.get("n") or 0)
        allow, more = preflight(guard, outdir, [c for c in ccns if c not in holds], set(restore), fetch, listed)
        for c, why in sorted(more.items()): log(f"restore preflight: {c} held: {why}")
        holds = {**holds, **more}
        if more: return problems, holds           # the consumer re-runs on the rest; exemptions are set on that pass
        for v, cs in allow.items():
            if cs:
                environ[v] = ",".join(cs)
                log(f"restore preflight: {v}={environ[v]} (stored object is a denied pair for each)")
        return problems, holds
    return checked
