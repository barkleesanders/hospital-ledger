#!/usr/bin/env python3
"""process_submissions — processor for hospital-submitted MRFs (Oracle timer hl-submissions).

Claims submissions uploaded through hospitalledger.com/submit (records in R2 bucket hl-mrf-parsed
under submissions/<id>/, reached through the hl-publish Worker), and for each one:

  1. downloads the raw file, hashing it (SHA-256) as it lands;
  2. parses it with the native fleet parser (hl-ingest) in a throwaway container, the parser and
     container the publisher uses. It reads the whole source or fails: its receipt is the
     completeness evidence;
  3. extracts the identity INSIDE the file (JSON header fields / CSV metadata rows) and gates it
     against the claimed CCN's registry identity: VERIFIED / MISMATCH / UNVERIFIABLE. The
     submitter's form answers are claims, never proof;
  4. validates against CMS v3.0.0 expectations: the official CMS validator CLI when it runs (its
     outcome is reported either way), plus fleet checks over the parsed items;
  5. builds a normalized CMS-template (v3.0.0 JSON) file from the hospital's own data and uploads
     report + file back to R2 for the submitter to download;
  6. decides whether the submission qualifies for a listing: opted in, control of the website
     proved, that domain on file for the CCN, identity VERIFIED, source read whole, priced items,
     not already listed. A qualifying one is recorded `publish_deferred` and alerted: a person
     publishes it. This script never writes a verdict, a price page or an index.

No R2 deletes; CCN 150042 is refused before anything else. One run at a time (LOCK), and a file is
processed only while no publisher batch runs: both use RAM-backed work disks. Uploaded files are
untrusted: the parser and the CMS validator read them in containers that hold no token.
A fault of this host puts the record back to `uploaded`; only a fault of the file fails it.

Usage: process_submissions.py [--id <submission-id>]
Env overrides: HL_REGISTRY_DB, HL_PUBLISH_URL, HL_PUBLISH_TOKEN.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile
from collections import Counter

_HERE = os.path.dirname(os.path.abspath(__file__))
# deployed, ops/probe and scripts/ share one folder; in a checkout they are apart
for _p in (os.path.join(_HERE, "..", "ops", "probe"), _HERE):
    sys.path.insert(0, _p)
import hl_admission  # noqa: E402  (the one admission function; INVENTORY M2)
import hl_disk  # noqa: E402  (the one disk limit)
import r2_cloud  # noqa: E402

PROCESSOR_VERSION = "2.0.0"

REGISTRY_DB = os.environ.get("HL_REGISTRY_DB") or os.path.expanduser(
    "~/.local/share/hl-state/hl-publish-tree/db/hospital_ledger.db")
HOLDS_FILE = os.path.expanduser("~/.local/share/hl-state/hl-fleet/adjudicated_holds.txt")
QUARANTINED_CCN = "150042"
NEVER_LISTED = {QUARANTINED_CCN, "050616"}
WORK_ROOT = "~/.local/share/hl-cloud"
WORK_PREFIX = "hl-submission-"          # work folders and containers; leftovers of a killed run are removed by name
LOCK = "~/.local/state/hl-probe/submissions.lock"
SITE_INDEX = "prices/index.json"

# What this host takes on: a larger source, or a parse that inflates past the canonical cap, stays
# `uploaded` and is alerted. Never a truncation, never a false failure sent to the submitter.
MAX_SOURCE_BYTES = 1024**3
MAX_CANONICAL_BYTES = 200 * 1024**2     # items are loaded whole: measured peak about 9 x this, the unit has 4 GiB
JSON_DOC_MAX = 100 * 1024**2            # above this the JSON header is read from the first MiB
CONSUMER_WAIT_S = 3600
# The official CMS validator loads the whole file in Node. Above this the report says it was skipped.
OFFICIAL_VALIDATOR_MAX = 200 * 1024**2
VALIDATOR = "@cmsgov/hpt-validator-cli"   # version and dependencies: ops/probe/cms-validator/package-lock.json
VALIDATOR_IMAGE = "node@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202"  # node 24 LTS
MAX_RUN_SECONDS = 900                   # no new file after this: one file takes at most ~2.5 h, the unit stops at 3 h
PARSER_LIMITS = {"tmpfs": 4 * 1024**3, "extra": ("--network", "none", "--memory", "6g", "--memory-swap", "6g")}
MAX_ATTEMPTS = 4                        # runs that died or hit a host fault before a person has to look
STALE_CLAIM_SECONDS = 2 * 3600
RETRY_SECONDS = 6 * 3600                # a file this host could not take is tried (and alerted) again after this
ALERT_CMD = os.path.expanduser("~/tools/fleet-alert/fleet_alert.py")


class BadFile(Exception):
    """The file itself cannot be processed. This and TooBig end a submission; any other error is this host's."""


class TooBig(Exception):
    """This host will never take the file: a person decides (`--id` runs it again after a limit is raised)."""


KNOWN_CODE_TYPES = {
    "CPT", "HCPCS", "ICD", "MS-DRG", "APR-DRG", "APC", "NDC", "RC",
    "CDT", "TRIS", "EAPG", "LOCAL", "OTHER",
}


def log(event, **kw):
    print(json.dumps({"event": event, **kw}, default=str), flush=True)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- R2 client

class Store:
    """The submissions/ prefix, through the hl-publish Worker (it cannot delete, nor write a raw upload)."""

    def _read(self, key, sink):
        r = r2_cloud.call("GET", "/o/" + r2_cloud.q(key), stream=True)
        if isinstance(r, tuple):
            if r[0] == 404:
                return None
            raise RuntimeError(f"GET {key} -> {r[0]}")
        h, n = hashlib.sha256(), 0
        with r:
            for chunk in iter(lambda: r.read(1 << 20), b""):
                sink.write(chunk)
                h.update(chunk)
                n += len(chunk)
            if n != int(r.headers["x-size"]):
                raise RuntimeError(f"GET {key}: truncated")
        return {"size": n, "sha256": h.hexdigest()}

    def get_json(self, key):
        import io
        buf = io.BytesIO()
        return json.loads(buf.getvalue()) if self._read(key, buf) else None

    def download(self, key, path):
        with open(path, "wb") as f:
            return self._read(key, f)

    def put_file(self, key, path):
        if not r2_cloud.put(path, key):
            raise RuntimeError(f"could not store {key}")

    def put_json(self, key, obj):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump(obj, f)
            f.flush()
            self.put_file(key, f.name)

    def put_record(self, rec):
        """Write the record over the version just read, keeping a site verification that landed since."""
        key = record_key(rec["id"])
        for _ in range(4):
            body, etag = r2_cloud.guard_fetch(key)
            if body is None:
                raise RuntimeError(f"{key} is gone")
            merge_verify(rec, json.loads(body))
            rec["updated_at"] = utcnow()
            status, _, out = r2_cloud.call("PUT", "/o/" + r2_cloud.q(key), json.dumps(rec).encode(),
                                           {"x-if-match": etag, "Content-Type": "application/octet-stream"})
            if status == 200:
                return
            if status != 412:
                raise RuntimeError(f"PUT {key} -> {status} {out[:200]!r}")
        raise RuntimeError(f"{key} keeps changing")

    def ids(self):
        out, cursor = [], ""
        while True:
            status, _, body = r2_cloud.call("GET", "/list/submissions?cursor=" + urllib.parse.quote(cursor, safe=""))
            if status != 200:
                raise RuntimeError(f"list submissions -> {status}")
            page = json.loads(body)
            out += page["ids"]
            cursor = page.get("cursor") or ""
            if not cursor:
                return sorted(set(out))


# ---------------------------------------------------------------- helpers

def alert(text, kind="failed"):
    """Queue one alert for a person. A failure to queue is loud in the unit's log, never silent."""
    r = subprocess.run([sys.executable, "-I", ALERT_CMD, "--source", "hl-submissions", "--kind", kind,
                        "--detail", "[Hospital Ledger] " + text], capture_output=True, text=True, timeout=90,
                       env=dict(os.environ, FLEET_ALERT_SSH="false"))
    log("submission-alert", queued=r.returncode == 0, text=text)
    return r.returncode == 0


def merge_verify(rec, fresh):
    """The website owns `verify`: always keep its newest value. A verification, or a different verified
    domain, that arrived after the listing was decided re-arms the listing."""
    new, old = fresh.get("verify") or {}, rec.get("verify") or {}
    if not new or new == old:
        return
    rec["verify"] = new
    decided = (rec.get("listing") or {}).get("status")
    if new.get("status") == "verified" and (
            decided == "awaiting_verification"
            or decided in ("refused", "publish_deferred") and new.get("domain") != old.get("domain")):
        rec["listing"] = {**rec["listing"], "status": "awaiting_processing", "reason": ""}
    log("submission-verify-merged", id=rec["id"])


def native_parse(raw_path, rec, workdir):
    """(format, items, declared date, in-file identity, receipt) from hl-ingest in a disposable container."""
    import cloud_consume as cc
    import mini_consume
    import sync_state
    ccn, run = rec["ccn_claimed"], os.path.join(workdir, "run")
    os.makedirs(os.path.join(run, "src"))
    shutil.copyfile(raw_path, os.path.join(run, "src", ccn))
    with open(os.path.join(run, "jobs.json"), "w") as f:
        json.dump([{"ccn": ccn, "name": rec["hospital_name_claimed"],
                    "url": f"https://hospitalledger.com/submit/status/{rec['id']}/{rec['filename']}"}], f)
    app, inside = "/Volumes/Share/app", "/Volumes/Share/run"
    box = cc.Box(WORK_PREFIX + rec["id"][:8], **PARSER_LIMITS)
    try:
        box.put(cc.HERE, app, ["reparse.py", "mini_consume.py", "normhash.py", "source_check.py", "reviewed_dates.json"])
        box.put(cc.LIB, app, ["hl-ingest"])
        box.put(os.path.join(sync_state.SOURCE, "hl-fleet", "data"), app, ["header_aliases.json"])
        box.put(run, inside, ["src", "jobs.json"])
        box.exec(["python3", app + "/reparse.py", inside, "--jobs", "1", "--no-validate"],
                 stdout=subprocess.DEVNULL, timeout=3600)
        box.get(inside, run, ["reparse.jsonl", "out"])
    finally:
        box.close()
    with open(os.path.join(run, "reparse.jsonl")) as f:
        res = json.loads(f.readline())
    if "norm_sha" not in res:
        skip = str(res.get("skip") or "")
        # A hold is an exception in reparse.py, a negative rc a killed parser (memory): not proof of a bad file.
        if not skip or skip.startswith("build rc=-"):
            raise RuntimeError("the parser did not finish: " + str(res.get("defer") or res.get("hold") or skip))
        raise BadFile("the file could not be parsed: " + skip)
    path = os.path.join(run, "out", ccn + ".json.gz")
    if mini_consume.raw_over(path, MAX_CANONICAL_BYTES):
        raise TooBig(f"the parsed file is over {MAX_CANONICAL_BYTES} bytes")
    with gzip.open(path, "rt") as f:
        d = json.load(f)
    with open(os.path.join(run, "out", ccn + ".rust-receipt.json")) as f:
        receipt = json.load(f)
    return d.get("format_detected") or "", d.get("items") or [], d.get("source_updated"), d.get("source_identity") or {}, receipt


def read_header(raw_path, filename, native, mp):
    """(in-file identity, where it was read)."""
    size = os.path.getsize(raw_path)
    with open(raw_path, "rb") as f:
        head = f.read(1 << 20)
        if head[:4] == b"PK\x03\x04":       # the detector wants a whole archive; a head is not one
            fmt = "zip" if not filename.lower().endswith((".xlsx", ".xlsm", ".ods")) else "xlsx"
        else:
            fmt, _ = mp.detect_format(head, filename)
        doc = head + f.read() if fmt == "json" and size <= JSON_DOC_MAX else None
    header, basis = {}, "none"
    if fmt == "json":
        try:
            header = extract_identity_json(mp.load_json_bytes(doc)) if doc else {}
        except Exception:
            header = {}
        basis = "full document header"
        if not header:
            header, basis = extract_identity_head(head), "first-1MiB head scan"
    elif fmt in ("csv", "tsv", "txt"):
        header, basis = extract_identity_csv(head, mp), "leading metadata rows"
    elif fmt == "zip":
        try:
            with zipfile.ZipFile(raw_path) as zf:
                members = [m for m in zf.namelist() if m.lower().endswith((".json", ".csv", ".tsv", ".txt"))]
                if members:
                    biggest = max(members, key=lambda m: zf.getinfo(m).file_size)
                    with zf.open(biggest) as f:
                        inner = f.read(1 << 20)
                    inner_fmt, _ = mp.detect_format(inner, biggest)
                    header = extract_identity_head(inner) if inner_fmt == "json" else extract_identity_csv(inner, mp)
                    basis = f"largest member {biggest}"
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError):
            pass
    if not (header.get("hospital_name") or "").strip() and not header.get("meta_cells") and native.get("hospital_name"):
        header["hospital_name"], basis = native["hospital_name"], "the parser's own header read"
        header.setdefault("address_text", native.get("hospital_address") or "")
    return header, basis


def registry():
    db = sqlite3.connect(REGISTRY_DB)
    db.row_factory = sqlite3.Row
    return db



# ------------------------------------------------------- identity from file

def extract_identity_json(data):
    """Identity fields from a parsed v2/v3 JSON document's header."""
    out = {}
    if not isinstance(data, dict):
        return out
    out["hospital_name"] = (
        data.get("hospital_name") or data.get("reporting_entity_name") or "")
    addr = data.get("hospital_address")
    if isinstance(addr, list):
        # Tenet-style serialization: a list of address strings (or of
        # address dicts). Flatten to text and parse like a string.
        parts = []
        for entry in addr:
            if isinstance(entry, dict):
                if not out.get("city"):
                    out["address"] = entry
                    out["city"] = entry.get("city", "")
                    out["state"] = entry.get("state", "")
                    out["zip"] = entry.get("zip_code") or entry.get("zip") or ""
                parts.append(", ".join(
                    str(entry.get(k, "")) for k in
                    ("street", "city", "state", "zip_code") if entry.get(k)))
            elif entry:
                parts.append(str(entry))
        addr = "; ".join(p for p in parts if p)
    if isinstance(addr, dict):
        out["address"] = addr
        out["city"] = addr.get("city", "")
        out["state"] = addr.get("state", "")
        out["zip"] = addr.get("zip_code") or addr.get("zip") or ""
    elif isinstance(addr, str) and addr:
        out["address_text"] = addr
        # "1309 N Flagler Dr, West Palm Beach, FL 33401" — corroboration
        # needs city/state/zip even when the address arrives as text.
        m = re.search(r",\s*([^,]{2,60}?)\s*,\s*([A-Z]{2})\s+(\d{5})"
                      r"(?:-\d{4})?\s*$", addr)
        if m:
            out.setdefault("city", m.group(1).strip())
            out.setdefault("state", m.group(2))
            out.setdefault("zip", m.group(3))
    # The CMS v3.0.0 template names the block license_information;
    # older files put a bare license_number at the top level.
    lic = data.get("license_information") or data.get("license_number")
    if isinstance(lic, dict):
        out["license"] = str(lic.get("license_number", "") or "")
        out["license_state"] = lic.get("state", "")
    elif lic:
        out["license"] = str(lic)
    out["version"] = str(data.get("version", "") or "")
    out["last_updated_on"] = str(data.get("last_updated_on", "") or "")
    out["reporting_entity_name"] = data.get("reporting_entity_name", "")
    return out


def extract_identity_head(raw_head):
    """Best-effort header identity from the first bytes of a large JSON
    file (v3 template files carry every header field before
    standard_charge_information). Basis is recorded by the caller."""
    text = raw_head.decode("utf-8", "replace")
    out = {}
    for key in ("hospital_name", "reporting_entity_name", "version",
                "last_updated_on"):
        m = re.search(rf'"{key}"\s*:\s*"([^"]{{0,200}})"', text)
        if m:
            out[key] = m.group(1)
    m = re.search(r'"license_number"\s*:\s*\{[^}]*"license_number"\s*:\s*"([^"]+)"', text)
    if m:
        out["license"] = m.group(1)
    m = re.search(r'"hospital_address"\s*:\s*\{([^}]*)\}', text)
    if m:
        blk = m.group(1)
        addr = {}
        for k in ("street_address", "city", "state", "zip_code"):
            mm = re.search(rf'"{k}"\s*:\s*"([^"]*)"', blk)
            if mm:
                addr[k] = mm.group(1)
        out["address"] = addr
        out["city"] = addr.get("city", "")
        out["state"] = addr.get("state", "")
        out["zip"] = addr.get("zip_code", "")
    return out


def extract_identity_csv(raw_head, mp):
    """CMS CSVs prepend metadata (hospital name / address / license as
    leading rows in the v3 tall template, or carry them in wide-template
    columns). We scan the leading rows' cells for what is actually
    there; absence is reported, never papered over."""
    text = raw_head.decode("utf-8", "replace")
    out = {"meta_cells": []}
    try:
        _, rows = mp.delimited_rows(text)
    except Exception:
        return out
    header_idx = mp.find_header_row(rows)
    meta = rows[:header_idx] if header_idx else rows[:6]
    cells = [c.strip() for row in meta for c in row if c and c.strip()]
    out["meta_cells"] = cells[:24]
    joined = " | ".join(cells)
    m = re.search(r"license[^0-9a-z]*[:#]?\s*([A-Za-z0-9-]{4,})", joined, re.I)
    if m:
        out["license"] = m.group(1)
    m = re.search(r"\b([A-Z]{2})\s+(\d{5})(?:-\d{4})?\b", joined)
    if m:
        out["state"] = m.group(1)
        out["zip"] = m.group(2)
    return out


def identity_gate(extracted, claimed_name, db, ccn, pm=None):
    """VERIFIED / MISMATCH / UNVERIFIABLE for the file's own identity
    against the claimed CCN's registry row.

    The decision is hl_admission.admit (INVENTORY M2): ACCEPT -> VERIFIED,
    REFUSE -> MISMATCH, UNPROVEN -> UNVERIFIABLE. `pm` is accepted for
    signature compatibility and is no longer consulted: the name tokenizer
    is the repo's own, so identity no longer depends on the Mini's copy."""
    row = db.execute("SELECT * FROM hospitals WHERE ccn = ?", (ccn,)).fetchone()
    if row is None:
        return "UNVERIFIABLE", f"CCN {ccn} is not in the CMS registry the fleet carries"
    seeds = db.execute(
        "SELECT entity_name_legal, entity_name_common FROM mrf_seed WHERE ccn = ?",
        (ccn,)).fetchall()
    aliases = [s[k] for s in seeds for k in ("entity_name_legal", "entity_name_common")
               if s[k]]
    registry_row = {"name": row["name"], "city": row["city"], "state": row["state"],
                    "zip": row["zip"], "aliases": aliases}
    source = dict(extracted)
    if not (source.get("hospital_name") or "").strip() and source.get("meta_cells"):
        # CSV: any registry-name candidate token-consistent with the
        # metadata cells counts as the file naming the facility.
        joined = " ".join(source["meta_cells"])
        for cand in [row["name"]] + aliases:
            if hl_admission.name_consistent(joined, [cand]):
                source["hospital_name"] = cand
                break
    v = hl_admission.admit(ccn, registry_row, source)
    if v.outcome == hl_admission.ACCEPT:
        return "VERIFIED", v.detail
    if v.outcome == hl_admission.UNPROVEN:
        if v.reason == hl_admission.R_NO_FILE_NAME:
            return ("UNVERIFIABLE",
                    "the file carries no in-file hospital identity (no JSON header "
                    "name, no CSV metadata naming the facility)")
        return "UNVERIFIABLE", v.detail
    if v.reason == hl_admission.R_NAME_MISMATCH:
        # Name a different facility? Check whether it matches ANOTHER
        # registry row — that is the mis-seed signature.
        name_in_file = (source.get("hospital_name") or "").strip()
        for other in db.execute("SELECT ccn, name FROM hospitals").fetchall():
            if other["ccn"] != ccn and hl_admission.name_consistent(
                    name_in_file, [other["name"]]):
                return ("MISMATCH",
                        f"the file's own header names '{name_in_file}', which is "
                        f"{other['name']} (CCN {other['ccn']}), not the claimed "
                        f"{row['name']} (CCN {ccn})")
    return "MISMATCH", v.detail


# --------------------------------------------------------------- validation

def fleet_findings(header, items, fmt, complete):
    """Plain-language findings vs CMS v3.0.0 MRF expectations, computed
    from the file's own header and the parsed items. Each finding names
    what CMS requires and what this file does — specifically."""
    F = []

    def add(sev, rule, msg, count=None, examples=None):
        f = {"severity": sev, "rule": rule, "message": msg}
        if count is not None:
            f["count"] = count
        if examples:
            f["examples"] = examples[:5]
        F.append(f)

    version = (header.get("version") or "").strip()
    if fmt == "json":
        if not version:
            add("error", "version-missing",
                "The file does not declare a template version. CMS requires "
                "the version field (current template: 3.0.0) in the file header.")
        elif version != "3.0.0":
            add("error", "version-not-current",
                f"The file declares version {version}; the current CMS "
                "machine-readable file template is 3.0.0.")
        if not (header.get("hospital_name") or "").strip():
            add("error", "hospital-name-missing",
                "The file header does not name the hospital. CMS requires "
                "hospital_name in the file header.")
        addr = header.get("address")
        if not (isinstance(addr, dict) and addr.get("city") and addr.get("state")) \
                and not header.get("address_text"):
            add("error", "hospital-address-missing",
                "The file header has no usable hospital_address (city/state). "
                "CMS requires the hospital's address in the file header.")
        if not (header.get("license") or "").strip():
            add("error", "license-missing",
                "The file header carries no hospital license number. CMS "
                "requires the license number (or an explanation in its place).")
    updated = (header.get("last_updated_on") or "").strip()
    if fmt == "json":
        if not updated:
            add("error", "last-updated-missing",
                "The file does not state last_updated_on. CMS requires the "
                "date the file was last updated.")
        else:
            try:
                d = dt.date.fromisoformat(updated[:10])
                if d > dt.date.today():
                    add("error", "last-updated-future",
                        f"last_updated_on ({updated}) is in the future.")
            except ValueError:
                add("error", "last-updated-invalid",
                    f"last_updated_on ('{updated}') is not a valid date.")
    if not complete:
        add("error", "completeness-mismatch",
            "The parser did not confirm that it read the whole file.")
    if not items:
        add("error", "no-items",
            "No charge items could be parsed from this file at all.")
        return F

    def has_price(it):
        return bool(it.get("gross_charge") or it.get("cash_discount")
                    or it.get("payer_rates") or it.get("min_negotiated")
                    or it.get("max_negotiated"))

    priceless = [it for it in items if not has_price(it)]
    if priceless:
        add("error", "items-without-prices",
            "Some parsed items carry no price of any kind (no gross charge, "
            "no discounted cash price, no negotiated rate, no min/max). CMS "
            "requires a standard charge for every item listed.",
            count=len(priceless),
            examples=[str(it.get("description") or it.get("code") or "?")
                      for it in priceless])
    no_gross = sum(1 for it in items if not it.get("gross_charge"))
    if no_gross:
        add("warning", "gross-charge-missing",
            "Items with no gross charge. CMS expects a gross charge for "
            "each item or an explanation of why none applies.",
            count=no_gross)
    no_cash = sum(1 for it in items if not it.get("cash_discount"))
    if no_cash:
        add("warning", "discounted-cash-missing",
            "Items with no discounted cash price. CMS expects the "
            "discounted cash price for each item.",
            count=no_cash)
    no_payer = sum(1 for it in items if not it.get("payer_rates"))
    if no_payer:
        add("warning", "payer-rates-missing",
            "Items with no payer-specific negotiated rate. Where a "
            "negotiated rate exists for an item, CMS requires it to be "
            "listed by payer and plan.",
            count=no_payer)
    no_method = sum(
        1 for it in items for pr in (it.get("payer_rates") or [])
        if not (pr.get("methodology") or "").strip())
    if no_method:
        add("warning", "methodology-missing",
            "Negotiated rates with no methodology stated. CMS requires "
            "the methodology (fee schedule, case rate, per diem, percent "
            "of billed charges, …) behind each negotiated rate.",
            count=no_method)
    dupes = Counter(
        (it.get("code"), it.get("code_type"), it.get("setting"),
         (it.get("description") or "")[:60]) for it in items)
    dup_groups = sum(1 for v in dupes.values() if v > 1)
    if dup_groups:
        add("warning", "duplicate-items",
            "Groups of items that repeat the same code, setting, and "
            "description. Duplicates make the file ambiguous about which "
            "charge applies.",
            count=dup_groups)
    unknown_types = Counter(
        (it.get("code_type") or "").upper() for it in items
        if (it.get("code_type") or "").upper() not in KNOWN_CODE_TYPES)
    for t, n in unknown_types.most_common(5):
        add("warning", "code-type-unrecognized",
            f"Items use code type '{t or '(blank)'}', which is not one of "
            "the code types the CMS template enumerates (CPT, HCPCS, ICD, "
            "MS-DRG, APR-DRG, APC, NDC, …).",
            count=n)
    payers = {pr.get("payer") for it in items for pr in (it.get("payer_rates") or [])
              if pr.get("payer")}
    add("info", "coverage",
        f"Parsed {len(items)} items in {fmt} format; "
        f"{len(items) - len(priceless)} carry at least one price; "
        f"{len(payers)} distinct payers named.")
    return F


def validator_command(raw_path, fmt):
    """The pinned CMS validator in a container with no network, no token and nothing of this host but
    the package and the file. The package is installed once per lockfile, without install scripts."""
    here = os.path.dirname(os.path.abspath(__file__))
    lock = next(p for p in (os.path.join(here, "cms-validator"), os.path.join(here, "..", "ops", "probe", "cms-validator"))
                if os.path.isdir(p))        # flat deployed copy, or the repo
    with open(os.path.join(lock, "package-lock.json"), "rb") as f:
        version = hashlib.sha256(f.read()).hexdigest()[:12]
    root = os.path.join(os.path.expanduser(WORK_ROOT), "cms-validator-" + version)
    main_js = f"node_modules/{VALIDATOR}/dist/index.js"
    if not os.path.isdir(root):             # complete or absent: built aside, then renamed
        with tempfile.TemporaryDirectory(prefix=WORK_PREFIX + "npm-", dir=os.path.dirname(root)) as tmp:
            build = os.path.join(tmp, "v")
            shutil.copytree(lock, build)
            env = {k: os.environ[k] for k in ("HOME", "PATH") if k in os.environ}
            subprocess.run(["npm", "ci", "--prefix", build, "--ignore-scripts", "--no-audit", "--no-fund"],
                           check=True, capture_output=True, timeout=300, env=env)
            os.rename(build, root)
    inside = "/in/file" + os.path.splitext(raw_path)[1]
    cmd = ["sudo", "-n", "docker", "run", "--rm", "--name", WORK_PREFIX + "validator", "--network", "none", "--memory", "2g", "--pids-limit", "128",
           "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--user", str(os.getuid()), "-v", f"{root}:/v:ro",
           "-v", f"{os.path.abspath(raw_path)}:{inside}:ro", VALIDATOR_IMAGE, "timeout", "840", "node", "/v/" + main_js,
           inside, "3.0.0", "--output", "json", "--error-limit", "50"]
    return cmd + (["--format", fmt] if fmt in ("csv", "json") else [])


def official_validator(raw_path, fmt):
    """Run the official CMS validator when it is runnable. Returns
    (status, findings) where status says, in words, what happened —
    'ran', 'unavailable: …', or 'skipped: …'. Never raises."""
    size = os.path.getsize(raw_path)
    if size > OFFICIAL_VALIDATOR_MAX:
        return (f"skipped: file is {size} bytes, above the "
                f"{OFFICIAL_VALIDATOR_MAX}-byte ceiling for the official "
                "validator in this lane", [])
    try:
        proc = subprocess.run(validator_command(raw_path, fmt), capture_output=True, text=True, timeout=900)
    except Exception as e:
        return f"unavailable: validator execution failed ({type(e).__name__})", []
    try:
        result = json.loads(proc.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return (f"unavailable: validator exited {proc.returncode} without "
                f"structured output ({proc.stderr.strip()[:200]})", [])
    if not isinstance(result, dict) or not (
            "valid" in result or "errorCount" in result or "alertCount" in result):
        return (f"unavailable: validator exited {proc.returncode} without a "
                "recognizable verdict", [])
    findings = []
    errors = result.get("errors") or result.get("errorList") or []
    for e in errors[:50]:
        msg = e.get("message") or e.get("error") or str(e) if isinstance(e, dict) else str(e)
        findings.append({"severity": "error", "rule": "cms-official-validator",
                         "message": f"CMS official validator: {msg}"})
    alerts = result.get("alerts") or result.get("alertList") or []
    for a in alerts[:50]:
        msg = a.get("message") or a.get("alert") or str(a) if isinstance(a, dict) else str(a)
        findings.append({"severity": "warning", "rule": "cms-official-validator",
                         "message": f"CMS official validator: {msg}"})
    valid = result.get("valid")
    return (f"ran: official CMS validator verdict valid={valid} "
            f"errors={result.get('errorCount')} alerts={result.get('alertCount')}",
            findings)


# -------------------------------------------------------------- normalized

def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or "hospital"


def build_normalized(header, items, registry_name, fallback_updated):
    """A CMS v3.0.0-shaped JSON document built ONLY from the submitted
    file's own data (header fields from the file; charges from the
    parsed canonical items). Nothing is invented: a field the file
    does not carry is omitted, and the validation report says so."""
    sci_by_key = {}
    order = []
    for it in items:
        key = (it.get("description") or "", it.get("code") or "",
               it.get("code_type") or "", it.get("setting") or "",
               it.get("billing_class") or "")
        if key not in sci_by_key:
            sci_by_key[key] = {"item": it, "charges": {}}
            order.append(key)
        grp = sci_by_key[key]
        ck = (it.get("gross_charge"), it.get("cash_discount"),
              it.get("min_negotiated"), it.get("max_negotiated"))
        charge = grp["charges"].setdefault(ck, {"payers": {}})
        for pr in (it.get("payer_rates") or []):
            # Keyed by the full fact tuple: a payer row is dropped only
            # when it is an exact duplicate. Keying by (payer, plan)
            # alone silently overwrote rows whose rate or methodology
            # differed — real files repeat a payer under several
            # methodologies (fee schedule vs percentage of charges).
            pk = (pr.get("payer") or "", pr.get("plan") or "",
                  pr.get("rate_dollar"), pr.get("methodology") or "")
            if pk in charge["payers"]:
                continue
            entry = {"payer_name": pr.get("payer") or ""}
            if pr.get("plan"):
                entry["plan_name"] = pr["plan"]
            if pr.get("rate_dollar") is not None:
                entry["standard_charge_dollar"] = pr["rate_dollar"]
            if pr.get("methodology"):
                entry["methodology"] = pr["methodology"]
            charge["payers"][pk] = entry
    sci = []
    for key in order:
        it = sci_by_key[key]["item"]
        entry = {"description": it.get("description") or ""}
        if it.get("code"):
            entry["code_information"] = [{
                "code": it["code"],
                "type": it.get("code_type") or "LOCAL",
            }]
        if it.get("setting") in ("inpatient", "outpatient", "both"):
            entry["setting"] = it["setting"]
        if it.get("billing_class"):
            entry["billing_class"] = it["billing_class"]
        charges = []
        for (gross, cash, mn, mx), grp in sci_by_key[key]["charges"].items():
            ch = {}
            if gross is not None:
                ch["gross_charge"] = gross
            if cash is not None:
                ch["discounted_cash"] = cash
            if mn is not None:
                ch["minimum"] = mn
            if mx is not None:
                ch["maximum"] = mx
            if grp["payers"]:
                ch["payers_information"] = list(grp["payers"].values())
            charges.append(ch)
        entry["standard_charges"] = charges
        sci.append(entry)
    updated = (header.get("last_updated_on") or "").strip()
    try:
        dt.date.fromisoformat(updated[:10])
    except ValueError:
        updated = fallback_updated
    doc = {
        "reporting_entity_name": header.get("reporting_entity_name")
        or header.get("hospital_name") or registry_name,
        "reporting_entity_type": "hospital",
        "version": "3.0.0",
        "last_updated_on": updated[:10],
        "hospital_name": header.get("hospital_name") or registry_name,
        "standard_charge_information": sci,
    }
    addr = header.get("address")
    if isinstance(addr, dict) and any(addr.values()):
        doc["hospital_address"] = {
            k: v for k, v in addr.items() if v}
    if header.get("license"):
        lic = {"license_number": header["license"]}
        if header.get("license_state"):
            lic["state"] = header["license_state"]
        doc["license_number"] = lic
    return doc


def render_report_md(report):
    lines = [
        f"# Hospital Ledger validation report",
        "",
        f"Submission: {report['submission_id']}",
        f"Hospital (claimed): {report['hospital_claimed']} — CCN {report['ccn_claimed']}",
        f"Processed: {report['generated_at']} by fleet processor v{PROCESSOR_VERSION}",
        f"File: {report['filename']} ({report['size_bytes']} bytes, SHA-256 {report['sha256']})",
        f"Format detected: {report['format_detected']}; items parsed: {report['items_parsed']} "
        f"({report['priced_items']} priced); source entries: {report['source_entry_count']}",
        "",
        "Submitting a file to Hospital Ledger does not make a hospital "
        "CMS-compliant. Compliance means posting the machine-readable file "
        "on the hospital's own website. The normalized file provided with "
        "this report is built for exactly that.",
        "",
        f"Identity gate: {report['identity']['verdict']} — {report['identity']['detail']}",
        f"Official CMS validator: {report['engines']['official_validator']}",
        f"Listing: {report['listing']['status']}"
        + (f" — {report['listing']['reason']}" if report['listing'].get('reason') else ""),
        "",
        "## Findings",
        "",
    ]
    if not report["findings"]:
        lines.append("No findings.")
    for f in report["findings"]:
        lines.append(f"- **{f['severity'].upper()}** ({f['rule']}): {f['message']}")
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------- listing

def known_domains(db, ccn):
    hosts = set()
    for row in db.execute(
            "SELECT mrf_url, mrf_page FROM mrf_seed WHERE ccn = ?", (ccn,)):
        for v in (row["mrf_url"], row["mrf_page"]):
            if v:
                try:
                    h = urllib.parse.urlparse(
                        v if "://" in v else "https://" + v).hostname
                    if h:
                        hosts.add(h.lower())
                except ValueError:
                    pass
    return hosts


def held_ccns():
    """Adjudicated holds, or None when they cannot be read (nothing is then listed)."""
    try:
        with open(HOLDS_FILE) as f:
            return {l.split()[0] for l in f if l.strip() and not l.startswith("#")} or None
    except OSError:
        return None


def attempt_listing(rec, priced, complete, db, listed, held):
    """Returns the listing dict for the record. Every refusal carries its reason; nothing here can
    list a hospital. `listed(ccn)`: is it in the live index; `held`: adjudicated holds (None = unreadable)."""
    ccn = rec["ccn_claimed"]
    L = {"status": "refused", "reason": "", "verdict_batch": "",
         "published_n": None}
    if ccn in NEVER_LISTED or held is None or ccn in held:
        L["reason"] = f"CCN {ccn} is held by Hospital Ledger and is not listed from a submission."
        return L
    if not rec.get("opt_in_listing"):
        L["status"] = "not_opted_in"
        return L
    if rec["verify"]["status"] != "verified":
        L["status"] = "awaiting_verification"
        L["reason"] = ("the submitter has not yet proved control of the "
                       "hospital's website (site-token check)")
        return L
    verdict = rec["_identity_verdict"]
    if verdict != "VERIFIED":
        L["reason"] = (f"identity gate returned {verdict}: "
                       f"{rec['_identity_detail']}")
        return L
    if not complete:
        L["reason"] = "completeness does not reconcile: the parser did not confirm it read the whole file"
        return L
    if priced == 0:
        L["reason"] = "the file parses but contains no priced items"
        return L
    if listed(ccn):
        L["reason"] = ("this hospital is already listed from its own "
                       "published file; a submission does not replace a "
                       "harvested listing")
        return L
    hosts = known_domains(db, ccn)
    domain = (rec["verify"].get("domain") or "").lower()
    if not hosts:
        L["reason"] = ("the fleet has no transparency page on file for this "
                       "CCN, so the verified domain cannot be bound to the "
                       "hospital — listing refused (fail closed)")
        return L
    if domain not in hosts:
        L["reason"] = (f"the verified domain {domain} is not the domain on "
                       f"file for CCN {ccn} ({', '.join(sorted(hosts))}) — "
                       "listing refused (fail closed)")
        return L

    L["status"] = "publish_deferred"
    L["reason"] = "every listing check passed; a person reviews it before it is published"
    return L


# -------------------------------------------------------------------- main

def record_key(sid):
    return f"submissions/{sid}/submission.json"


def finish(store, rec, p, raw_path, got, workdir, mp, listed, parse):
    """Parse, judge, write the report and the record. Returns what to tell a person, or None."""
    sid = rec["id"]
    fmt, items, declared, native, receipt = parse(raw_path, rec, workdir)
    complete = receipt.get("complete") is True and receipt.get("input_sha256") == got["sha256"]
    priced = sum(1 for it in items
                 if it.get("gross_charge") or it.get("cash_discount") or it.get("payer_rates"))
    header, basis = read_header(raw_path, rec["filename"], native, mp)

    db = registry()
    try:
        verdict, detail = identity_gate(header, rec["hospital_name_claimed"], db, rec["ccn_claimed"])
        row = db.execute("SELECT name FROM hospitals WHERE ccn = ?", (rec["ccn_claimed"],)).fetchone()
    finally:
        db.close()
    detail = f"{detail} [identity basis: {basis}]"
    registry_name = row["name"] if row else rec["hospital_name_claimed"]
    off_status, off_findings = official_validator(raw_path, fmt)
    findings = off_findings + fleet_findings(header, items, fmt, complete)

    normalized = build_normalized(header, items, registry_name, (declared or dt.date.today().isoformat())[:10])
    normalized_filename = f"{rec['ccn_claimed']}_{slugify(registry_name)}_standardcharges.json"
    normalized_path = os.path.join(workdir, normalized_filename)
    with open(normalized_path, "w") as f:
        json.dump(normalized, f, separators=(",", ":"))
    normalized_key = f"submissions/{sid}/normalized/{normalized_filename}"
    store.put_file(normalized_key, normalized_path)

    # A site verification can land while we work: take it before the listing decision.
    merge_verify(rec, store.get_json(record_key(sid)) or {})
    rec["_identity_verdict"], rec["_identity_detail"] = verdict, detail
    db = registry()
    try:
        listing = attempt_listing(rec, priced, complete, db, listed, held_ccns())
    finally:
        db.close()
        del rec["_identity_verdict"], rec["_identity_detail"]

    report = {
        "submission_id": sid,
        "generated_at": utcnow(),
        "hospital_claimed": rec["hospital_name_claimed"],
        "ccn_claimed": rec["ccn_claimed"],
        "filename": rec["filename"],
        "size_bytes": got["size"],
        "sha256": got["sha256"],
        "format_detected": fmt,
        "items_parsed": len(items),
        "priced_items": priced,
        "source_entry_count": receipt.get("source_rows"),
        "engines": {
            "fleet_parser": f"hl-ingest build {receipt.get('build_id')}, format={fmt}",
            "official_validator": off_status,
            "fleet_checks": "ran",
        },
        "identity": {"verdict": verdict, "detail": detail},
        "findings": findings,
        "normalized": {
            "filename": normalized_filename,
            "entries": len(normalized["standard_charge_information"]),
            "note": "built from the submitted file's own data only; "
                    "fields the file does not carry are omitted, and "
                    "the findings above say which",
        },
        "listing": listing,
    }
    report_key = f"submissions/{sid}/report.json"
    store.put_json(report_key, report)
    md_path = os.path.join(workdir, "report.md")
    with open(md_path, "w") as f:
        # The submitter's own report in the private, token-gated
        # submissions prefix — it necessarily names the hospital.
        # codeql[py/clear-text-storage-sensitive-data]
        f.write(render_report_md(report))
    store.put_file(f"submissions/{sid}/report.md", md_path)

    p.update({
        "format_detected": fmt,
        "source_entry_count": receipt.get("source_rows"),
        "items_parsed": len(items),
        "priced_items": priced,
        "identity_verdict": verdict,
        "identity_detail": detail,
        "findings": findings,
        "report_key": report_key,
        "normalized_key": normalized_key,
        "normalized_filename": normalized_filename,
    })
    rec["listing"], rec["status"], p["attempts"] = listing, "processed", 0
    store.put_record(rec)
    log("submission-processed", id=sid, format=fmt, items=len(items),
        priced=priced, identity=verdict, listing=listing["status"], findings=len(findings))
    if listing["status"] == "publish_deferred":
        return (f"submission {sid} (CCN {rec['ccn_claimed']}) passed every listing check and waits for a person "
                "to publish it", "needs_person")
    return None


def process_one(store, rec, mp, listed, parse=native_parse, tell=alert, idle=None):
    """True unless a person had to be told and could not be."""
    if idle is None:
        import consume
        idle = consume.publisher_idle
    sid, note, waiting = rec["id"], None, False
    p = rec["processing"] = rec.get("processing") or {}
    p.update(claimed_at=utcnow(), processor_version=PROCESSOR_VERSION, attempts=(p.get("attempts") or 0) + 1)
    rec["status"] = "processing"
    store.put_record(rec)
    workdir = tempfile.mkdtemp(prefix=WORK_PREFIX, dir=os.path.expanduser(WORK_ROOT))
    try:
        if p["attempts"] > MAX_ATTEMPTS:
            raise BadFile(f"{MAX_ATTEMPTS} runs did not finish this file")
        if rec["size_bytes_declared"] > MAX_SOURCE_BYTES:
            raise TooBig(f"the file is {rec['size_bytes_declared']} bytes, over the {MAX_SOURCE_BYTES} this host takes")
        # raw file, the copy the parser reads, and what it builds; no room puts the file off, like other host trouble
        hl_disk.claim(workdir, rec["size_bytes_declared"] * 4, "an uploaded hospital file")
        raw_path = os.path.join(workdir, "raw" + os.path.splitext(rec["filename"])[1])
        got = store.download(rec["raw_key"], raw_path)
        if got is None:
            raise BadFile("raw object missing from R2 after a completed upload")
        p.update(sha256=got["sha256"], size_bytes_actual=got["size"])
        if got["size"] != rec["size_bytes_declared"]:
            rec["status"] = "size_mismatch"
            store.put_record(rec)
            log("submission-size-mismatch", id=sid, declared=rec["size_bytes_declared"], actual=got["size"])
            return True
        waiting = True
        with idle(CONSUMER_WAIT_S):
            waiting = False
            note = finish(store, rec, p, raw_path, got, workdir, mp, listed, parse)
    except (BadFile, TooBig) as e:
        rec["status"] = "process_failed"
        p["identity_detail"] = ("processing failed: the file " + ("is too large for automatic processing"
                                if isinstance(e, TooBig) else "could not be processed")
                                + "; the Hospital Ledger team has been told")
        store.put_record(rec)
        log("submission-process-failed", id=sid, error=str(e)[:400])
        note = (f"submission {sid} failed to process: {str(e)[:200]}", "failed")
    except Exception as e:                  # this host or R2, not the file: `uploaded` again, claimed_at paces the retry
        if waiting or isinstance(e, hl_disk.NoRoom):
            p["attempts"] -= 1              # the publisher was busy the whole time, or this disk had no room: not a failed run
        rec["status"] = "uploaded"
        log("submission-deferred", id=sid, why=f"{type(e).__name__}: {e}"[:400])
        store.put_record(rec)
        note = (f"submission {sid} is waiting: {type(e).__name__}: {str(e)[:200]}", "failed")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        hl_disk.release(workdir)
    if note is None:
        return True
    try:
        return tell(*note)
    except (OSError, subprocess.SubprocessError) as e:
        log("submission-alert", queued=False, text=note[0], error=type(e).__name__)
        return False


def claimable(rec, now=None):
    """Whether the timer may take this record now."""
    status = rec.get("status")
    if status == "processed":
        # The submitter verified their site after processing ran (the Worker re-arms the listing).
        return ((rec.get("listing") or {}).get("status") == "awaiting_processing"
                and (rec.get("verify") or {}).get("status") == "verified")
    # uploaded: new, or put back because this host could not take it. processing: maybe a run that died.
    wait = {"uploaded": RETRY_SECONDS, "processing": STALE_CLAIM_SECONDS}.get(status)
    if wait is None:
        return False
    try:
        t = dt.datetime.strptime((rec.get("processing") or {}).get("claimed_at") or "", "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return True
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now.replace(tzinfo=None) - t).total_seconds() > wait


def live_ccns():
    body, _ = r2_cloud.guard_fetch(SITE_INDEX)
    ccns = {h["ccn"] for h in json.loads(body)["hospitals"]} if body else set()
    if not ccns:
        raise RuntimeError(f"cannot read live {SITE_INDEX}")
    return ccns


def clear_leftovers():
    """Work folders and containers of a run that was killed. Safe under LOCK: only one run exists."""
    for path in glob.glob(os.path.join(os.path.expanduser(WORK_ROOT), WORK_PREFIX + "*")):
        shutil.rmtree(path, ignore_errors=True)
    ids = subprocess.run(["sudo", "-n", "docker", "ps", "-aq", "--filter", "name=^" + WORK_PREFIX],
                         capture_output=True, text=True, check=True, timeout=60).stdout.split()
    if ids:
        subprocess.run(["sudo", "-n", "docker", "rm", "-f", *ids], capture_output=True, check=True, timeout=120)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", help="process exactly this submission id (also one that ended as process_failed)")
    args = ap.parse_args()
    os.environ.setdefault("HL_PUBLISH_URL", "https://hl-publish.barkleesanders.workers.dev")
    if not os.environ.get("HL_PUBLISH_TOKEN"):
        with open(os.path.expanduser("~/.config/hl-cloud/token")) as f:
            os.environ["HL_PUBLISH_TOKEN"] = f.read().strip()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))     # so a stopped unit still removes its container
    lock = open(os.path.expanduser(LOCK), "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:                 # a parse can outlast the timer period
        return 0
    clear_leftovers()
    store, claimed, told, began = Store(), 0, True, time.monotonic()
    for sid in [args.id] if args.id else store.ids():
        rec = store.get_json(record_key(sid))
        if rec is None:
            log("submission-record-missing", id=sid)
            continue
        if args.id and rec.get("status") == "process_failed":     # a person asks for another try
            rec["status"], rec["processing"] = "uploaded", None
        if not claimable(rec):
            continue
        if time.monotonic() - began > MAX_RUN_SECONDS:
            log("processor-stops-claiming", next=sid)             # the next tick goes on
            break
        if rec.get("ccn_claimed") == QUARANTINED_CCN:
            rec["status"] = "process_failed"
            rec["processing"] = {**(rec.get("processing") or {}), "identity_detail":
                                 "CCN 150042 is quarantined fleet-wide; submission refused"}
            store.put_record(rec)
            log("submission-quarantined", id=sid)
            continue
        import mrf_parse
        claimed += 1
        told = process_one(store, rec, mrf_parse, live_ccns().__contains__) and told
    log("processor-done", claimed=claimed)
    return 0 if told else 1                 # 1 = someone had to be told and the alert did not queue


if __name__ == "__main__":
    sys.exit(main())
