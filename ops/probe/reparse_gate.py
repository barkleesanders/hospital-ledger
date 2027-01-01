#!/usr/bin/env python3
"""reparse_gate — before a re-run of an already-live page overwrites it, prove nothing a reader sees is lost.

Runs inside the publish container, wrapped round mini_consume.diff_check (publish_stage.py), for jobs
marked why="reparse" only. For each one it reads the object now stored at prices/<ccn>.json and compares it
with the file the publisher would upload:

  same content          held "unchanged" (nothing to upload)
  anything lost         held "loss: ..." (the live page stays as it is)
  far more rows         held "grown: ..." (large pages only)
  nothing lost          the old object is saved to R2 first (rollback), then the CCN goes on

A service is its description (by code when the description no longer exists). "Lost" means: the service is
gone, a list/cash/min/max price it showed is gone, it has fewer payer rates, or a payer rate it showed is not in
the new build. The page shows only the top five rates, so a rate that is not on the page is looked for in the
build itself (every rate), under the same code, setting and billing class.

Older builds put the rates of several settings or billing classes on one row under the first one's label, and
counted statistics columns as rates. Two pages cannot tell that from a real loss. The file can: source_check.py
compares the new build with the hospital's own file. Only when it says that the build has every rate and price
of the file, and the file has the date of the old page's file, are the old counts and labels put aside. Every
rate the old page showed must still be in the build for that service. In every other case the page is held.
"""
import collections, json, os, re, sys, tempfile

WHY = "reparse"
ROLLBACK = "_pipeline/cloud/reparse/rollback"
PRICES = ("gross", "cash", "min", "max")
TOP = 5
# Measured 2027-01-01 on the first part of 221 files: 7 grew more than 3 times in rows, two of them 18 and 21 times.
# Small pages are let through: a reader can still use them.
GROWN_ROWS, GROWN_BYTES = 3, 20 * 10**6
# Older parser builds listed a wide CSV's column HEADERS as insurer names ("standard_charge|UHC|...") and read
# statistics columns as rates. Those are read for what they are before comparing.
NOT_A_RATE = re.compile(r"^(median_amount|estimated_amount|count|additional_\w+|\d+(st|nd|rd|th)_percentile)$")
NAME_CUT = 40                       # slim_parsed cuts payer names here


def _text(s):
    return re.sub(r"[^0-9a-z]+", "", str(s or "").lower())


def _codes(item):
    return {str(c) for c in (item.get("code"), item.get("lc")) if c}


def is_tag_piece(item):
    """An older parser read an XML file as CSV and published pieces of it as services, with a digit from the
    text as the only "rate": {"code": "<Descr>polio ab(type 1", "payers": [{"p": "<Descr>polio ab(type 1", ...}]}."""
    code, payers = str(item.get("code") or ""), item.get("payers") or []
    return (code.startswith("<Descr>") and code == item.get("desc") and all(item.get(f) is None for f in PRICES)
            and item.get("pc") == 1 and [p.get("p") for p in payers] == [code[:NAME_CUT]])


def header_payers(item):
    """(rows without statistics columns and with real insurer names, True when the page used column headers)."""
    rows, headers = [], False
    for p in item.get("payers") or []:
        raw = str(p.get("p") or "")
        parts = [x.strip() for x in raw.split("|")]
        head = parts[0].lower()
        if len(parts) > 1 and NOT_A_RATE.match(head): headers = True; continue
        if len(parts) > 1 and head == "standard_charge":
            headers = True
            rows.append((parts[1], p.get("r"), len(parts) == 2 and len(raw) >= NAME_CUT)); continue
        rows.append((raw, p.get("r"), False))
    return rows, headers


def is_statistic(payer):
    parts = str(payer.get("p") or "").split("|")
    return len(parts) > 1 and bool(NOT_A_RATE.match(parts[0].strip().lower()))


def only_statistics(item):
    """A row whose every counted "rate" is shown and is a statistics column, and that states no price."""
    payers = item.get("payers") or []
    return (bool(payers) and (item.get("pc") or 0) <= len(payers) and all(item.get(f) is None for f in PRICES)
            and all(map(is_statistic, payers)))


def price_as_code(item):
    """A row whose code and list price are the same digits ("90_91" at 9091.0) and that states nothing else."""
    code, gross = str(item.get("code") or ""), item.get("gross")
    if gross is None or item.get("pc") or item.get("payers") or any(item.get(f) is not None for f in PRICES[1:]): return False
    same = {f"{gross:.2f}".replace(".", "")} | ({f"{gross:.0f}"} if gross == int(gross) else set())
    return bool(re.fullmatch(r"\d[\d_.,]*", code)) and re.sub(r"\D", "", code) in same


def no_code(item):
    """slim_parsed puts the description (48 characters) where a row has no code. Digits only may be a code."""
    code = str(item.get("code") or "")
    return bool(re.search(r"[^\W\d_]", code)) and code == str(item.get("desc") or "")[:48]


def rate_count(item):
    """Payer rates of an old row. A page that used column headers counted statistics too. A row that shows all
    of its rates tells how many were statistics; for a longer one only the file can tell, so its count stands."""
    rows, headers = header_payers(item)
    return len(rows) if headers and (item.get("pc") or 0) <= len(item.get("payers") or []) else item.get("pc") or 0


def build_rows(items):
    """The rows of a build (canonical items) as the page names them, with every payer rate."""
    for i in items:
        desc = str(i.get("description") or "")
        yield {"desc": desc[:100], "code": str(i.get("code") or "").strip() or desc.strip()[:48], "lc": str(i.get("local_code") or "")[:40],
               "s": str(i.get("setting") or "")[:3].lower(), "bc": str(i.get("billing_class") or "")[:16],
               "payers": [{"p": str(p.get("payer") or "")[:NAME_CUT], "r": p.get("rate_dollar")} for p in i.get("payer_rates") or []]}


def _label(item, field):
    """Setting or billing class. Files and builds differ in capitals only ("Facility", "facility", 281365)."""
    return str(item.get(field) or "").lower()


def indexed(rows):
    """({description: rows}, {code: rows}, {(description, code): rows}): one description can stand on 54,065 rows
    (060011), so a row is never compared with all others of its description."""
    by_desc, by_code, by_both = {}, {}, {}
    for n in rows:
        d = _text(n.get("desc"))
        if d: by_desc.setdefault(d, []).append(n)
        for c in _codes(n): by_code.setdefault(c, []).append(n); by_both.setdefault((d, c), []).append(n)
    return by_desc, by_code, by_both


class Rates:
    """The payer rates of some rows, looked up instead of searched for: 6,225 rows of one service (180138) each
    asked for every rate. Kept per charge number, so that rows of another one can be left out."""

    def __init__(self, rows):
        self.lines, self.every, self.merged = {}, {}, {}
        for n in rows:
            line = self.lines.setdefault(str(n.get("lc") or ""), {})
            for p in n.get("payers") or []:
                for t in (line, self.every): t.setdefault(_text(p.get("p")), collections.Counter())[p.get("r")] += 1

    def tables(self, lines):
        """The {payer: {rate: times}} of these charge numbers. When the old rows name none, all rows count."""
        if "" in lines: return [self.every]
        if lines not in self.merged:
            tables = [self.lines[c] for c in lines | {""} if c in self.lines]
            if len(tables) > 2:                          # 6,225 charge numbers of one service: added up once, not per rate
                total = {}
                for t in tables:
                    for name, rates in t.items(): total.setdefault(name, collections.Counter()).update(rates)
                tables = [total]
            self.merged[lines] = tables
        return self.merged[lines]

    def times(self, lines, payer, rate, cut):
        """How often the rows hold this payer rate; -1 when the payer is there with other rates only. `lines`: the
        charge numbers of the old rows (a frozenset); rows of another charge number do not count."""
        want, n, known = _text(payer), 0, False
        for names in self.tables(lines):
            for name in [x for x in names if x.startswith(want)] if cut else [want] if want in names else []:
                known = True; n += names[name][rate]
        return n or (-1 if known else 0)


class Rows:
    """`rows` narrowed to a setting and billing class, with what is asked of them more than once."""

    def __init__(self, rows, setting="", billing="", keep=False):
        self.missing = []                                # labels no row has; with `keep` they do not narrow
        for f, want, name in (("s", setting, "setting"), ("bc", billing, "billing_class")):
            if want and any(n.get(f) for n in rows):
                kept = [n for n in rows if _label(n, f) in (want, "")]
                if not kept: self.missing.append((name, want))
                rows = kept or (rows if keep else kept)
        self.rows, self.count, self._rates = rows, sum(n.get("pc") or 0 for n in rows), None
        self.prices = {f: {round(float(n[f]), 2) for n in rows if n.get(f) is not None} for f in PRICES}

    @property
    def rates(self):
        if self._rates is None: self._rates = Rates(self.rows)
        return self._rates


def losses(old, new, build=None, proven=False):
    """{kind: (count, example)} of what `new` (a price file) no longer shows that `old` showed.
    Old rows are compared per (description, code, setting, billing class): a price on a sibling row never
    stands in for one this row lost. `build()` gives the rows of the new build (build_rows); without it the
    page's own rows are all there is. `proven`: the build has every rate of the file the old page was made from."""
    new_items = new.get("items") or []
    by_desc, by_code, by_both = indexed(new_items)
    listed = {(_text(i.get("desc")), i.get("gross")) for i in new_items}

    def mislabelled(i):
        """Rows that never were a price of their own, and whose service is still on the page."""
        still = by_desc.get(_text(i.get("desc"))) or []
        return is_tag_piece(i) or (still and only_statistics(i)) or (still and price_as_code(i) and (_text(i.get("desc")), i["gross"]) in listed)

    groups, services = {}, {}
    for i in old.get("items") or []:
        if mislabelled(i): continue
        key = _text(i.get("desc"))
        groups.setdefault((key, str(i.get("code") or ""), _label(i, "s"), _label(i, "bc")), []).append(i)
        services.setdefault(key or "code:" + str(i.get("code")), []).append(i)
    out, unseen, views = {}, [], {}

    def view(rows, *how):
        """Rows(...) once for each list of rows: the lists live in the indexes, as long as this call."""
        key = (id(rows), *how)
        if key not in views: views[key] = (Rows(rows, *how), rows)
        return views[key][0]

    def lost(kind, example, n=1):
        count, first = out.get(kind, (0, example))
        out[kind] = (count + n, first)

    for (key, code, setting, billing), items in groups.items():
        label = f"{code} {str(items[0].get('desc'))[:40]}"
        found = by_desc.get(key) or by_code.get(code) or []
        if not found:
            lost("services", label); continue
        coded = bool(code) and not all(map(no_code, items))
        if coded:
            found = by_both.get((key, code), []) if key in by_desc else found
            if not found:
                lost("codes", label); continue
        found = view(found, setting, billing, True)
        for name, want in found.missing: lost(name, f"{label}: {want}")
        for f in PRICES:
            gone = {round(float(i[f]), 2) for i in items if i.get(f) is not None} - found.prices[f]
            if gone: lost(f, f"{label}: {sorted(gone)[0]}", len(gone))
        fewer = sum(rate_count(i) for i in items) - found.count
        if fewer > 0 and not proven: lost("payer_rates", label, fewer)
        lines = frozenset(str(i.get("lc") or "") for i in items)
        for rate in {r for i in items for r in header_payers(i)[0]}:
            if found.rates.times(lines, *rate) < 1: unseen.append((key, code if coded else None, setting, billing, items, label, rate, lines))
    # rows merged together must still carry every payer rate between them
    for items in services.values():
        found = by_desc.get(_text(items[0].get("desc"))) or []
        fewer = sum(rate_count(i) for i in items) - sum(i.get("pc") or 0 for i in found)
        if found and fewer > 0 and not proven and "payer_rates" not in out: lost("payer_rates", str(items[0].get("desc"))[:40], fewer)
    if not unseen: return out

    # rates that are not among the five shown: look in the whole build
    descs, codes = {u[0] for u in unseen}, {u[4][0].get("code") for u in unseen}
    full_desc, full_code, full_both = indexed(n for n in (build() if build else new_items) if _text(n.get("desc")) in descs or _codes(n) & codes)
    needed = collections.Counter()
    for (key, code, setting, billing), items in groups.items():      # how often the old page showed a rate
        if key in descs: needed.update((key, code, _text(p), r) for i in items for p, r, _ in header_payers(i)[0])
    none = []
    for key, code, setting, billing, items, label, (payer, rate, cut), lines in unseen:
        rows = full_desc.get(key) if key in full_desc else full_code.get(items[0].get("code"), none)
        if code is not None and key in full_desc: rows = full_both.get((key, code), none)
        n = view(rows, setting, billing).rates.times(lines, payer, rate, cut)
        # another label's rate counts only when the file says so, and as often as the old page showed it
        if n < 1 and proven and view(rows).rates.times(lines, payer, rate, cut) >= needed[key, str(items[0].get("code") or ""), _text(payer), rate]: continue
        if n < 1: lost("payer_rate_values" if n else "payers", f"{label}: {payer} {rate}")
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


def same_file(old, new):
    """The new page comes from the file the old page came from, as far as the dates tell."""
    was, now = old.get("source_updated"), new.get("source_updated")
    return bool(now) and (was == now or (not was and str(now) <= str(old.get("fetched_at") or "")[:10]))


def grown(old, new, size):
    """Hold reason for a large page with several times the rows of the live one: a file that repeats each payer's own
    rate as minimum and maximum gives every payer a row of its own (150169: 27 MB to about 325 MB, 2027-01-01)."""
    was, now = len(old.get("items") or []), len(new.get("items") or [])
    if size > GROWN_BYTES and now > GROWN_ROWS * was: return f"grown: {was} to {now} rows, {size // 10**6} MB; look at how the file states its prices"
    return None


def judge(ccn, old_bytes, new_bytes, build=None, checked=None):
    """Hold reason, or None when the new file may replace the old one. `checked`: the source_check result."""
    if old_bytes is None: return "loss: no published object to compare with"
    old, new = json.loads(old_bytes), json.loads(new_bytes)
    if unchanged(old, new): return "unchanged: the new parse gives the same page"
    found = losses(old, new, build, (checked or {}).get("ok") is True and same_file(old, new))
    if not found: return grown(old, new, len(new_bytes))
    newer = str(new.get("source_updated") or "") > str(old.get("source_updated") or "") and old.get("source_updated")
    return ("loss (the file is newer than the page): " if newer else "loss: ") + describe(found)


def read_build(path):
    """build_rows of a canonical, one item at a time (some are larger than memory)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.path.expanduser("~/hl-publish-tree/scripts"), os.path.join(here, "..", "..", "scripts")):
        if os.path.exists(os.path.join(d, "canonical_stream.py")) and d not in sys.path: sys.path.append(d)
    from canonical_stream import stream_items
    return build_rows(stream_items(path, {}))


def source_checks(run):
    try:
        with open(os.path.join(run, "reparse.jsonl")) as f: return {r["ccn"]: r.get("source_check") for r in map(json.loads, f)}
    except FileNotFoundError:
        return {}


def wrap(diff_check, run, run_id, fetch, put, guard, log=print):
    """mini_consume.diff_check plus the loss gate. `fetch(key)` -> (bytes|None, etag); `put(local, key)` -> bool;
    `guard` is hl_r2_guard: a page it would refuse at upload is held here, so it cannot fail a whole batch
    after the pending record is written."""
    ccns_of_run, proofs = reparse_ccns(run), source_checks(run)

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
                why = judge(c, old, new, lambda: read_build(os.path.join(run, "out", c + ".json.gz")), proofs.get(c))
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
