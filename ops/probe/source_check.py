#!/usr/bin/env python3
"""source_check SOURCE CANONICAL — does the build hold every price of the hospital's own file, and nothing else?

A second, much simpler reader than the parser. It reads only the CMS templates (CSV one row per payer, CSV one
column per payer, JSON) and compares, for each service (description, setting, billing class):
  - the payer rates: the same payers with the same rates, the same number of times, under a code of
    the row and never under another charge number. A row that fits two entries of the build equally well: not ok.
  - the list, cash, minimum and maximum prices: every one the file states is there under one of the row's
    codes, and none is there that the file does not state
reparse_gate.py trusts a build's rate counts over an old page's only when this says ok. Anything this reader
does not understand, or a file over its size limits, is "not ok" with a reason, never an ok.
"""
import csv, hashlib, io, json, os, re, resource, subprocess, sys, zipfile

PRICES = (("gross", "standard_charge|gross"), ("cash", "standard_charge|discounted_cash"),
          ("min", "standard_charge|min"), ("max", "standard_charge|max"))
CANONICAL = {"gross": "gross_charge", "cash": "cash_discount", "min": "min_negotiated", "max": "max_negotiated"}
MAX_CSV, MAX_JSON = 1500 * 10**6, 100 * 10**6         # bytes unpacked; json.load needs several times its size
MEMORY, SECONDS = 1500 * 2**20, 600                   # of the check's own process, beside a build in a 4 GiB sandbox


def text(s): return re.sub(r"[^0-9a-z]+", "", str(s or "").lower())
def code(s): return text(s).lstrip("0")


def number(v):
    if v is None or isinstance(v, bool): return None
    try: n = float(v if isinstance(v, (int, float)) else str(v).replace("$", "").replace(",", "").strip())
    except ValueError: return None
    return round(n, 2) if n == n and abs(n) != float("inf") else None


def opened(path):
    """(binary handle, unpacked size)"""
    with open(path, "rb") as f: head = f.read(4)
    if head == b"PK\x03\x04":
        z = zipfile.ZipFile(path); names = [i for i in z.infolist() if not i.is_dir()]
        if len(names) != 1 or not names[0].filename.lower().endswith((".csv", ".json", ".txt")): raise ValueError("not one CSV or JSON in the ZIP")
        return z.open(names[0]), names[0].file_size
    if head[:2] == b"\x1f\x8b": raise ValueError("gzip source")
    return open(path, "rb"), os.path.getsize(path)


def heading(cell): return re.sub(r"\s+", "_", re.sub(r"\s*\|\s*", "|", cell.strip().strip("\ufeff").lower()))


def rows(path):
    """{desc, s, bc, codes, prices {field: number}, rates [(payer, number)]} of each row or charge of the file"""
    handle, size = opened(path)
    head = handle.read(4096); handle.close(); handle, _ = opened(path)
    enc = "utf-16" if head[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    start = head.decode(enc, "replace").lstrip()
    f = io.TextIOWrapper(handle, encoding=enc, errors="replace", newline="")
    if start[:1] in "{[":
        if size > MAX_JSON: raise ValueError("JSON over the size limit")
        yield from json_rows(json.load(f)); return
    if size > MAX_CSV: raise ValueError("CSV over the size limit")
    csv.field_size_limit(10**9)
    h, seen = None, 0
    for row in csv.reader(f):
        if h is None:
            seen += 1
            names = [heading(c) for c in row]
            if "description" in names and "standard_charge|gross" in names: h = names; at = columns(h)
            elif seen > 10: raise ValueError("no CMS heading row")
            continue
        yield csv_row(row, at)
    if h is None: raise ValueError("no CMS heading row")


def columns(h):
    at = {n: h.index(n) for n in ("description", "setting", "payer_name", "standard_charge|negotiated_dollar", *(n for _, n in PRICES)) if n in h}
    bc = [i for i, n in enumerate(h) if re.fullmatch(r"bill+ing[_.]class", n)]
    if bc: at["billing"] = bc[0]
    at["codes"] = [(i, h.index(n + "|type") if n + "|type" in h else len(h)) for i, n in enumerate(h) if re.fullmatch(r"code\|\d+", n)]
    if not at["codes"]: raise ValueError("no code column")
    if len(set(h)) != len([c for c in h if c]) + ("" in h): raise ValueError("two columns share a heading")
    if "payer_name" not in at:
        at["wide"] = [(i, n.split("|")[1]) for i, n in enumerate(h) if n.count("|") == 3 and n.startswith("standard_charge|") and n.endswith("|negotiated_dollar")]
        if not at["wide"]: raise ValueError("no payer columns")
    elif "standard_charge|negotiated_dollar" not in at: raise ValueError("no rate column")
    return at


def revenue(kind): return text(kind) in ("rc", "rev")


def csv_row(row, at):
    get = lambda k: row[at[k]].strip() if k in at and at[k] < len(row) else ""
    if "wide" in at: rates = [(p, number(row[i])) for i, p in at["wide"] if i < len(row)]
    else: rates = [(get("payer_name"), number(get("standard_charge|negotiated_dollar")))]
    return {"desc": get("description"), "s": get("setting"), "bc": get("billing"),
            "codes": [row[i] for i, _ in at["codes"] if i < len(row) and row[i].strip()],
            "revenue": [row[i] for i, t in at["codes"] if i < len(row) and revenue(row[t] if t < len(row) else "")],
            "prices": {f: number(get(n)) for f, n in PRICES}, "rates": rates}


def json_rows(d):
    items = d.get("standard_charge_information") if isinstance(d, dict) else None
    if not isinstance(items, list) or not items: raise ValueError("not the CMS JSON template")
    for e in items:
        codes = [c.get("code") for c in e.get("code_information") or [] if c.get("code")]
        rc = [c.get("code") for c in e.get("code_information") or [] if c.get("code") and revenue(c.get("type"))]
        for s in e.get("standard_charges") or []:
            yield {"desc": e.get("description"), "s": s.get("setting"), "bc": s.get("billing_class"), "codes": codes, "revenue": rc,
                   "prices": {"gross": number(s.get("gross_charge")), "cash": number(s.get("discounted_cash")),
                              "min": number(s.get("minimum")), "max": number(s.get("maximum"))},
                   "rates": [(p.get("payer_name"), number(p.get("standard_charge_dollar"))) for p in s.get("payers_information") or []]}


def canonical_rows(path):
    for d in (os.path.dirname(os.path.abspath(__file__)), os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts")):
        if os.path.exists(os.path.join(d, "canonical_stream.py")) and d not in sys.path: sys.path.append(d)
    from canonical_stream import stream_items
    for i in stream_items(path, {}):
        yield {"desc": i.get("description"), "s": i.get("setting"), "bc": i.get("billing_class"),
               "codes": [c for c in (i.get("code"), None if str(i.get("local_code")) in (f"REV {i.get('code')}", f"APR-DRG {i.get('code')}")
                                     else i.get("local_code")) if c],       # the parser's own label, not a code of the file
               "prices": {f: number(i.get(k)) for f, k in CANONICAL.items()},
               "rates": [(p.get("payer"), number(p.get("rate_dollar"))) for p in i.get("payer_rates") or []]}


def h64(*parts): return int.from_bytes(hashlib.blake2b("\x1f".join(map(str, parts)).encode(), digest_size=8).digest(), "big")


def service(r): return h64(text(str(r["desc"] or "")[:100]), text(r["s"])[:3], text(r["bc"])[:16])


def place(codes, rc, entries):
    """Of `entries` (those that share a code with the row, or have none), the entry of the build (the set of its codes) that a row with `codes` (in the order of the file) belongs to:
    fewest codes the row lacks, then most shared, a revenue code (`rc`: it names the department, not the service)
    only after the others, then the code the file names first. None when none shares a code, or two still fit."""
    def fit(e):
        shared = [c for c in codes if c in e]
        return -len(e.difference(codes)), len([c for c in shared if c not in rc]), len(shared), -codes.index(shared[0]) if shared else 0
    fits = {e: fit(e) for e in entries}
    best = [e for e in fits if fits[e] == max(fits.values())]
    return best[0] if len(best) == 1 else None


def misplaced(placed):
    """True when a row went to an entry with a charge number that the file gives to another row of that service.
    (A charge number the file has outside its code columns is unknown to this reader and is no difference.)"""
    named = {}
    for k, codes in placed: named.setdefault(k, set()).update(codes)
    return any(e.difference(codes) & named[k] for (k, codes), e in placed.items())


def rate_sums(key, r, sums):
    """count and sum of hashes per key: equal for two lists only when they hold the same rates equally often"""
    for payer, n in r["rates"]:
        if n is None or n <= 0 or not str(payer or "").strip(): continue
        s = sums.setdefault(key, [0, 0])
        s[0] += 1; s[1] = (s[1] + h64(text(str(payer)[:90])[:60], n)) % 2**64


def check(source, canonical):
    built, sums, entries = {}, {}, {}                 # built: (service, field, price) -> hashes of the codes it stands under
    for r in canonical_rows(canonical):
        k, codes = service(r), frozenset(h64(code(c)) for c in r["codes"])
        for c in codes or (None,): entries.setdefault((k, c), set()).add(codes)      # by code: one description can have 54,065 entries (060011)
        rate_sums((k, codes), r, sums)
        for f, n in r["prices"].items():
            if n is not None: built.setdefault(h64(k, f, n), set()).update(codes)
    want, stated, count, placed = {}, set(), 0, {}
    for r in rows(source):
        count += 1; k = service(r)
        codes = tuple(dict.fromkeys(h64(code(c)) for c in r["codes"]))
        if any(n for _, n in r["rates"]):
            if (k, codes) not in placed: placed[k, codes] = place(codes, {h64(code(c)) for c in r["revenue"]},
                                                                                     set().union(*(entries.get((k, c), ()) for c in (*codes, None))))
            if placed[k, codes] is None: return {"ok": False, "why": f"no single entry of the build fits the codes of {str(r['desc'])[:60]}"}
            rate_sums((k, placed[k, codes]), r, want)
        for f, n in r["prices"].items():
            if n is None: continue
            key = h64(k, f, n); stated.add(key)
            if key not in built: return {"ok": False, "why": f"the file states {f} {n} for {str(r['desc'])[:60]}, the build does not"}
            if codes and built[key] and built[key].isdisjoint(codes):
                return {"ok": False, "why": f"{f} {n} for {str(r['desc'])[:60]} stands under another code in the build"}
    if not count: return {"ok": False, "why": "no rows read"}
    if set(built) - stated: return {"ok": False, "why": "the build states a price the file does not"}
    if misplaced(placed): return {"ok": False, "why": "payer rates stand under another charge number in the build"}
    if want != sums:
        n = sum(want.get(k) != sums.get(k) for k in {*want, *sums})
        return {"ok": False, "why": f"payer rates differ on {n} services"}
    return {"ok": True, "rows": count, "rates": sum(n for n, _ in want.values())}


def safe(source, canonical):
    try: return check(source, canonical)
    except Exception as e: return {"ok": False, "why": f"{type(e).__name__}: {e}"[:200]}


def limited(source, canonical):
    """safe() in a process of its own: a file that needs too much memory or time is "not ok", and the build goes on."""
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), source, canonical], capture_output=True, text=True, timeout=SECONDS,
                           preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY)))
        return json.loads(r.stdout)
    except Exception as e: return {"ok": False, "why": f"the check did not finish: {type(e).__name__}"}


if __name__ == "__main__":
    print(json.dumps(safe(*sys.argv[1:3])))
