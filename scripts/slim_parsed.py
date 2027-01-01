#!/usr/bin/env python3
"""Slim parsed MRF JSONs for site bundling.

For each parsed/<ccn>.json:
 - Keep only displayable items with a code (CPT/HCPCS/DRG/MS-DRG/REV/CDM)
 - Drop rows that repeat another published row exactly
 - Truncate descriptions to 100 chars
 - Output to public/data/prices/<ccn>.json (compact)

Also builds:
 - public/data/prices/index.json — CCN -> {n_items, top_codes}
 - public/data/cpt-index.json    — CPT code -> [{ccn, gross, cash, payers_count}]
"""
import hashlib, json, os, sys, glob, re, gzip, subprocess, tempfile, atexit, io
from collections import defaultdict
from site_data_metrics import price_index_metrics, refresh_summary_metrics, rows_by_ccn
import shutil
import slim_kernel

# zstd binary for compressing the multi-GB CPT temp spill files (~6x smaller).
# Without it the uncompressed spills (~9 GB transient) overrun a disk-tight box
# (2026-06-08: mem_guard killed the run on the 3 GB free-disk floor). Falls back
# to plain text when zstd is unavailable.
_ZSTD = '/opt/homebrew/bin/zstd' if os.path.exists('/opt/homebrew/bin/zstd') else None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, 'data', 'parsed')
OUT_DIR = os.path.join(ROOT, 'public', 'data', 'prices')
INDEX = os.path.join(OUT_DIR, 'index.json')
CPT_INDEX = os.path.join(ROOT, 'public', 'data', 'cpt-index.json')
# Side-car accumulators consumed by scripts/build_aggregates.py.
# JSONL = one record per (ccn, raw_payer) tuple; rebuilt every full slim run.
PAYER_RAW_JSONL = os.path.join(ROOT, 'data', '_payer_raw.jsonl')
COMPLIANCE_JSONL = os.path.join(ROOT, 'data', '_compliance_per_hospital.jsonl')

os.makedirs(OUT_DIR, exist_ok=True)
os.makedirs(os.path.dirname(PAYER_RAW_JSONL), exist_ok=True)


# ─────────────────────────────────────────────────────────────────────────────
# 45 CFR § 180 compliance scoring
#
# Six required elements per the regulation. We weight them so the compliance
# grade reflects what's actually useful to a patient: presence of MRF, the four
# price types (gross / cash / payer-specific / min-max), and free public access.
# ─────────────────────────────────────────────────────────────────────────────
COMPLIANCE_WEIGHTS = {
    'mrf':         25,  # MRF file exists and is machine-readable
    'gross':       15,  # Standard charges (gross) present on >= 80% of items
    'cash':        15,  # Discounted cash price present on >= 50% of items
    'payer_rates': 20,  # Payer-specific negotiated rates present on >= 50% of items
    'min_max':     15,  # De-identified min AND max negotiated charges on >= 50% of items
    'free_access': 10,  # Source URL responded 200 without auth/PII
}


def grade_for(score):
    if score >= 90: return 'A'
    if score >= 80: return 'B'
    if score >= 70: return 'C'
    if score >= 60: return 'D'
    return 'F'


def compute_compliance(slim_items, mrf_alive=True, free_access=True):
    """Return a compliance dict per 45 CFR § 180."""
    n = len(slim_items)
    if n == 0:
        return {
            'score': 0,
            'grade': 'F',
            'elements': {k: False for k in COMPLIANCE_WEIGHTS},
            'item_count': 0,
        }
    gross_n = sum(1 for it in slim_items if it.get('gross') is not None)
    cash_n = sum(1 for it in slim_items if it.get('cash') is not None)
    payers_n = sum(1 for it in slim_items if (it.get('pc') or 0) > 0)
    minmax_n = sum(1 for it in slim_items if it.get('min') is not None and it.get('max') is not None)

    elements = {
        'mrf': bool(mrf_alive) and n > 0,
        'gross': gross_n / n >= 0.80,
        'cash': cash_n / n >= 0.50,
        'payer_rates': payers_n / n >= 0.50,
        'min_max': minmax_n / n >= 0.50,
        'free_access': bool(free_access),
    }
    score = sum(w for k, w in COMPLIANCE_WEIGHTS.items() if elements.get(k))
    return {
        'score': score,
        'grade': grade_for(score),
        'elements': elements,
        'coverage': {
            'gross_pct':  round(100 * gross_n / n, 1),
            'cash_pct':   round(100 * cash_n / n, 1),
            'payer_pct':  round(100 * payers_n / n, 1),
            'minmax_pct': round(100 * minmax_n / n, 1),
        },
        'item_count': n,
    }

# Codes worth surfacing in per-hospital display files. Blank code_type rows
# from current parsers are hospital charge-master lines, so expose them as CDM.
DISPLAY_TYPES = {'CPT', 'HCPCS', 'DRG', 'MS-DRG', 'REV', 'CDM'}
CPT_INDEX_TYPES = {'CPT', 'HCPCS'}


def detect_code_type(code):
    value = str(code or '').strip().upper()
    if re.fullmatch(r'\d{5}', value):
        return 'CPT'
    if re.fullmatch(r'[A-Z]\d{4}', value):
        return 'HCPCS'
    if re.fullmatch(r'\d{3}', value):
        return 'DRG'
    if re.fullmatch(r'\d{1,4}-\d{1,4}', value):
        return 'MS-DRG'
    return 'CDM'


def normalize_display_type(code, code_type):
    normalized = str(code_type or '').strip().upper().replace(' ', '').replace('_', '-')
    aliases = {
        'CPT': 'CPT',
        'HCPCS': 'HCPCS',
        'DRG': 'DRG',
        'MS-DRG': 'MS-DRG',
        'MSDRG': 'MS-DRG',
        'REV': 'REV',
        'REVCODE': 'REV',
        'RC': 'REV',
        'CDM': 'CDM',
        'CHARGECODE': 'CDM',
    }
    if normalized in aliases:
        return aliases[normalized]
    if normalized in {'', 'CODE', 'BILLINGCODE', 'PROCEDURECODE', 'CPT-HCPCS', 'CPTHCPCS', 'CPTHCPCSCODE'}:
        return detect_code_type(code)
    return code_type


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {'1', 'true', 'yes', 'on'}


def selected_ccns():
    ccns = {
        ccn.strip()
        for ccn in os.environ.get('CCNS', '').replace(',', ' ').split()
        if ccn.strip()
    }
    ccns_file = os.environ.get('CCNS_FILE', '').strip()
    if ccns_file and os.path.exists(ccns_file):
        with open(ccns_file) as handle:
            for line in handle:
                ccn = line.strip()
                if ccn:
                    ccns.add(ccn)
    return ccns


def display_code_and_type(item):
    code = (item.get('code') or '').strip()
    code_type = (item.get('code_type') or '').strip().upper() or 'CDM'
    desc = (item.get('description') or '').strip()
    payer_rates = item.get('payer_rates') or []
    gross = item.get('gross_charge')
    cash = item.get('cash_discount')
    code_type = normalize_display_type(code, code_type)
    if not code and desc and (gross is not None or cash is not None or payer_rates):
        code = desc[:48]
        code_type = 'CDM'
    # Vendor-specific code_types (LOCAL, CHRGCD, PERDIEM, PERCASE, STANDARD,
    # PHARMACY, single-letter codes like 'C'/'H', etc.) carry real CDM data
    # with valid gross_charge / cash_discount / payer_rates. Normalize them to
    # 'CDM' so they survive the DISPLAY_TYPES filter at the slim step. Without
    # this, ~10 hospitals (200K+ items each) get dropped at the filter despite
    # having complete price data. See Tier 1 of the 2026-05-19 coverage-gap fix.
    if (
        code
        and code_type not in DISPLAY_TYPES
        and (gross is not None or cash is not None or payer_rates or only_min_max(item))
    ):
        code_type = 'CDM'
    return code, code_type


def only_min_max(item):
    """A row with a minimum or maximum and no list price, cash price or payer rate (230195: 7,698 payer rows
    that state a percentage). It is shown only beside a priced row of the same service and description, and
    only from a file with one row per payer, where the parser split it off that service. Other files hold
    percentages in such rows (180016: "50.0", and 300,209 for a test of a few thousand dollars)."""
    return (item.get('gross_charge') is None and item.get('cash_discount') is None and not item.get('payer_rates')
            and (item.get('min_negotiated') is not None or item.get('max_negotiated') is not None))


def service_key(code, item):
    """The service a dated historical charge belongs to: it conflicts with another charge of the same service."""
    return (code, item.get('billing_class', ''), item.get('setting', ''), item.get('local_code') or '')


def cpt_index_rows(rows):
    """CPT-index rows for one hospital: one per (code, billing class, setting), so a hospital that lists one
    code for thousands of supplies cannot fill that code's list. The row with the most payers stands for them,
    the first of equals; rows under a hospital's own local code count only when there is no other."""
    rows = [row for row in rows if row.get('type') in CPT_INDEX_TYPES]
    key = lambda row: (row.get('code'), row.get('bc'), row.get('s'))
    native = {key(row) for row in rows if 'lc' not in row}
    chosen = {}
    for row in rows:
        k = key(row)
        if 'lc' in row and k in native:
            continue
        if k not in chosen or row.get('pc', 0) > chosen[k].get('pc', 0):
            chosen[k] = row
    return list(chosen.values())

requested_ccns = selected_ccns()
keep_stale = env_bool('SLIM_KEEP_STALE', bool(requested_ccns))
merge_index = env_bool('SLIM_MERGE_INDEX', bool(requested_ccns))
index_from_prices = env_bool('SLIM_INDEX_FROM_PRICES', False)

summary_by_ccn = {}
if merge_index and os.path.exists(INDEX):
    try:
        with open(INDEX) as handle:
            existing_index = json.load(handle)
        summary_by_ccn = rows_by_ccn(existing_index.get('hospitals', []), 'prices/index')
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError('cannot merge prices: existing index is unreadable; refusing to discard its hospitals') from error

cpt_index = defaultdict(list)
generated_ccns = set()

# ── Bounded CPT-index accumulation (OOM fix — 2026-06-07 kernel panic) ────────
# The old code appended a fat dict per CPT/HCPCS line-item to an in-RAM
# defaultdict(list). On the full corpus that is ~9–15M dicts → ~12 GB RSS, which
# Jetsam-killed the 16 GB mac mini and tripped the WindowServer watchdog →
# kernel panic. Instead, on a full run we STREAM each entry to a temp file as
# `code\t<seq>\t<json>` (O(1) memory) and keep only a per-code coverage Counter.
# After the per-hospital pass we external-`sort` the temp file by (code, seq) and
# stream it back grouped by code (holding ≤2001 entries at a time) to rebuild the
# byte-identical cpt-index.json + _cpt_detail_raw.jsonl. The `seq` counter
# preserves the original append order so entries[0].desc/type are unchanged.
#
# Only the full run (no CCN filter) rebuilds the cross-corpus files, so the temp
# file is only created there. The index_from_prices path (env-gated, not used by
# the weekly refresh) keeps the in-RAM cpt_index above.
_stream_cpt = (not requested_ccns) and (not index_from_prices)
_cpt_stream_handle = None
_cpt_stream_path = None
_cpt_coverage = {}   # code -> count; insertion-ordered for stable coverage sort
_cpt_seq = 0
_cpt_stream_zproc = None
if _stream_cpt:
    _sfx = '.tsv.zst' if _ZSTD else '.tsv'
    _stream_fd, _cpt_stream_path = tempfile.mkstemp(
        prefix='cpt_stream_', suffix=_sfx, dir=os.path.dirname(PAYER_RAW_JSONL)
    )
    if _ZSTD:
        # Pipe the entry stream through zstd on the way to disk so the spill stays
        # ~1/6 its raw size (the binding constraint on this mac mini is free disk).
        _sout = os.fdopen(_stream_fd, 'wb')
        _cpt_stream_zproc = subprocess.Popen([_ZSTD, '-q', '-3', '-T0'],
                                             stdin=subprocess.PIPE, stdout=_sout)
        _sout.close()  # the zstd child now owns the fd
        _cpt_stream_handle = io.TextIOWrapper(_cpt_stream_zproc.stdin, encoding='utf-8')
    else:
        _cpt_stream_handle = os.fdopen(_stream_fd, 'w')

    def _cleanup_cpt_stream():
        # Belt-and-suspenders: remove the temp TSV if the run dies before the
        # rebuild block runs its own cleanup. Safe to call twice.
        if _cpt_stream_path and os.path.exists(_cpt_stream_path):
            try:
                os.remove(_cpt_stream_path)
            except OSError:
                pass
    atexit.register(_cleanup_cpt_stream)

# Side-car accumulators. Truncate on full runs (no CCN filter) so we don't
# carry stale records across rebuilds. On targeted runs (CCNS=...), append.
_full_run = not requested_ccns
if _full_run:
    open(PAYER_RAW_JSONL, 'w').close()
    open(COMPLIANCE_JSONL, 'w').close()
payer_raw_handle = open(PAYER_RAW_JSONL, 'a')
compliance_handle = open(COMPLIANCE_JSONL, 'a')

# Read both uncompressed and gzipped parsed files. After ingest, files may be
# transparently gzipped to .json.gz to keep data/parsed/ from accumulating.
# When both .json and .json.gz exist for the same CCN, the .json is the fresh
# parse (mrf_parse writes uncompressed); prefer it over the stale .gz so a
# re-ingest doesn't get shadowed.


def _ccn_from_path(p):
    base = os.path.basename(p)
    if base.endswith('.json.gz'):
        return base[:-len('.json.gz')]
    if base.endswith('.json'):
        return base[:-len('.json')]
    return base


_by_ccn = {}
for _p in glob.glob(os.path.join(SRC, '*.json')) + glob.glob(os.path.join(SRC, '*.json.gz')):
    _ccn = _ccn_from_path(_p)
    # Prefer .json (fresh) over .json.gz (stale) when both exist.
    if _ccn not in _by_ccn or not _p.endswith('.gz'):
        _by_ccn[_ccn] = _p
parsed_paths = sorted(_by_ccn.values())

if requested_ccns:
    parsed_paths = [p for p in parsed_paths if _ccn_from_path(p) in requested_ccns]

# Auto-gzip raw parsed files after a successful slim, unless disabled. This
# turns data/parsed/ into a transient scratch dir instead of a 100+ GB
# accumulator. Disable with SLIM_NO_GZIP=1 for debug runs.
_auto_gzip = not env_bool('SLIM_NO_GZIP', False)

# Rust kernel (hl-slim) does parse/slim/hash for the files it can reproduce
# exactly; every other file runs through the Python body below.
_kernel = None
if not index_from_prices:
    _kernel = slim_kernel.Kernel(parsed_paths, _ccn_from_path, os.path.dirname(PAYER_RAW_JSONL),
                                 _stream_cpt, os.path.abspath(__file__))

for _file_index, path in enumerate(parsed_paths):
    ccn = _ccn_from_path(path)
    _cpt_seq = _file_index * slim_kernel.SEQ_STRIDE
    done = _kernel.take(_file_index, OUT_DIR) if _kernel else None
    if done:
        generated_ccns.add(ccn)
        print(f"  {ccn}: {done['n']:>6} items {done['grade']}/{done['score']:>3}, {done['size']/1024:.1f} KB")
        if _auto_gzip and not path.endswith('.gz'):
            subprocess.run(['gzip', '-9', '-f', path], check=False)
        summary_by_ccn[ccn] = done['summary']
        compliance_handle.write(done['compliance_line'])
        with open(done['payer_file']) as handle:
            shutil.copyfileobj(handle, payer_raw_handle)
        os.remove(done['payer_file'])
        if _stream_cpt:
            with open(done['cpt_file']) as handle:
                shutil.copyfileobj(handle, _cpt_stream_handle, 1 << 20)
            os.remove(done['cpt_file'])
            for code, count in done['coverage']:
                _cpt_coverage[code] = _cpt_coverage.get(code, 0) + count
        continue
    try:
        opener = gzip.open if path.endswith('.gz') else open
        with opener(path, 'rt') as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, gzip.BadGzipFile):
        continue
    items = data.get('items', [])
    # Every row a reader could tell apart is published. Two rows are one only when the whole published row is
    # the same. Until 2026-12-31 one row was kept per (code, billing class, setting, local code): services
    # sharing a code lost their prices.
    seen = set()
    kept = []
    skipped_missing_code = 0
    skipped_unpriced = 0
    skipped_type = 0
    skipped_repeat = 0
    first_gross = {}
    historical_keys = set()
    differing_gross = set()
    priced_services = set()
    for it in items:
        code, code_type = display_code_and_type(it)
        if not code:
            skipped_missing_code += 1
            continue
        # A row needs a list price, a cash price or a payer rate, or a priced row of its service beside it
        gross = it.get('gross_charge')
        cash = it.get('cash_discount')
        payer_rates = it.get('payer_rates') or []
        bounds_only = only_min_max(it)
        if gross is None and cash is None and not payer_rates and not bounds_only:
            skipped_unpriced += 1
            continue
        if code_type not in DISPLAY_TYPES:
            skipped_type += 1
            continue
        service = service_key(code, it)
        if it.get('gross_charge_source'):
            historical_keys.add(service)
        # A row without a list price is not another charge.
        if gross is not None and first_gross.setdefault(service, gross) != gross:
            differing_gross.add(service)
        # Compact payer rates: keep top 5 by rate_dollar
        payers = sorted(
            [p for p in payer_rates if p.get('rate_dollar')],
            key=lambda p: p.get('rate_dollar', 0),
            reverse=True
        )[:5]
        rec = {
            'code': code,
            'type': code_type,
            'desc': (it.get('description') or '')[:100],
            'gross': gross,
            'cash': cash,
            'min': it.get('min_negotiated'),
            'max': it.get('max_negotiated'),
            'pc': len(payer_rates),
        }
        if payers:
            rec['payers'] = [{'p': p['payer'][:40], 'r': p['rate_dollar']} for p in payers]
        if isinstance(it.get('gross_charge_source'), dict):
            rec['gross_charge_source'] = it['gross_charge_source']
        if it.get('billing_class'):
            rec['bc'] = it['billing_class'][:16]
        if it.get('setting'):
            rec['s'] = it['setting'][:3].lower()  # i/o
        if it.get('local_code'):
            rec['lc'] = str(it['local_code'])[:40]
        same = hashlib.blake2b(json.dumps(rec).encode(), digest_size=16).digest()
        if same in seen:
            skipped_repeat += 1
            continue
        seen.add(same)
        described = (service, code_type, it.get('description') or '')
        if not bounds_only:
            priced_services.add(described)
        kept.append((service, rec, described if bounds_only else None))

    # A service with a dated historical charge and another charge is not shown at all.
    historical_conflicts = historical_keys & differing_gross
    # Rows with only a minimum or maximum come last, so none stands for its code in the CPT index before a priced row.
    slim, bounds = [], []
    for service, rec, described in kept:
        if service in historical_conflicts:
            continue
        if described is None:
            slim.append(rec)
        elif described in priced_services and data.get('one_row_per_payer'):
            bounds.append(rec)
        else:
            skipped_unpriced += 1
    slim += bounds
    counts_by_type = defaultdict(int)
    for rec in slim:
        counts_by_type[rec['type']] += 1
    index_rows = {id(rec) for rec in cpt_index_rows(slim)}   # chosen in the order of the hospital's file

    # Sort by gross desc for "most expensive" view
    slim.sort(key=lambda x: -(x['gross'] or 0))
    cpt_indexed = sum(1 for it in slim if it['type'] in CPT_INDEX_TYPES)

    # 45 CFR § 180 compliance score for this hospital.
    # mrf_alive: we got here via parsed/<ccn>.json so the MRF was live at parse time.
    # free_access: assume true unless source HTTP recorded a challenge; refined later
    # by build_aggregates.py joining mrf_probe.alive flags.
    compliance = compute_compliance(slim, mrf_alive=True, free_access=True)

    out = {
        'ccn': ccn,
        'hospital_name': data.get('hospital_name', ''),
        'source_url': data.get('source_url', ''),
        'fetched_at': data.get('fetched_at', ''),
        'source_updated': data.get('source_updated', ''),
        'format': data.get('format_detected', ''),
        'n_total_raw': data.get('row_count', 0),
        'n_slim': len(slim),
        'compliance': compliance,
        'counts': {
            'raw': len(items),
            'source_rows': data.get('row_count', 0),
            'display': len(slim),
            'cpt_indexed': cpt_indexed,
            'by_type': dict(sorted(counts_by_type.items())),
            'skipped': {
                'missing_code': skipped_missing_code,
                'unpriced': skipped_unpriced,
                'unsupported_type': skipped_type,
                'repeated_row': skipped_repeat,
                'conflicting_historical_gross': len(historical_conflicts),
            },
        },
        'items': slim,
    }
    out_path = os.path.join(OUT_DIR, f"{ccn}.json")
    with open(out_path, 'w') as f:
        f.write(json.dumps(out, separators=(',', ':')))
    generated_ccns.add(ccn)
    sz = os.path.getsize(out_path)
    print(f"  {ccn}: {len(slim):>6} items {compliance['grade']}/{compliance['score']:>3}, {sz/1024:.1f} KB")

    # Raw parsed file has been consumed — gzip it so data/parsed/ stays bounded.
    # No-op if already .gz. Failure is non-fatal; the priced file is the artifact.
    if _auto_gzip and not path.endswith('.gz'):
        subprocess.run(['gzip', '-9', '-f', path], check=False)

    summary_by_ccn[ccn] = {
        'ccn': ccn,
        'n': len(slim),
        'name': out['hospital_name'],
        'counts': out['counts']['by_type'],
        'cpt_indexed': cpt_indexed,
        'compliance': compliance,
    }

    # Compliance side-car (one line per hospital), consumed by build_aggregates.py
    compliance_handle.write(json.dumps({
        'ccn': ccn,
        'name': out['hospital_name'],
        'compliance': compliance,
    }) + '\n')

    # Per-payer raw aggregate: emit one line per (ccn, raw_payer) pair with
    # rate stats. build_aggregates.py canonicalizes the raw_payer string.
    payer_acc = defaultdict(lambda: {'n_items': 0, 'rates': []})
    for it in slim:
        for p in (it.get('payers') or []):
            raw_name = p.get('p') or ''
            rate = p.get('r')
            agg = payer_acc[raw_name]
            agg['n_items'] += 1
            if isinstance(rate, (int, float)) and rate > 0:
                agg['rates'].append(rate)
    for raw_name, agg in payer_acc.items():
        rates = sorted(agg['rates'])
        rec = {
            'ccn': ccn,
            'raw_payer': raw_name,
            'n_items': agg['n_items'],
            'n_rates': len(rates),
        }
        if rates:
            rec['min'] = rates[0]
            rec['max'] = rates[-1]
            rec['median'] = rates[len(rates) // 2]
        payer_raw_handle.write(json.dumps(rec) + '\n')

    # Add to CPT index. Keep payer_max scalar for backwards compat with the
    # current cpt-index.json shape, AND attach top-5 raw payer rates so
    # build_aggregates.py can emit cpt-detail/{code}.json with payer breakdowns.
    #
    # On a full run we STREAM each entry to the temp TSV (O(1) RAM) instead of
    # appending to an in-RAM dict (the 2026-06-07 OOM). The entry dict built here
    # is byte-for-byte the same one the old code accumulated; only WHERE it lives
    # changed. The index_from_prices path still uses the in-RAM cpt_index below.
    for it in slim:
        if id(it) not in index_rows:
            continue
        payers_full = it.get('payers') or []
        payer_max = max((p.get('r') for p in payers_full if p.get('r') is not None), default=None)
        entry = {
            'ccn': ccn,
            'gross': it.get('gross'),
            'cash': it.get('cash'),
            'min': it.get('min'),
            'max': it.get('max'),
            'type': it.get('type'),
            'pc': it.get('pc', 0),
            'payer_max': payer_max,
            'desc': it.get('desc', ''),
            'payers_top5': payers_full[:5],  # consumed by build_aggregates.py
        }
        if _stream_cpt:
            code = it['code']
            _cpt_stream_handle.write(f"{code}\t{_cpt_seq}\t{json.dumps(entry)}\n")
            _cpt_seq += 1
            _cpt_coverage[code] = _cpt_coverage.get(code, 0) + 1
        else:
            cpt_index[it['code']].append(entry)

if index_from_prices:
    summary_by_ccn = {}
    cpt_index = defaultdict(list)
    for price_path in sorted(glob.glob(os.path.join(OUT_DIR, '*.json'))):
        ccn = os.path.basename(price_path).replace('.json', '')
        if ccn == 'index':
            continue
        try:
            with open(price_path) as handle:
                price_data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        items = price_data.get('items') or []
        counts = price_data.get('counts') or {}
        by_type = counts.get('by_type') or {}
        cpt_indexed = sum(1 for item in items if item.get('type') in CPT_INDEX_TYPES)
        summary = {
            'ccn': ccn,
            'n': len(items),
            'name': price_data.get('hospital_name', ''),
            'counts': by_type,
            'cpt_indexed': cpt_indexed,
        }
        # Surface compliance (added 2026-05-13). Authoritative source: per-hospital
        # slim file. Falls back to recomputing from items if the file was produced
        # by an older slim_parsed run that didn't emit it.
        compliance = price_data.get('compliance')
        if not compliance:
            compliance = compute_compliance(items, mrf_alive=True, free_access=True)
            # Backfill compliance into the slim file in place so future reads are cheap.
            try:
                price_data['compliance'] = compliance
                with open(price_path, 'w') as wh:
                    wh.write(json.dumps(price_data, separators=(',', ':')))
            except OSError:
                pass
        summary['compliance'] = compliance
        # Also write to compliance side-car so build_aggregates.py sees it.
        compliance_handle.write(json.dumps({
            'ccn': ccn,
            'name': price_data.get('hospital_name', ''),
            'compliance': compliance,
        }) + '\n')
        summary_by_ccn[ccn] = summary
        for item in cpt_index_rows(items):
            payer_max = None
            if item.get('payers'):
                payer_max = max((payer.get('r') for payer in item['payers'] if payer.get('r') is not None), default=None)
            cpt_index[item.get('code', '')].append({
                'ccn': ccn,
                'gross': item.get('gross'),
                'cash': item.get('cash'),
                'min': item.get('min'),
                'max': item.get('max'),
                'type': item.get('type'),
                'pc': item.get('pc', 0),
                'payer_max': payer_max,
            })

ccn_summaries = [summary_by_ccn[ccn] for ccn in sorted(summary_by_ccn)]
price_index_metrics([], ccn_summaries)
with open(INDEX, 'w') as f:
    f.write(json.dumps({'hospitals': ccn_summaries}, separators=(',', ':')))
refresh_summary_metrics(os.path.dirname(OUT_DIR), ccn_summaries)

if not keep_stale:
    for stale_path in glob.glob(os.path.join(OUT_DIR, '*.json')):
        stale_ccn = os.path.basename(stale_path).replace('.json', '')
        if stale_ccn == 'index' or stale_ccn in generated_ccns:
            continue
        os.remove(stale_path)
        print(f"  removed stale preview {stale_ccn}.json")

# Trim CPT index to top codes by coverage. Strip the heavy payers_top5/desc
# fields here — they live in cpt-detail/{code}.json (built by build_aggregates.py).
#
# CPT_INDEX_ENTRY_CAP: cap the number of per-hospital entries kept per code.
# Without a cap, public/data/cpt-index.json balloons to ~650 MB (6.1M entries,
# median 1,133 hospitals/code) — far too large to serve as the /api/cpt-index
# response. The homepage CPT search (public/home-client.js renderCptCodeResult)
# only ever renders entries.slice(0, 25), so 25 is the evidence-driven cap that
# preserves the full expanded table byte-for-byte. Entries are sorted
# gross-present-first then gross-descending so the most useful price
# comparisons survive the cap. The uncapped per-code hospital breakdown lives
# in cpt-detail/{code}.json (build_aggregates.py, MAX_HOSPITALS_PER_PROCEDURE).
# Regression context: a 2026-05-19 full slim produced a 650 MB cpt-index.json
# that could not be served — see _cpt_index_entry_sort_key below.
CPT_INDEX_ENTRY_CAP = 25


def _cpt_index_entry_sort_key(entry):
    """Sort cpt-index entries: gross-present first, then gross descending."""
    gross = entry.get('gross')
    if gross is None:
        return (1, 0.0)
    try:
        return (0, -float(gross))
    except (TypeError, ValueError):
        return (0, 0.0)


def _trim_cpt_index_entry(entry):
    """Strip heavy/empty fields from a single cpt-index entry.

    Drops payers_top5/desc (live in cpt-detail/{code}.json), None-valued keys,
    and pc==0 (the frontend coerces a missing pc to 0 via `Number(row.pc || 0)`,
    so omitting it is behaviour-identical and shrinks the JSON). ccn is always
    kept — it is the join key the homepage uses to resolve hospital names.
    """
    out = {}
    for k, v in entry.items():
        if k in ('payers_top5', 'desc'):
            continue
        if v is None:
            continue
        if k == 'pc' and v == 0:
            continue
        out[k] = v
    return out


# cpt-index.json and _cpt_detail_raw.jsonl are CROSS-CORPUS artifacts: they are
# only meaningful when accumulated over the FULL parsed corpus. On a targeted
# run (CCNS / CCNS_FILE set), cpt_index only contains entries from the handful
# of filtered files, so writing these files would TRUNCATE them to a near-empty
# subset. Regression — 2026-05-19: a 114-CCN targeted slim during the Tier-1
# coverage fix overwrote public/data/cpt-index.json with a tiny subset, which
# was uploaded to r2://hl-mrf-parsed/indexes/cpt-index.json, making the live
# /api/cpt-index pass-through serve `{}`. A targeted run must never touch these
# full-corpus files; only a full slim (no CCN filter) rebuilds them.
CPT_DETAIL_RAW = os.path.join(ROOT, 'data', '_cpt_detail_raw.jsonl')


def _emit_cpt_outputs(grouped):
    """Build cpt-index.json + _cpt_detail_raw.jsonl from a stream of
    (code, entries) groups presented in COVERAGE-DESCENDING order.

    `grouped` yields each code exactly once with its full entries list in the
    ORIGINAL append order (so entries[0].desc/type are unchanged). This is the
    single rebuild path shared by the in-RAM index_from_prices branch and the
    streaming full-run branch; both feed groups in the same coverage order, so
    the byte output is identical to the legacy `cpt_arr[:N]` slices.

    Returns the trimmed cpt-index dict (or None semantics handled by caller).
    """
    trimmed_local = {}
    with open(CPT_DETAIL_RAW, 'w') as detail_f:
        for rank, (code, entries) in enumerate(grouped):
            if rank < 5000:
                capped = sorted(entries, key=_cpt_index_entry_sort_key)[:CPT_INDEX_ENTRY_CAP]
                trimmed_local[code] = [_trim_cpt_index_entry(e) for e in capped]
            if rank < 10000:
                detail_f.write(json.dumps({'code': code, 'entries': entries}) + '\n')
            else:
                break
    with open(CPT_INDEX, 'w') as f:
        f.write(json.dumps(trimmed_local, separators=(',', ':')))
    return trimmed_local


def _grouped_from_ram(cpt_index_dict):
    """Yield (code, entries) in coverage-desc order from the in-RAM dict.

    Stable sort on -len reproduces the legacy first-appearance tie-break.
    """
    for code, entries in sorted(cpt_index_dict.items(), key=lambda kv: -len(kv[1])):
        yield code, entries


def _grouped_from_stream(stream_path, coverage):
    """Yield (code, entries) in coverage-desc order from the on-disk TSV.

    `stream_path` holds `code\\t<seq>\\t<json>` lines (one per CPT/HCPCS entry,
    in original append order via the monotonic seq). We external-`sort` it by
    (code, seq) so each code's entries arrive contiguous and in original order,
    group them in Python (holding only ONE code's entries — <=2001), then re-emit
    the groups in coverage-descending order.

    To get coverage order without a second giant in-RAM buffer, we materialize
    each finished group's JSONL detail line into a small per-rank temp keyed by a
    zero-padded rank, then sort THAT (it is the size of the final detail-raw) and
    stream it back. Both sorts use gsort with a zstd-compressed scratch + spool so
    the disk footprint stays ~1/6 of the raw text (critical: the box has ~11 GB
    free). Falls back to BSD sort (uncompressed) if gsort/zstd are unavailable.
    """
    sort_bin = '/opt/homebrew/bin/gsort' if os.path.exists('/opt/homebrew/bin/gsort') else 'sort'
    have_zstd = _ZSTD is not None and sort_bin.endswith('gsort')
    rank_of = {}
    for r, (code, _cnt) in enumerate(sorted(coverage.items(), key=lambda kv: -kv[1])):
        rank_of[code] = r

    env = dict(os.environ, LC_ALL='C')
    sort_dir = os.path.dirname(stream_path)

    def _sort_cmd(key_args, infile=None):
        cmd = [sort_bin, '-t', '\t', *key_args, '-T', sort_dir]
        if have_zstd:
            cmd += ['--compress-program=zstd', '-S', '512M']
        if infile is not None:
            cmd += [infile]
        return cmd

    # Pass A: group entries by code (lexical), original order within code. The
    # stream spill may be zstd-compressed (.zst) — decompress it into the sort.
    _dec = None
    if _ZSTD and stream_path.endswith('.zst'):
        _dec = subprocess.Popen([_ZSTD, '-dc', stream_path],
                                stdout=subprocess.PIPE, env=env)
        proc = subprocess.Popen(
            _sort_cmd(['-k1,1', '-k2,2n']),
            stdin=_dec.stdout, stdout=subprocess.PIPE, env=env, text=True, bufsize=1 << 20,
        )
        _dec.stdout.close()
    else:
        proc = subprocess.Popen(
            _sort_cmd(['-k1,1', '-k2,2n'], stream_path),
            stdout=subprocess.PIPE, env=env, text=True, bufsize=1 << 20,
        )
    # Detail-raw lines, rank-prefixed, spilled to a temp we then sort by rank so
    # the final file is coverage-ordered (byte-identical to the legacy slice).
    _dsfx = '.tsv.zst' if _ZSTD else '.tsv'
    detail_fd, detail_tmp = tempfile.mkstemp(prefix='cpt_detail_', suffix=_dsfx, dir=sort_dir)
    _detail_zproc = None
    if _ZSTD:
        _dout = os.fdopen(detail_fd, 'wb')
        _detail_zproc = subprocess.Popen([_ZSTD, '-q', '-3', '-T0'],
                                         stdin=subprocess.PIPE, stdout=_dout)
        _dout.close()
        detail_tmp_h = io.TextIOWrapper(_detail_zproc.stdin, encoding='utf-8')
    else:
        detail_tmp_h = os.fdopen(detail_fd, 'w')
    try:
        cur_code = None
        cur_entries = []

        def _flush(code, entries):
            rank = rank_of.get(code)
            if rank is None or rank >= 10000:
                return
            line = json.dumps({'code': code, 'entries': entries})
            detail_tmp_h.write(f"{rank:06d}\t{line}\n")

        for raw in proc.stdout:
            code, _seq, payload = raw.rstrip('\n').split('\t', 2)
            if code != cur_code:
                if cur_code is not None:
                    _flush(cur_code, cur_entries)
                cur_code = code
                cur_entries = []
            cur_entries.append(json.loads(payload))
        if cur_code is not None:
            _flush(cur_code, cur_entries)
    finally:
        detail_tmp_h.close()
        if _detail_zproc is not None:
            _detail_zproc.wait()
        proc.stdout.close()
        proc.wait()
        if _dec is not None:
            _dec.wait()

    # Pass B: sort the rank-prefixed (zstd-compressed) detail temp by rank so
    # groups come out in coverage order, then yield them. Strip the rank prefix.
    _dec2 = None
    if _ZSTD and detail_tmp.endswith('.zst'):
        _dec2 = subprocess.Popen([_ZSTD, '-dc', detail_tmp],
                                 stdout=subprocess.PIPE, env=env)
        proc2 = subprocess.Popen(
            _sort_cmd(['-k1,1n']),
            stdin=_dec2.stdout, stdout=subprocess.PIPE, env=env, text=True, bufsize=1 << 20,
        )
        _dec2.stdout.close()
    else:
        proc2 = subprocess.Popen(
            _sort_cmd(['-k1,1n'], detail_tmp),
            stdout=subprocess.PIPE, env=env, text=True, bufsize=1 << 20,
        )
    try:
        for raw in proc2.stdout:
            _rank, line = raw.rstrip('\n').split('\t', 1)
            rec = json.loads(line)
            yield rec['code'], rec['entries']
    finally:
        proc2.stdout.close()
        proc2.wait()
        if _dec2 is not None:
            _dec2.wait()
        try:
            os.remove(detail_tmp)
        except OSError:
            pass


trimmed = None
if requested_ccns:
    print(
        "\ntargeted run (CCNS filter): skipping cross-corpus rebuild of "
        "cpt-index.json + _cpt_detail_raw.jsonl (would truncate them)"
    )
elif _stream_cpt:
    # Streaming full-run rebuild (OOM fix). Close the temp writer, then group +
    # emit from disk in bounded memory.
    if _cpt_stream_handle is not None:
        _cpt_stream_handle.close()
    if _cpt_stream_zproc is not None:
        _cpt_stream_zproc.wait()  # flush + finish the zstd writer before reading
    try:
        trimmed = _emit_cpt_outputs(_grouped_from_stream(_cpt_stream_path, _cpt_coverage))
    finally:
        if _cpt_stream_path and os.path.exists(_cpt_stream_path):
            try:
                os.remove(_cpt_stream_path)
            except OSError:
                pass
else:
    # index_from_prices full run (env-gated, not the weekly path): cpt_index is
    # in RAM. Reuse the shared emitter so the output is byte-identical.
    trimmed = _emit_cpt_outputs(_grouped_from_ram(cpt_index))

# Close side-cars
payer_raw_handle.close()
compliance_handle.close()

print(f"\nindex: {INDEX} ({os.path.getsize(INDEX)/1024:.1f} KB)")
if trimmed is not None:
    print(f"cpt-index: {CPT_INDEX} ({os.path.getsize(CPT_INDEX)/1024:.1f} KB, {len(trimmed)} CPTs)")
    print(f"cpt-detail-raw: {CPT_DETAIL_RAW} ({os.path.getsize(CPT_DETAIL_RAW)/1024:.1f} KB)")
print(f"payer-raw:     {PAYER_RAW_JSONL} ({os.path.getsize(PAYER_RAW_JSONL)/1024:.1f} KB)")
print(f"compliance:    {COMPLIANCE_JSONL} ({os.path.getsize(COMPLIANCE_JSONL)/1024:.1f} KB)")
